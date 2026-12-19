#!/usr/bin/env python3
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import random

from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed

# Number of parallel worker processes (automatically reads PBS_NCPUS)
# AX_WORKERS = int(os.environ.get("PBS_NCPUS", 1))
MAX_WORKERS = int(os.environ.get("NCPUS") or os.environ.get("PBS_NCPUS") or 1)

# ==============================================================================
# USER CONFIGURATION
# ==============================================================================

USER = os.environ.get("USER")
pdy = "20261207"
cyc = "00"

# Mode: "SINGLE": provide a station #
#       "RANDOM": set RANDOM_COUNT to the number of stations
#       "ALL": loops over STALIST_FILE

#RUN_MODE = "ALL"
RUN_MODE = "SINGLE"
SINGLE_STATION = "476860"
RANDOM_COUNT = 50
RANDOM_SEED = None

STALIST_FILE = (
    "/lfs/h1/ops/prod/packages/gfs.v16.3.36/parm/"
    "product/bufr_stalist.meteo.gfs"
)

# Set data and log paths

PROD_PATH = (
    f"/lfs/h1/ops/prod/com/gfs/v16.3/"
    f"gfs.{pdy}/{cyc}/atmos/bufr.t{cyc}z"
)


EXPR_PATH = (
    f"/lfs/h2/emc/gfstemp/emc.global/ecflow/comroot/ops/para/"
    f"com/gfs/v17.0/gfs.{pdy}/{cyc}/products/atmos/bufr"
)
LOG_PATH = f"/lfs/h2/emc/ptmp/{USER}/bufr_test_logs/new_gfs.{pdy}_{cyc}"

SAVE_DEBUFR_TXT = True

DEBUFR_CMD = (
    "/apps/ops/prod/nco/intel/19.1.3.304/"
    "util_shared.v1.5.1/bin/debufr"
)
# DEBUFR_CMD = "debufr"

# Vertical profile thresholds (64 levels, absolute difference)
PROFILE_THRESHOLDS = {
    "PRES": 1000.0,    # Pa (10 hPa)
    "TMDB": 5.0,       # K
    "UWND": 10.0,      # m/s
    "VWND": 10.0,      # m/s
    "SPFH": 0.002,     # kg/kg (2.0 g/kg)
    "VVEL": 1000.0,    # cm/s
}

# Surface / single-level thresholds (absolute difference)
SURFACE_THRESHOLDS = {
    "PMSL": 1000.0,    # Pa (10 hPa)
    "PRSS": 1000.0,    # Pa (10 hPa)
    "TMSK": 5.0,       # K (Skin temp)
    "STC1": 10.0,      # K (Layer soil temp)
    "EVAP": 5.0,       # kg/m**2 (Evaporation)
    "TP03": 10.0,      # kg/m**2 (3-hr total precip)
    "C03M": 10.0,      # kg/m**2 (3-hr convective precip)
    "SWEM": 10.0,      # kg/m**2 (Snow water equivalent)
    "LCLD": 25.0,      # % (Low cloud)
    "MCLD": 25.0,      # % (Middle cloud)
    "HCLD": 25.0,      # % (High cloud)
    "U10M": 8.0,       # m/s (10m U wind)
    "V10M": 8.0,       # m/s (10m V wind)
    "T2MS": 5.0,       # K (2m temp)
    "Q2MS": 0.002,     # kg/kg (2m specific humidity)
    "WXTS": 0.5,       # 1=Snow
    "WXTP": 0.5,       # 1=Ice pellets
    "WXTZ": 0.5,       # 1=Freezing rain
    "WXTR": 0.5,       # 1=Rain
}

# ==============================================================================
# PARSING CONFIGURATION
# ==============================================================================

HEADER_VARS = ("FTIM", "STNM", "RPID", "CLAT", "CLON", "GELV")

RE_DATA_LINE = re.compile(r"^\s*\d{6}\s+([A-Z0-9_]+)\s+([^\s]+)")
RE_REPL = re.compile(r"PROFILE\s+REPLICATION\s+#\s*(\d+)")


def load_station_list(filepath):
    """Reads the first column (station ID) from bufr_stalist.meteo.gfs."""
    if not os.path.isfile(filepath):
        print(f"ERROR: Station list file not found: {filepath}")
        sys.exit(1)

    stations = []
    with open(filepath, "r") as f:
        for line in f:
            parts = line.strip().split()
            if parts and not parts[0].startswith("#"):
                stations.append(parts[0])

    return stations


def decode_and_parse_bufr(bufr_filepath, save_txt_path=None):
    """Runs debufr into a temp directory, optionally saves the text dump,
    and parses it.
    """
    abs_bufr = os.path.abspath(bufr_filepath)

    with tempfile.TemporaryDirectory() as tmpdir:
        out_base = os.path.join(tmpdir, "decoded")
        cmd = [DEBUFR_CMD, "-o", out_base, abs_bufr]

        result = subprocess.run(
            cmd,
            cwd=tmpdir,
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            raise RuntimeError(
                f"debufr failed on {abs_bufr} "
                f"(exit {result.returncode}): "
                f"{result.stderr or result.stdout}"
            )

        candidates = (
            [out_base, out_base + ".out"]
            + glob.glob(os.path.join(tmpdir, "*"))
        )

        out_txt = next(
            (
                path for path in candidates
                if os.path.isfile(path) and os.path.getsize(path) > 0
            ),
            None,
        )

        if not out_txt:
            raise RuntimeError(
                f"debufr produced no output file for {abs_bufr}"
            )

        if save_txt_path:
            os.makedirs(
                os.path.dirname(os.path.abspath(save_txt_path)),
                exist_ok=True,
            )
            shutil.copy2(out_txt, save_txt_path)
            print(
                f"  Saved debufr text: {save_txt_path}",
                flush=True,
            )

        return parse_bufr_text(out_txt)


def parse_bufr_text(filepath):
    """Parses a debufr text dump into a dict keyed by forecast time
    (FTIM in seconds).
    """
    subsets = {}
    current_subset = None
    current_level = None

    with open(filepath, "r") as f:
        for line in f:
            if "USER DEFINITIONS FOR TABLE-A" in line:
                break

            if ">>> END OF SUBSET <<<" in line:
                current_subset = None
                current_level = None
                continue

            repl_match = RE_REPL.search(line)
            if repl_match:
                current_level = int(repl_match.group(1))
                continue

            data_match = RE_DATA_LINE.match(line)
            if not data_match:
                continue

            var, raw_val = data_match.group(1), data_match.group(2)

            if var == "FTIM":
                ftim = float(raw_val)
                current_subset = {
                    "header": {"FTIM": ftim},
                    "profile": defaultdict(dict),
                    "surface": {},
                }
                subsets[ftim] = current_subset
                current_level = None
                continue

            if current_subset is None:
                continue

            try:
                val = float(raw_val)
            except ValueError:
                val = raw_val

            if var in HEADER_VARS:
                current_subset["header"][var] = val
            elif var in PROFILE_THRESHOLDS and current_level is not None:
                current_subset["profile"][current_level][var] = val
            elif var in SURFACE_THRESHOLDS:
                current_subset["surface"][var] = val

    return subsets


def fmt_val(v):
    """Formats numbers and strings (like MISSING/None) to a matching
    10-character column.
    """
    if isinstance(v, (int, float)):
        return f"{v:10.6g}"
    return f"{str(v):>10s}"


# ==============================================================================
# PLOT DATA COLLECTION
# ==============================================================================

def collect_plot_record(
    records,
    station,
    ftim,
    var,
    p_val,
    e_val,
    level=None,
):
    """Collect every valid numeric PROD/EXPR pair, regardless of tolerance.

    DIFF is defined as EXPR - PROD.
    """
    if not isinstance(p_val, (int, float)):
        return

    if not isinstance(e_val, (int, float)):
        return

    if not math.isfinite(p_val) or not math.isfinite(e_val):
        return

    records.append({
        "station": str(station),
        "forecast_hour": float(ftim) / 3600.0,
        "var": var,
        "level": level,
        "prod": p_val,
        "expr": e_val,
        "diff": e_val - p_val,
    })


def save_plot_records(station, records):
    """Save one station's plot data for aggregation after parallel processing."""
    os.makedirs(LOG_PATH, exist_ok=True)

    filepath = os.path.join(
        LOG_PATH,
        f"bufr.{station}.{pdy}{cyc}_plot_data.jsonl",
    )

    with open(filepath, "w") as f:
        for record in records:
            f.write(json.dumps(record) + "\n")


# ==============================================================================
# COMPARISON
# ==============================================================================

def check_value(var, p_val, e_val, thresh, fhr_label, context_str, stats):
    """Compares a single PROD vs EXPR value, updates summary stats,
    and returns a flag string or None.
    """
    s = stats[var]

    if p_val is None or p_val == "MISSING":
        s["miss_p"] += 1

    if e_val is None or e_val == "MISSING":
        s["miss_e"] += 1

    if p_val is None or e_val is None:
        s["flagged"] += 1
        return (
            f"  {context_str} | {var:<4s} | "
            f"PROD={fmt_val(p_val)} | EXPR={fmt_val(e_val)}"
        )

    if isinstance(p_val, str) or isinstance(e_val, str):
        if p_val != e_val:
            s["flagged"] += 1
            return (
                f"  {context_str} | {var:<4s} | "
                f"PROD={fmt_val(p_val)} | EXPR={fmt_val(e_val)}"
            )
        return None

    diff = e_val - p_val
    s["count"] += 1

    if s["max_diff"] is None or abs(diff) > abs(s["max_diff"]):
        s["max_diff"] = diff
        s["worst_loc"] = (
            f"{fhr_label} / {context_str.strip()}"
        )

    if abs(diff) > thresh:
        s["flagged"] += 1
        return (
            f"  {context_str} | {var:<4s} | "
            f"PROD={fmt_val(p_val)} | EXPR={fmt_val(e_val)} | "
            f"DIFF={diff:+10.6g} (tol: {thresh})"
        )

    return None


def print_stats_table(title, var_list, stats):
    print(f"\n=== {title} (EXPR - PROD) ===")
    print(
        f"{'VAR':<6} {'COUNT':>6} {'MISS_P':>7} {'MISS_E':>7} "
        f"{'FLAGGED':>8} {'MAX DIFF':>12}   {'WORST LOCATION'}"
    )
    print("-" * 74)

    for var in var_list:
        s = stats.get(var)

        if not s or s["count"] == 0:
            miss_p = s["miss_p"] if s else 0
            miss_e = s["miss_e"] if s else 0
            flagged = s["flagged"] if s else 0

            print(
                f"{var:<6} {'0':>6} {miss_p:>7d} {miss_e:>7d} "
                f"{flagged:>8d} {'N/A':>12}   N/A"
            )
            continue

        max_diff = s["max_diff"]
        worst_loc = s["worst_loc"] if max_diff != 0 else "-"

        print(
            f"{var:<6} {s['count']:>6d} {s['miss_p']:>7d} "
            f"{s['miss_e']:>7d} {s['flagged']:>8d} "
            f"{max_diff:>+12.6g}   {worst_loc}"
        )


def compare_station(stn_id):
    """Compares PROD vs EXPR for a single station and returns a status dict."""
    bufr_filename = f"bufr.{stn_id}.{pdy}{cyc}"

    prod_full = os.path.join(PROD_PATH, bufr_filename)
    expr_full = os.path.join(EXPR_PATH, bufr_filename)

    # Remove any old plot-data file so that a failed or missing station
    # cannot accidentally contribute stale data from an earlier run.
    plot_data_file = os.path.join(
        LOG_PATH,
        f"bufr.{stn_id}.{pdy}{cyc}_plot_data.jsonl",
    )

    try:
        if os.path.exists(plot_data_file):
            os.remove(plot_data_file)
    except OSError:
        pass

    missing_labels = []

    if not os.path.isfile(prod_full):
        missing_labels.append("PROD")

    if not os.path.isfile(expr_full):
        missing_labels.append("EXPR")

    if missing_labels:
        msg = f"Missing file in {' & '.join(missing_labels)}"
        return {
            "station": stn_id,
            "status": "MISSING_FILE",
            "flags": 0,
            "note": msg,
        }

    out_dir = LOG_PATH if LOG_PATH else "."
    os.makedirs(out_dir, exist_ok=True)

    log_full = os.path.join(
        out_dir,
        f"{bufr_filename}_compare.log",
    )

    prod_txt = (
        os.path.join(out_dir, f"{bufr_filename}.prod.debufr.txt")
        if SAVE_DEBUFR_TXT else None
    )

    expr_txt = (
        os.path.join(out_dir, f"{bufr_filename}.expr.debufr.txt")
        if SAVE_DEBUFR_TXT else None
    )

    with open(log_full, "w") as log_f:
        sys.stdout = log_f

        try:
            print(
                f"Decoding & comparing station {stn_id}:\n"
                f"  PROD: {prod_full}\n"
                f"  EXPR: {expr_full}",
                flush=True,
            )

            prod = decode_and_parse_bufr(
                prod_full,
                save_txt_path=prod_txt,
            )

            expr = decode_and_parse_bufr(
                expr_full,
                save_txt_path=expr_txt,
            )

            all_ftims = sorted(set(prod.keys()) | set(expr.keys()))

            total_flags = 0

            # Collect plot data independently of the tolerance checks.
            # This includes numeric differences smaller than the threshold.
            plot_records = []

            stats = defaultdict(
                lambda: {
                    "count": 0,
                    "flagged": 0,
                    "miss_p": 0,
                    "miss_e": 0,
                    "max_diff": None,
                    "worst_loc": "N/A",
                }
            )

            print(
                f"Forecast hours found: {len(all_ftims)}\n",
                flush=True,
            )

            for ftim in all_ftims:
                fhr = ftim / 3600.0

                fhr_label = (
                    f"F{int(fhr):03d}"
                    if fhr.is_integer()
                    else f"F{fhr:05.1f}"
                )

                print(
                    f"================ FORECAST HOUR "
                    f"{fhr_label} ({ftim:.0f} s) ================"
                )

                if ftim not in prod:
                    print("  Missing in PROD\n")
                    total_flags += 1
                    continue

                if ftim not in expr:
                    print("  Missing in EXPR\n")
                    total_flags += 1
                    continue

                fhr_flags = []

                # 1. Header checks (exact match)
                for hvar in HEADER_VARS:
                    p_val = prod[ftim]["header"].get(hvar)
                    e_val = expr[ftim]["header"].get(hvar)

                    if p_val != e_val:
                        fhr_flags.append(
                            f"  HEADER  | {hvar:<4s} | "
                            f"PROD={fmt_val(p_val)} | "
                            f"EXPR={fmt_val(e_val)}"
                        )

                # 2. Surface / single-level checks
                p_sfc = prod[ftim]["surface"]
                e_sfc = expr[ftim]["surface"]

                for var, thresh in SURFACE_THRESHOLDS.items():
                    p_val = p_sfc.get(var)
                    e_val = e_sfc.get(var)

                    # Collect before threshold filtering.
                    collect_plot_record(
                        plot_records,
                        stn_id,
                        ftim,
                        var,
                        p_val,
                        e_val,
                    )

                    flag = check_value(
                        var,
                        p_val,
                        e_val,
                        thresh,
                        fhr_label,
                        "SURFACE",
                        stats,
                    )

                    if flag:
                        fhr_flags.append(flag)

                # 3. 64-level vertical profile checks
                p_prof = prod[ftim]["profile"]
                e_prof = expr[ftim]["profile"]

                all_levels = sorted(
                    set(p_prof.keys()) | set(e_prof.keys())
                )

                for lvl in all_levels:
                    for var, thresh in PROFILE_THRESHOLDS.items():
                        p_val = p_prof.get(lvl, {}).get(var)
                        e_val = e_prof.get(lvl, {}).get(var)

                        # Collect before threshold filtering.
                        collect_plot_record(
                            plot_records,
                            stn_id,
                            ftim,
                            var,
                            p_val,
                            e_val,
                            level=lvl,
                        )

                        flag = check_value(
                            var,
                            p_val,
                            e_val,
                            thresh,
                            fhr_label,
                            f"Lvl {lvl:2d} ",
                            stats,
                        )

                        if flag:
                            fhr_flags.append(flag)

                if fhr_flags:
                    total_flags += len(fhr_flags)

                    print(
                        f"  FLAGGED ({len(fhr_flags)} differences):"
                    )

                    for line in fhr_flags:
                        print(line)
                else:
                    print(
                        "  PASS: All header, surface, and profile "
                        "fields within tolerance."
                    )

                print()

            # Save all numeric values, including values within tolerance.
            save_plot_records(stn_id, plot_records)

            print("=" * 60)
            print(
                f"OVERALL RESULT: {total_flags} total flags "
                f"across {len(all_ftims)} forecast hours."
            )

            print_stats_table(
                "SURFACE SUMMARY",
                SURFACE_THRESHOLDS.keys(),
                stats,
            )

            print_stats_table(
                "PROFILE SUMMARY",
                PROFILE_THRESHOLDS.keys(),
                stats,
            )

            status = "PASS" if total_flags == 0 else "FLAGGED"

            return {
                "station": stn_id,
                "status": status,
                "flags": total_flags,
                "note": log_full,
            }

        except Exception as exc:
            print(f"ERROR processing station {stn_id}: {exc}")

            return {
                "station": stn_id,
                "status": "ERROR",
                "flags": 0,
                "note": str(exc),
            }

        finally:
            sys.stdout = sys.__stdout__


# ==============================================================================
# PLOT GENERATION
# ==============================================================================

def generate_diff_plots(stations):
    """Generate plots of DIFF = EXPR - PROD.

    Surface variables:
        One plot per variable.
        Red stars mark the five largest differences.
        Blue dots mark the five smallest differences.

    Vertical profile variables:
        One plot per variable and level.
        Red x markers mark the five largest differences.
        Blue x markers mark the five smallest differences.

    The ranking is across all processed stations and forecast hours
    for each plotted variable or variable/level combination.
    """

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

    except ImportError:
        print(
            "WARNING: matplotlib is not installed. "
            "Skipping plot generation."
        )
        return

    plot_dir = os.path.join(LOG_PATH, "plots")
    os.makedirs(plot_dir, exist_ok=True)

    records = []

    # Read per-station plot data after all station workers have finished.
    for station in stations:
        filepath = os.path.join(
            LOG_PATH,
            f"bufr.{station}.{pdy}{cyc}_plot_data.jsonl",
        )

        if not os.path.isfile(filepath):
            continue

        with open(filepath, "r") as f:
            for line in f:
                try:
                    record = json.loads(line)

                    diff = float(record["diff"])
                    forecast_hour = float(record["forecast_hour"])

                    if not math.isfinite(diff):
                        continue

                    if not math.isfinite(forecast_hour):
                        continue

                    record["diff"] = diff
                    record["forecast_hour"] = forecast_hour

                    records.append(record)

                except (ValueError, KeyError, TypeError):
                    continue

    if not records:
        print("No valid numeric differences available for plotting.")
        return

    print(
        f"\nLoaded {len(records)} numeric differences for plotting."
    )

    def mark_extremes(ax, data, vertical=False):
        """Mark the five largest and five smallest DIFF values."""

        top = sorted(
            data,
            key=lambda r: r["diff"],
            reverse=True,
        )[:5]

        bottom = sorted(
            data,
            key=lambda r: r["diff"],
        )[:5]

        if vertical:
            # Vertical-profile extremes use x markers.
            ax.scatter(
                [r["forecast_hour"] for r in top],
                [r["diff"] for r in top],
                marker="x",
                color="red",
                s=90,
                linewidths=2,
                label="Top 5",
                zorder=5,
            )

            ax.scatter(
                [r["forecast_hour"] for r in bottom],
                [r["diff"] for r in bottom],
                marker="x",
                color="blue",
                s=90,
                linewidths=2,
                label="Bottom 5",
                zorder=5,
            )

        else:
            # Surface extremes use stars and dots.
            ax.scatter(
                [r["forecast_hour"] for r in top],
                [r["diff"] for r in top],
                marker="*",
                color="red",
                s=150,
                label="Top 5",
                zorder=5,
            )

            ax.scatter(
                [r["forecast_hour"] for r in bottom],
                [r["diff"] for r in bottom],
                marker="o",
                color="blue",
                s=75,
                label="Bottom 5",
                zorder=5,
            )

        # Annotate extreme points with station and forecast hour.
        for record in top + bottom:
            ax.annotate(
                (
                    f"{record['station']} "
                    f"F{record['forecast_hour']:g}"
                ),
                (
                    record["forecast_hour"],
                    record["diff"],
                ),
                xytext=(4, 5),
                textcoords="offset points",
                fontsize=7,
            )

    def make_plot(data, filename, title, vertical=False):
        """Create and save one variable or variable/level plot."""

        if not data:
            return

        fig, ax = plt.subplots(figsize=(12, 6))

        # Plot all valid station values.
        ax.scatter(
            [r["forecast_hour"] for r in data],
            [r["diff"] for r in data],
            s=12,
            alpha=0.35,
            label="All stations",
        )

        # Highlight the five largest and smallest differences.
        mark_extremes(
            ax,
            data,
            vertical=vertical,
        )

        ax.axhline(
            0,
            linestyle="--",
            linewidth=1,
        )

        ax.set_xlabel("Forecast Lead Time (hours)")
        ax.set_ylabel("DIFF = EXPR - PROD")
        ax.set_title(title)

        ax.grid(True, alpha=0.3)
        ax.legend()

        fig.tight_layout()

        output = os.path.join(plot_dir, filename)
        fig.savefig(output, dpi=150)
        plt.close(fig)

        print(f"  Saved plot: {output}")

    # ------------------------------------------------------------------
    # Surface variables: one plot per variable
    # ------------------------------------------------------------------

    print("\nGenerating surface-variable plots...")

    for var in SURFACE_THRESHOLDS:
        data = [
            record
            for record in records
            if record["var"] == var
            and record["level"] is None
        ]

        if not data:
            print(f"  No data for surface variable {var}")
            continue

        make_plot(
            data,
            f"surface_{var}.png",
            f"Surface Variable: {var} (EXPR - PROD)",
            vertical=False,
        )

    # ------------------------------------------------------------------
    # Vertical profile variables: one plot per variable and level
    # ------------------------------------------------------------------

    print("\nGenerating vertical-profile plots...")

    for var in PROFILE_THRESHOLDS:
        var_records = [
            record
            for record in records
            if record["var"] == var
            and record["level"] is not None
        ]

        levels = sorted({
            record["level"]
            for record in var_records
        })

        if not levels:
            print(f"  No profile data for variable {var}")
            continue

        for level in levels:
            data = [
                record
                for record in var_records
                if record["level"] == level
            ]

            make_plot(
                data,
                f"profile_{var}_level_{level:02d}.png",
                (
                    f"Profile Variable: {var}, "
                    f"Level {level} (EXPR - PROD)"
                ),
                vertical=True,
            )

    print(f"\nAll plots saved in: {plot_dir}")


# ==============================================================================
# MAIN PROGRAM
# ==============================================================================

if __name__ == "__main__":

    if shutil.which(DEBUFR_CMD) is None:
        print(
            f"ERROR: '{DEBUFR_CMD}' not found in PATH. "
            "Did you run 'module load bufr'?"
        )
        sys.exit(1)

    mode = RUN_MODE.strip().upper()

    if mode == "SINGLE":
        stations = [SINGLE_STATION]

    elif mode == "ALL":
        stations = load_station_list(STALIST_FILE)
        print(
            f"Loaded {len(stations)} stations from {STALIST_FILE}"
        )

    elif mode == "RANDOM":
        all_stations = load_station_list(STALIST_FILE)

        if RANDOM_SEED is not None:
            random.seed(RANDOM_SEED)

        sample_size = min(
            RANDOM_COUNT,
            len(all_stations),
        )

        stations = random.sample(
            all_stations,
            sample_size,
        )

        print(
            f"Selected {len(stations)} random stations "
            f"from {STALIST_FILE}"
        )

    else:
        print(
            f"ERROR: Invalid RUN_MODE '{RUN_MODE}'. "
            "Use 'SINGLE', 'RANDOM', or 'ALL'."
        )
        sys.exit(1)

    results = []

    # ------------------------------------------------------------------
    # Run station comparisons
    # ------------------------------------------------------------------

    if mode == "SINGLE" or MAX_WORKERS <= 1:

        for idx, stn in enumerate(stations, start=1):
            res = compare_station(stn)
            results.append(res)

            if mode != "SINGLE":
                print(
                    f"[{idx:4d}/{len(stations)}] "
                    f"{stn} | {res['status']:<12s} | "
                    f"flags={res['flags']:<5d} | {res['note']}",
                    flush=True,
                )
            else:
                print(
                    f"\nReport saved to: {res['note']}"
                )

    else:
        print(
            f"Running {len(stations)} stations across "
            f"{MAX_WORKERS} workers...",
            flush=True,
        )

        with ProcessPoolExecutor(
            max_workers=MAX_WORKERS
        ) as executor:

            futures = {
                executor.submit(compare_station, stn): stn
                for stn in stations
            }

            for idx, future in enumerate(
                as_completed(futures),
                start=1,
            ):
                res = future.result()
                results.append(res)

                print(
                    f"[{idx:4d}/{len(stations)}] "
                    f"{res['station']} | {res['status']:<12s} | "
                    f"flags={res['flags']:<5d} | {res['note']}",
                    flush=True,
                )

        # Keep batch_summary sorted by station ID.
        results.sort(
            key=lambda r: r["station"]
        )

    # ------------------------------------------------------------------
    # Write master summary file when running ALL or RANDOM
    # ------------------------------------------------------------------

    if mode != "SINGLE":
        os.makedirs(LOG_PATH, exist_ok=True)

        summary_file = os.path.join(
            LOG_PATH,
            f"batch_summary.{pdy}{cyc}.log",
        )

        counts = defaultdict(int)

        for result in results:
            counts[result["status"]] += 1

        with open(summary_file, "w") as sf:
            sf.write(
                f"Batch BUFR Comparison Summary ({pdy}{cyc})\n"
            )

            sf.write(
                f"PROD: {PROD_PATH}\n"
                f"EXPR: {EXPR_PATH}\n"
            )

            sf.write(
                f"Total: {len(results)} | "
                f"PASS: {counts['PASS']} | "
                f"FLAGGED: {counts['FLAGGED']} | "
                f"MISSING_FILE: {counts['MISSING_FILE']} | "
                f"ERROR: {counts['ERROR']}\n\n"
            )

            sf.write(
                f"{'STATION':<10} {'STATUS':<14} "
                f"{'FLAGS':>7}  NOTE\n"
            )

            sf.write("-" * 72 + "\n")

            for result in results:
                sf.write(
                    f"{result['station']:<10} "
                    f"{result['status']:<14} "
                    f"{result['flags']:>7d}  "
                    f"{result['note']}\n"
                )

        print(
            f"\nBatch summary saved to: {summary_file}"
        )

    # ------------------------------------------------------------------
    # Generate plots after all station comparisons have completed.
    # This runs in the main process after parallel workers finish.
    # ------------------------------------------------------------------

    print("\nGenerating top/bottom difference plots...")

    generate_diff_plots(stations)

    print("\nBUFR comparison and plotting completed.")

