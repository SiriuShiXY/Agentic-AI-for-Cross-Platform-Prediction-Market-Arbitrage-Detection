#!/bin/sh
# B4/B5: every replay variant. Headline = out_b/main (rules_match yes, venue clock, 60 s gap, fees
# in force in the window, last-trade comparison). Runs in the work folder (FED_BACKTEST_WORK, default
# ./work beside this script), which holds out_b/ from the earlier steps (see README.md).
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${FED_BACKTEST_WORK:-$HERE/work}"
PY="${PYTHON:-python3}"
cd "$WORK"
R="$PY -I $HERE/run_replay.py --books out_b/books --pairs out_b/pairs.json"
P="--prices out_b/prices_last_trade.csv --price-label last-trade"
$R --match yes --fees out_b/fees_window.json --out out_b/main --procs 4 $P > out_b/log_main.txt 2>&1 &
$R --match yes --fees out_b/fees_window.json --out out_b/main_gap300 --max-gap-ms 300000 --procs 4 > out_b/log_gap300.txt 2>&1 &
$R --match yes --fees out_b/fees_window.json --out out_b/main_gap900 --max-gap-ms 900000 --procs 4 > out_b/log_gap900.txt 2>&1 &
wait
$R --match yes --fees out_b/fees_window.json --out out_b/main_recvclock --clock recv --procs 4 > out_b/log_recv.txt 2>&1 &
$R --match yes --fees out_b/fees_today.json --out out_b/main_fees_today --procs 4 $P > out_b/log_today.txt 2>&1 &
$R --match unclear --fees out_b/fees_window.json --out out_b/unclear --procs 4 $P > out_b/log_unclear.txt 2>&1 &
wait
echo ALL_DONE
