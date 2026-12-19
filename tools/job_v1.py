#!/usr/bin/env python3

import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import random
import json
import math

from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed


# Number of parallel worker processes
MAX_WORKERS = int(
    os.environ.get("NCPUS") or
    os.environ.get("PBS_NCPUS") or 1
)


# ==============================================================================
# USER CONFIGURATION
# ==============================================================================

USER = os.environ.get("USER")

pdy = "20261207"
cyc = "00"

# Mode: SINGLE, RANDOM, ALL
#RUN_MODE = "ALL"
RUN_MODE = "SINGLE"

SINGLE_STATION = "476860"
RANDOM_COUNT = 50
RANDOM_SEED = None

STALIST_FILE = (
    "/lfs/h1/ops/prod/packages/gfs.v16.3.36/"
    "parm/product/bufr_stalist.meteo.gfs"
)

# Data and log paths
PROD_PATH = (
    f"/lfs/h1/ops/prod/com/gfs/v16.3/"
    f"gfs.{pdy}/{cyc}/atmos/bufr.t{cyc}z"
)

EXPR_PATH = (
    f"/lfs/h2/emc/gfstemp/emc.global/ecflow/comroot/"
    f"ops/para/com/gfs/v17.0/gfs.{pdy}/{cyc}/products/atmos/bufr"
)

LOG_PATH = (
    f"/lfs/h2/emc/ptmp/{USER}/"
    f"bufr_test_logs/new_gfs.{pdy}_{cyc}"
)

SAVE_DEBUFR_TXT = True

DEBUFR_CMD = (
    "/apps/ops/prod/nco/intel/19.1.3.304/"
    "util_shared.v1.5.1/bin/debufr"
)

# DEBUFR_CMD = "debufr"


# Vertical profile thresholds
PROFILE_THRESHOLDS = {
    "PRES": 1000.0,
    "TMDB": 5.0,
    "UWND": 10.0,
    "VWND": 10.0,
    "SPFH": 0.002,
    "VVEL": 1000.0,
}


# Surface / single-level thresholds
SURFACE_THRESHOLDS = {
    "PMSL": 1000.0,
    "PRSS": 1000.0,
    "TMSK": 5.0,
    "STC1": 10.0,
    "EVAP": 5.0,
    "TP03": 10.0,
    "C03M": 10.0,
    "SWEM": 10.0,
    "LCLD": 25.0,
    "MCLD": 25.0,
    "HCLD": 25.0,
    "U10M": 8.0,
    "V10M": 8.0,
    "T2MS": 5.0,
    "Q2MS": 0.002,
    "WXTS": 0.5,
    "WXTP": 0.5,
    "WXTZ": 0.5,
    "WXTR": 0.5,
}


# ==============================================================================
# REGULAR EXPRESSIONS
# ==============================================================================

HEADER_VARS = ("FTIM", "STNM", "RPID", "CLAT", "CLON", "GELV")

RE_DATA_LINE = re.compile(
    r"^\s*\d{6}\s+([A-Z0-9_]+)\s+([^\s]+)"
)

RE_REPL = re.compile(
    r"PROFILE\s+REPLICATION\s+#\s*(\d+)"
)


# ==============================================================================
# STATION LIST
# ==============================================================================

def load_station_list(filepath):
    """Reads the first column (station ID) from station list."""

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


# ==============================================================================
# BUFR DECODING
# ==============================================================================

def decode_and_parse_bufr(bufr_filepath, save_txt_path=None):
    """Runs debufr and parses its output."""

    abs_bufr = os.path.abspath(bufr_filepath)

    with tempfile.TemporaryDirectory() as tmpdir:

        out_base = os.path.join(tmpdir, "decoded")

        cmd = [DEBUFR_CMD, "-o", out_base, abs_bufr]

        result = subprocess.run(
            cmd,
            cwd=tmpdir,
            capture_output=True,
            text=True
        )

        if result.returncode != 0:
            raise RuntimeError(
                f"debufr failed on {abs_bufr} "
                f"(exit {result.returncode}): "
                f"{result.stderr or result.stdout}"
            )

        candidates = (
            [out_base, out_base + ".out"] +
            glob.glob(os.path.join(tmpdir, "*"))
        )

        out_txt = next(
            (
                p for p in candidates
                if os.path.isfile(p) and os.path.getsize(p) > 0
            ),
            None
        )

        if not out_txt:
            raise RuntimeError(
                f"debufr produced no output file for {abs_bufr}"
            )

        if save_txt_path:
            os.makedirs(
                os.path.dirname(os.path.abspath(save_txt_path)),
                exist_ok=True
            )

            shutil.copy2(out_txt, save_txt_path)

            print(
                f"  Saved debufr text: {save_txt_path}",
                flush=True
            )

        return parse_bufr_text(out_txt)


# ==============================================================================
# BUFR TEXT PARSER
# ==============================================================================

def parse_bufr_text(filepath):
    """Parses debufr output into a dictionary keyed by FTIM."""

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

            var, raw_val = (
                data_match.group(1),
                data_match.group(2)
            )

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


# ==============================================================================
# VALUE FORMATTING
# ==============================================================================

def fmt_val(v):
    """Formats numbers and strings."""

    if isinstance(v, (int, float)):
        return f"{v:10.6g}"

    return f"{str(v):>10s}"


# ==============================================================================
# NEW: COLLECT ALL NUMERICAL DIFFERENCES
# ==============================================================================

def collect_numeric_diff(
    records,
    station,
    fhr,
    var,
    level,
    p_val,
    e_val
):
    """
    Collect every valid numerical PROD/EXPR pair.

    IMPORTANT:
    No threshold is applied here.

    DIFF = EXPR - PROD
    """

    # Exclude missing values and non-numerical values
    if not isinstance(p_val, (int, float)):
        return

    if not isinstance(e_val, (int, float)):
        return

    # Exclude NaN and infinite values
    if not math.isfinite(p_val):
        return

    if not math.isfinite(e_val):
        return

    diff = e_val - p_val

    records.append({
        "station": station,
        "fhr": fhr,
        "variable": var,
        "level": level,
        "prod": p_val,
        "expr": e_val,
        "diff": diff,
    })


# ==============================================================================
# ORIGINAL COMPARISON FUNCTION
# ==============================================================================

def check_value(
    var,
    p_val,
    e_val,
    thresh,
    fhr_label,
    context_str,
    stats
):
    """
    Compares PROD vs EXPR.

    Original threshold logic is unchanged.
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

    if (
        s["max_diff"] is None
        or abs(diff) > abs(s["max_diff"])
    ):

        s["max_diff"] = diff

        s["worst_loc"] = (
            f"{fhr_label} / {context_str.strip()}"
        )

    if abs(diff) > thresh:

        s["flagged"] += 1

        return (
            f"  {context_str} | {var:<4s} | "
            f"PROD={fmt_val(p_val)} | "
            f"EXPR={fmt_val(e_val)} | "
            f"DIFF={diff:+10.6g} (tol: {thresh})"
        )

    return None


# ==============================================================================
# ORIGINAL STATISTICS TABLE
# ==============================================================================

def print_stats_table(title, var_list, stats):

    print(f"\n=== {title} (EXPR - PROD) ===")

    print(
        f"{'VAR':<6} {'COUNT':>6} {'MISS_P':>7} "
        f"{'MISS_E':>7} {'FLAGGED':>8} "
        f"{'MAX DIFF':>12}   {'WORST LOCATION'}"
    )

    print("-" * 74)

    for var in var_list:

        s = stats.get(var)

        if not s or s["count"] == 0:

            miss_p = s["miss_p"] if s else 0
            miss_e = s["miss_e"] if s else 0
            flagged = s["flagged"] if s else 0

            print(
                f"{var:<6} {'0':>6} {miss_p:>7d} "
                f"{miss_e:>7d} {flagged:>8d} "
                f"{'N/A':>12}   N/A"
            )

            continue

        max_diff = s["max_diff"]

        worst_loc = (
            s["worst_loc"] if max_diff != 0 else "-"
        )

        print(
            f"{var:<6} {s['count']:>6d} "
            f"{s['miss_p']:>7d} "
            f"{s['miss_e']:>7d} "
            f"{s['flagged']:>8d} "
            f"{max_diff:>+12.6g}   {worst_loc}"
        )


# ==============================================================================
# COMPARE ONE STATION
# ==============================================================================

def compare_station(stn_id):
    """
    Compares PROD vs EXPR for one station.

    Also collects ALL numerical differences independently
    of the original comparison thresholds.
    """

    bufr_filename = f"bufr.{stn_id}.{pdy}{cyc}"

    prod_full = os.path.join(PROD_PATH, bufr_filename)
    expr_full = os.path.join(EXPR_PATH, bufr_filename)

    out_dir = LOG_PATH if LOG_PATH else "."

    os.makedirs(out_dir, exist_ok=True)

    # New intermediate numerical data file
    diff_data_file = os.path.join(
        out_dir,
        f"{bufr_filename}_diffs.jsonl"
    )

    # Remove old intermediate file to avoid stale results
    if os.path.isfile(diff_data_file):
        os.remove(diff_data_file)

    missing_labels = []

    if not os.path.isfile(prod_full):
        missing_labels.append("PROD")

    if not os.path.isfile(expr_full):
        missing_labels.append("EXPR")

    if missing_labels:

        msg = (
            f"Missing file in {' & '.join(missing_labels)}"
        )

        return {
            "station": stn_id,
            "status": "MISSING_FILE",
            "flags": 0,
            "note": msg
        }

    log_full = os.path.join(
        out_dir,
        f"{bufr_filename}_compare.log"
    )

    prod_txt = (
        os.path.join(
            out_dir,
            f"{bufr_filename}.prod.debufr.txt"
        )
        if SAVE_DEBUFR_TXT else None
    )

    expr_txt = (
        os.path.join(
            out_dir,
            f"{bufr_filename}.expr.debufr.txt"
        )
        if SAVE_DEBUFR_TXT else None
    )

    with open(log_full, "w") as log_f:

        sys.stdout = log_f

        try:

            print(
                f"Decoding & comparing station {stn_id}:\n"
                f"  PROD: {prod_full}\n"
                f"  EXPR: {expr_full}",
                flush=True
            )

            prod = decode_and_parse_bufr(
                prod_full,
                save_txt_path=prod_txt
            )

            expr = decode_and_parse_bufr(
                expr_full,
                save_txt_path=expr_txt
            )

            # --------------------------------------------------
            # NEW: Initialize all numerical difference records
            # --------------------------------------------------

            diff_records = []

            all_ftims = sorted(
                set(prod.keys()) | set(expr.keys())
            )

            total_flags = 0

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
                flush=True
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

                # ==============================================
                # 1. HEADER CHECKS (ORIGINAL)
                # ==============================================

                for hvar in HEADER_VARS:

                    p_val = prod[ftim]["header"].get(hvar)
                    e_val = expr[ftim]["header"].get(hvar)

                    if p_val != e_val:

                        fhr_flags.append(
                            f"  HEADER  | {hvar:<4s} | "
                            f"PROD={fmt_val(p_val)} | "
                            f"EXPR={fmt_val(e_val)}"
                        )

                # ==============================================
                # 2. SURFACE VARIABLES
                # ==============================================

                p_sfc = prod[ftim]["surface"]
                e_sfc = expr[ftim]["surface"]

                for var, thresh in SURFACE_THRESHOLDS.items():

                    p_val = p_sfc.get(var)
                    e_val = e_sfc.get(var)

                    # NEW: Collect ALL numerical differences
                    # No threshold is applied here.

                    collect_numeric_diff(
                        diff_records,
                        stn_id,
                        fhr_label,
                        var,
                        "SURFACE",
                        p_val,
                        e_val
                    )

                    # ORIGINAL threshold comparison
                    flag = check_value(
                        var,
                        p_val,
                        e_val,
                        thresh,
                        fhr_label,
                        "SURFACE",
                        stats
                    )

                    if flag:
                        fhr_flags.append(flag)

                # ==============================================
                # 3. VERTICAL PROFILE VARIABLES
                # ==============================================

                p_prof = prod[ftim]["profile"]
                e_prof = expr[ftim]["profile"]

                all_levels = sorted(
                    set(p_prof.keys()) | set(e_prof.keys())
                )

                for lvl in all_levels:

                    for var, thresh in PROFILE_THRESHOLDS.items():

                        p_val = p_prof.get(lvl, {}).get(var)
                        e_val = e_prof.get(lvl, {}).get(var)

                        # NEW: Collect ALL numerical differences
                        # No threshold is applied here.

                        collect_numeric_diff(
                            diff_records,
                            stn_id,
                            fhr_label,
                            var,
                            lvl,
                            p_val,
                            e_val
                        )

                        # ORIGINAL threshold comparison
                        flag = check_value(
                            var,
                            p_val,
                            e_val,
                            thresh,
                            fhr_label,
                            f"Lvl {lvl:2d} ",
                            stats
                        )

                        if flag:
                            fhr_flags.append(flag)

                # ==============================================
                # ORIGINAL FLAG REPORTING
                # ==============================================

                if fhr_flags:

                    total_flags += len(fhr_flags)

                    print(
                        f"  FLAGGED ({len(fhr_flags)} differences):"
                    )

                    for line in fhr_flags:
                        print(line)

                else:

                    print(
                        "  PASS: All header, surface, and "
                        "profile fields within tolerance."
                    )

                print()

            # ==================================================
            # NEW: SAVE ALL NUMERICAL DATA FOR THIS STATION
            # ==================================================

            with open(diff_data_file, "w") as df:

                for record in diff_records:

                    df.write(
                        json.dumps(record) + "\n"
                    )

            # ==================================================
            # ORIGINAL STATION SUMMARY
            # ==================================================

            print("=" * 60)

            print(
                f"OVERALL RESULT: {total_flags} total flags "
                f"across {len(all_ftims)} forecast hours."
            )

            print_stats_table(
                "SURFACE SUMMARY",
                SURFACE_THRESHOLDS.keys(),
                stats
            )

            print_stats_table(
                "PROFILE SUMMARY",
                PROFILE_THRESHOLDS.keys(),
                stats
            )

            status = (
                "PASS" if total_flags == 0 else "FLAGGED"
            )

            return {
                "station": stn_id,
                "status": status,
                "flags": total_flags,
                "note": log_full
            }

        except Exception as exc:

            print(
                f"ERROR processing station {stn_id}: {exc}"
            )

            return {
                "station": stn_id,
                "status": "ERROR",
                "flags": 0,
                "note": str(exc)
            }

        finally:

            sys.stdout = sys.__stdout__


# ==============================================================================
# NEW: GENERATE TOP 5 / BOTTOM 5 SUMMARY
# ==============================================================================

def generate_top_bottom_diff_summary(stations):
    """
    Collect numerical difference files from all stations.

    For every variable, vertical level, and forecast hour:

        1. Find the five largest EXPR-PROD differences.
        2. Find the five smallest EXPR-PROD differences.

    No comparison thresholds are applied.

    Missing and non-finite values are excluded.
    """

    all_diffs = defaultdict(list)

    files_processed = 0
    total_records = 0

    # ==========================================================
    # READ ALL STATION DATA FILES
    # ==========================================================

    print(
        "\nCollecting numerical differences from all stations...",
        flush=True
    )

    for stn_id in stations:

        data_file = os.path.join(
            LOG_PATH,
            f"bufr.{stn_id}.{pdy}{cyc}_diffs.jsonl"
        )

        if not os.path.isfile(data_file):
            continue

        station_records = 0

        with open(data_file, "r") as df:

            for line in df:

                line = line.strip()

                if not line:
                    continue

                try:
                    record = json.loads(line)

                    diff = record["diff"]

                    if not isinstance(diff, (int, float)):
                        continue

                    if not math.isfinite(diff):
                        continue

                    key = (
                        record["variable"],
                        record["level"],
                        record["fhr"]
                    )

                    all_diffs[key].append(record)

                    station_records += 1
                    total_records += 1

                except (ValueError, KeyError, TypeError) as exc:

                    print(
                        f"WARNING: Invalid record in "
                        f"{data_file}: {exc}",
                        flush=True
                    )

        if station_records > 0:
            files_processed += 1

    if not all_diffs:

        print(
            "WARNING: No valid numerical differences found.",
            flush=True
        )

        return

    # ==========================================================
    # OUTPUT FILE
    # ==========================================================

    output_file = os.path.join(
        LOG_PATH,
        f"top_bottom_diff_summary.{pdy}{cyc}.log"
    )

    with open(output_file, "w") as out:

        out.write("=" * 110 + "\n")

        out.write(
            f"TOP 5 / BOTTOM 5 BUFR DIFFERENCES: {pdy}{cyc}\n"
        )

        out.write(
            "DIFFERENCE = EXPR - PROD\n"
        )

        out.write(
            "ALL VALID NUMERICAL VALUES INCLUDED; "
            "NO TOLERANCE APPLIED\n"
        )

        out.write(
            f"Stations with collected data: {files_processed}\n"
        )

        out.write(
            f"Total numerical records: {total_records}\n"
        )

        out.write("=" * 110 + "\n")

        # ======================================================
        # SORT VARIABLES, LEVELS, AND FORECAST HOURS
        # ======================================================

        sorted_keys = sorted(
            all_diffs.keys(),
            key=lambda x: (
                x[0],
                -1 if x[1] == "SURFACE" else int(x[1]),
                float(x[2][1:])
            )
        )

        current_var_level = None

        # ======================================================
        # PROCESS EACH VARIABLE / LEVEL / FORECAST HOUR
        # ======================================================

        for var, level, fhr in sorted_keys:

            records = all_diffs[
                (var, level, fhr)
            ]

            # --------------------------------------------------
            # TOP 5 LARGEST SIGNED DIFFERENCES
            # --------------------------------------------------

            top5 = sorted(
                records,
                key=lambda x: x["diff"],
                reverse=True
            )[:5]

            # --------------------------------------------------
            # BOTTOM 5 SMALLEST SIGNED DIFFERENCES
            # --------------------------------------------------

            bottom5 = sorted(
                records,
                key=lambda x: x["diff"]
            )[:5]

            var_level = (var, level)

            if var_level != current_var_level:

                current_var_level = var_level

                out.write("\n" + "=" * 110 + "\n")

                out.write(
                    f"VARIABLE: {var}    LEVEL: {level}\n"
                )

                out.write("=" * 110 + "\n")

            # --------------------------------------------------
            # FORECAST HOUR
            # --------------------------------------------------

            out.write(
                f"\nFORECAST HOUR: {fhr}\n"
            )

            out.write(
                f"Number of valid stations: {len(records)}\n"
            )

            header = (
                f"{'STATION':<12}"
                f"{'PROD':>16}"
                f"{'EXPR':>16}"
                f"{'DIFF':>16}\n"
            )

            # --------------------------------------------------
            # TOP 5
            # --------------------------------------------------

            out.write(
                "\n  TOP 5 LARGEST DIFFERENCES "
                "(EXPR - PROD):\n"
            )

            out.write(header)
            out.write("-" * 60 + "\n")

            for item in top5:

                out.write(
                    f"{item['station']:<12}"
                    f"{item['prod']:>16.6f}"
                    f"{item['expr']:>16.6f}"
                    f"{item['diff']:>+16.6f}\n"
                )

            # --------------------------------------------------
            # BOTTOM 5
            # --------------------------------------------------

            out.write(
                "\n  BOTTOM 5 SMALLEST DIFFERENCES "
                "(EXPR - PROD):\n"
            )

            out.write(header)
            out.write("-" * 60 + "\n")

            for item in bottom5:

                out.write(
                    f"{item['station']:<12}"
                    f"{item['prod']:>16.6f}"
                    f"{item['expr']:>16.6f}"
                    f"{item['diff']:>+16.6f}\n"
                )

            out.write("\n")

    print(
        f"\nTop/bottom difference summary saved to: "
        f"{output_file}",
        flush=True
    )

    print(
        f"Stations with collected data: {files_processed}",
        flush=True
    )

    print(
        f"Total numerical records collected: {total_records}",
        flush=True
    )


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

    # ==========================================================
    # SELECT STATIONS
    # ==========================================================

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
            len(all_stations)
        )

        stations = random.sample(
            all_stations,
            sample_size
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

    # ==========================================================
    # PROCESS STATIONS
    # ==========================================================

    results = []

    if mode == "SINGLE" or MAX_WORKERS <= 1:

        for idx, stn in enumerate(stations, start=1):

            res = compare_station(stn)

            results.append(res)

            if mode != "SINGLE":

                print(
                    f"[{idx:4d}/{len(stations)}] "
                    f"{stn} | {res['status']:<12s} | "
                    f"flags={res['flags']:<5d} | "
                    f"{res['note']}",
                    flush=True
                )

            else:

                print(
                    f"\nReport saved to: {res['note']}"
                )

    else:

        print(
            f"Running {len(stations)} stations "
            f"across {MAX_WORKERS} workers...",
            flush=True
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
                start=1
            ):

                res = future.result()

                results.append(res)

                print(
                    f"[{idx:4d}/{len(stations)}] "
                    f"{res['station']} | "
                    f"{res['status']:<12s} | "
                    f"flags={res['flags']:<5d} | "
                    f"{res['note']}",
                    flush=True
                )

        # Sort batch summary by station ID
        results.sort(
            key=lambda r: r["station"]
        )

    # ==========================================================
    # ORIGINAL BATCH SUMMARY
    # ==========================================================

    if mode != "SINGLE":

        os.makedirs(
            LOG_PATH,
            exist_ok=True
        )

        summary_file = os.path.join(
            LOG_PATH,
            f"batch_summary.{pdy}{cyc}.log"
        )

        counts = defaultdict(int)

        for r in results:
            counts[r["status"]] += 1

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
                f"{'STATION':<10} "
                f"{'STATUS':<14} "
                f"{'FLAGS':>7}  NOTE\n"
            )

            sf.write("-" * 72 + "\n")

            for r in results:

                sf.write(
                    f"{r['station']:<10} "
                    f"{r['status']:<14} "
                    f"{r['flags']:>7d}  "
                    f"{r['note']}\n"
                )

        print(
            f"\nBatch summary saved to: {summary_file}"
        )

    # ==========================================================
    # NEW: ALL-STATION TOP/BOTTOM DIFFERENCE SUMMARY
    # ==========================================================

    generate_top_bottom_diff_summary(stations)

    print("\nAll processing completed.", flush=True)

