# pmxt Fed-decision order books

Tools that cut the Fed-decision markets out of pmxt's hourly order-book archives
(https://archive.pmxt.dev, CC BY 4.0, credit "pmxt") and check what came out. pmxt published both
Kalshi and Polymarket only from 2026-05-14 14:00 to 2026-06-11 03:00 UTC; that window is the
default everywhere.

| File | What it does |
|---|---|
| `fed_pairs.json` | the 15 Fed-decision markets listed on both venues in that window (a download list, not an approval of pairs) |
| `pmxt_fed.py` | fetches the hourly files' footers and only the row groups that can hold those markets, and writes one small Parquet file per venue per hour |
| `kalshi_bundle.js` | the same reads done from a browser tab, for networks where `r2kalshi.pmxt.dev` is blocked for the terminal but opens in a browser |
| `pmxt_check.py` | replays the result and compares it with snapshots, with the prices the venue states, and with Kalshi's own candlesticks and trades |
| `pmxt_replay.py` | rebuilds both venues' books tick by tick and prices every moment with the scanner's own functions; writes the episodes in which a pair cost less than it pays, after fees |
| `pmxt_to_sql.py` | loads a segment into the scanner's tick store (`tick_streams`, `tick_updates`, `tick_quotes`), cleaned the way the replay validated, and checks what was stored against Kalshi's own candlesticks |

Run them with the backend's interpreter (they need pyarrow):

```bash
PY="demo/backend/.venv/bin/python -I"
OUT=/Volumes/T7/data/pmxt

# Polymarket: about 51 GB of range reads for the whole window, 40 minutes at 20 MB/s
$PY collectors/pmxt/pmxt_fed.py polymarket --out $OUT/polymarket_fed --workers 8

# Kalshi, where the host is reachable: about 4.7 GB of range reads
$PY collectors/pmxt/pmxt_fed.py kalshi --out $OUT/kalshi_fed

# Kalshi through a browser: open https://r2kalshi.pmxt.dev/, paste kalshi_bundle.js into the
# console, run `await pmxtBundle.prepare('2026-05-14T14', '2026-06-11T03')`, press "Save bundle",
# repeat from `pmxtBundle.state.next` until it is null, then unpack what was saved:
$PY collectors/pmxt/pmxt_fed.py kalshi-bundles ~/Downloads/kalshi_fed_*.bin --out $OUT/kalshi_fed --move-to $OUT/kalshi_raw

$PY collectors/pmxt/pmxt_fed.py status --out $OUT
$PY collectors/pmxt/pmxt_check.py polymarket $OUT/polymarket_fed
$PY collectors/pmxt/pmxt_check.py kalshi $OUT/kalshi_fed --candles $OUT/kalshi_official/candles --trades $OUT/kalshi_official/trades

# both venues replayed together; needs the candles and trades cached by the line above
$PY collectors/pmxt/pmxt_replay.py $OUT --out $OUT/replay_0514_0522
# one stretch as a self-contained folder: its hourly files, the rows of it that were stored late,
# and Kalshi's candles and trades cut to the same days
$PY collectors/pmxt/pmxt_fed.py segment --from $OUT --to /Volumes/T7/data/pmxt_fed_0514_0522 --start 2026-05-14T14 --end 2026-05-22T23

# that segment into the scanner's database, for the simulated executor (`make executor`). The
# database is the one `make live` runs; its port is bound to this machine only.
export DATABASE_URL=postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/arbscan   # the values of .env
$PY collectors/pmxt/pmxt_to_sql.py load /Volumes/T7/data/pmxt_fed_0514_0522
$PY collectors/pmxt/pmxt_to_sql.py check /Volumes/T7/data/pmxt_fed_0514_0522
```

Fetching is resumable: hours already written are skipped. The data itself is not part of the
repository; `README.md` in the output folder describes it and what the checks found.

Two things the checks established and any replay has to respect:

- Order events by the venue's `timestamp`, not by `timestamp_received`. pmxt stored Kalshi rows
  up to more than an hour late, and Polymarket full books tens of seconds late.
- pmxt's Kalshi capture has holes (almost none until 2026-05-22, many from 2026-06-04) and keeps
  one row for level changes that are identical to the microsecond. Kalshi's public trade list and
  one-minute candlesticks show where, and the trade list repairs the second kind.

`pmxt_replay.py` covers 2026-05-14 to 2026-05-22 by default, the days on which the Kalshi capture
is almost complete. Its output is a theoretical figure - what the books allowed at an instant,
with no latency, queue or price impact - for candidate pairs whose rules nobody has reviewed.

`pmxt_to_sql.py load` writes the same days as 30 streams, one YES book per venue per pair: about
2.15 million level changes (176 thousand on Kalshi, 1.98 million on Polymarket) and 610 thousand
best-price changes, 350 MB in PostgreSQL. Loading a segment again replaces what was stored for
it. Each stream carries what the loader measured: how many hours of Kalshi's
recording the consistency test confirms (190 to 200 of 201 on these days), how long a side of
Polymarket's book disagreed with the best price the venue states, and where the book had to be
restarted. `check` reads the stored quotes back and compares Kalshi's best bid and ask at the end
of every minute with Kalshi's own one-minute candlesticks: 16,860 of 16,866 minutes are equal. The
result is kept with each stream (`GET /api/executor` lists them). What the executor makes of these
books is described in the main README under "The trading side".
