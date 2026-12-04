#!/bin/zsh
# The relations run on the Mac that holds the data and the key. Started by hand from the Terminal
# tab where the key was typed:   zsh experiments/fed_agent/mac_run_relations.sh
#
# gpt-4.1 answers every message twice, with the rules and then from the titles, four at a time, one
# repetition each. The key is read from the environment by llm.py and is never printed or written.
# Every finished conversation is cached, so a second start asks only for what is missing; an
# incomplete run is started again after a pause, at most six times in all (15 minutes of pauses).
# The last lines say how many relations came back and how much of the hand-written list was found.
set -u
cd "${0:A:h}/../.." || exit 1
ROOT=../out_a
OUT=$ROOT/fed-relations-gpt-4.1
LOG=$ROOT/fed_relations_run.log
PY=../venv/bin/python
CONTRACTS=$ROOT/fed_contracts.jsonl
[ -f "$CONTRACTS" ] || CONTRACTS=/Volumes/T7/data/Fed/contracts.jsonl
mkdir -p "$ROOT"
{
  echo "===== Fed relations run, started $(date) ====="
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
# before any request: the tests of the new code on this machine, and the messages built from the real file
if ! "$PY" -m pytest -q -p no:cacheprovider experiments/baseline300/test_relations.py experiments/fed_agent/test_relations_run.py >> "$LOG" 2>&1; then
  echo "the tests of the relations code fail on this machine (see $LOG): nothing was run" | tee -a "$LOG"
  exit 1
fi
if ! "$PY" experiments/fed_agent/relations_run.py --contracts "$CONTRACTS" --pairs ../out_b/pairs.json \
      --out "$OUT" --check >> "$LOG" 2>&1; then
  echo "the messages could not be built from $CONTRACTS (see $LOG): nothing was run" | tee -a "$LOG"
  exit 1
fi
echo "tests passed and the messages are built; asking gpt-4.1 now (a line every 25 messages)" | tee -a "$LOG"
for attempt in 1 2 3 4 5 6; do
  echo "--- attempt $attempt, $(date) ---" | tee -a "$LOG"
  "$PY" -u experiments/fed_agent/relations_run.py --contracts "$CONTRACTS" --pairs ../out_b/pairs.json \
      --model gpt-4.1 --out "$OUT" 2>&1 | tee -a "$LOG"
  [ -f "$OUT/COMPLETE" ] && break
  if tail -n 60 "$LOG" | grep -q "was refused"; then
    echo "the provider refused the key or the model name: not trying again." | tee -a "$LOG"
    break
  fi
  if [ $attempt -lt 6 ]; then
    pause=$((attempt * 60))
    echo "not complete; the answers so far are kept. Starting again in $((pause / 60)) minutes." | tee -a "$LOG"
    sleep $pause
  fi
done
if [ -f "$OUT/COMPLETE" ]; then
  echo "===== finished $(date): COMPLETE =====" | tee -a "$LOG"
else
  echo "===== finished $(date): NOT COMPLETE, see above =====" | tee -a "$LOG"
fi
