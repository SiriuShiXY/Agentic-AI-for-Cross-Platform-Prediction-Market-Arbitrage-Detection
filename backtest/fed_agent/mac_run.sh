#!/bin/zsh
# The Fed run on the Mac that holds the data and the key.
#
# Started by the waiting loop in the Terminal tab where the key was typed: the loop pulls this
# branch every minute and runs this file once experiments/fed_agent/READY exists. It can also be
# started by hand from that tab:   zsh experiments/fed_agent/mac_run.sh
#
# gpt-4.1 answers the 354 Kalshi markets twice, from the titles and then with the rules, one
# repetition each. The key is read from the environment by llm.py and is never printed or
# written. Answers are cached per market, so a second start asks only for what is missing; an
# incomplete run is started again after a pause, at most six times in all (75 minutes of pauses).
set -u
cd "${0:A:h}/../.." || exit 1
ROOT=../out_a
OUT=$ROOT/fed-agent-gpt-4.1
LOG=$ROOT/fed_agent_run.log
PY=../venv/bin/python
CONTRACTS=$ROOT/fed_contracts.jsonl
[ -f "$CONTRACTS" ] || CONTRACTS=/Volumes/T7/data/Fed/contracts.jsonl
mkdir -p "$ROOT"
{
  echo "===== Fed agent run, started $(date) ====="
  echo "code $(git rev-parse --short HEAD 2>/dev/null), contracts $CONTRACTS"
} | tee -a "$LOG"
if [ -z "${OPENAI_API_KEY:-}${SEMANTIC_API_KEY:-}" ]; then
  echo "NO KEY in this shell: nothing was run" | tee -a "$LOG"
  exit 1
fi
if [ ! -f "$CONTRACTS" ]; then
  echo "no contracts.jsonl at $CONTRACTS: nothing was run" | tee -a "$LOG"
  exit 1
fi
for attempt in 1 2 3 4 5 6; do
  echo "--- attempt $attempt, $(date) ---" | tee -a "$LOG"
  "$PY" -u experiments/fed_agent/run.py --contracts "$CONTRACTS" --pairs ../out_b/pairs.json \
      --model gpt-4.1 --out "$OUT" 2>&1 | tee -a "$LOG"
  [ -f "$OUT/COMPLETE" ] && break
  if tail -n 5 "$LOG" | grep -q "was refused"; then
    echo "the provider refused the key or the model name: not trying again." | tee -a "$LOG"
    break
  fi
  if [ $attempt -lt 6 ]; then
    pause=$((attempt * 300))
    echo "not complete; the answers so far are kept. Starting again in $((pause / 60)) minutes." | tee -a "$LOG"
    sleep $pause
  fi
done
if [ -f "$OUT/COMPLETE" ]; then
  echo "===== finished $(date): COMPLETE =====" | tee -a "$LOG"
else
  echo "===== finished $(date): NOT COMPLETE, see above =====" | tee -a "$LOG"
fi
[ -f "$OUT/review.html" ] && open "$OUT/review.html"
