#! /bin/bash
#PBS -N log_compare_bufr
#PBS -j oe
#PBS -q debug
#PBS -A GFS-DEV
#PBS -l select=1:ncpus=16
#PBS -l walltime=00:10:00
##################################################################

set -x

export dir=/lfs/h2/emc/vpppg/noscrub/${USER}/BUFR/bufr_compare

python ${dir}/compare_bufr.py

exit 0
