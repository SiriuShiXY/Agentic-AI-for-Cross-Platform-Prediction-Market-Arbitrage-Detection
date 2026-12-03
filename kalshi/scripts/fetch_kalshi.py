"""Run one full Kalshi pull and write outputs.

Usage:
  python scripts/fetch_kalshi.py [--max-days 180] [--min-volume 100] [--depth 20] [--out data]

Writes (TS = UTC timestamp of the run):
  data/kalshi_markets_TS.json    full records, unified schema: one JSON array, one market per line
  data/kalshi_markets_TS.csv     top-of-book view without ladders, for eyeballing
  data/kalshi_report_TS.json     funnel, integrity checks, HTTP stats
  data/watchlist.txt             kept tickers, read by record_snapshots.py
  samples/kalshi_sample.json     100 highest-volume records, pretty-printed, small enough to commit and share
"""
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from kalshi_agent import run  # noqa: E402

LADDERS = ["orderbook_yes", "orderbook_no", "asks_yes", "asks_no"]


def write_json_array(path, records):
    """A valid JSON array (json.load reads it) with one record per line, so the 40MB file stays scannable."""
    with open(path, "w") as f:
        f.write("[\n")
        f.write(",\n".join(json.dumps(r, ensure_ascii=False) for r in records))
        f.write("\n]\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-days", type=float, help="keep markets closing within N days")
    ap.add_argument("--min-volume", type=float, help="minimum lifetime volume (contracts)")
    ap.add_argument("--depth", type=int, help="order-book levels per side, 0 = all")
    ap.add_argument("--include-sports", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "data"))
    args = ap.parse_args()

    config = {k: v for k, v in {"max_days_to_close": args.max_days, "min_volume": args.min_volume,
                                "depth_n": args.depth}.items() if v is not None}
    if args.include_sports:
        config["exclude_categories"] = []

    result = run(config)
    records, report = result["records"], result["report"]
    ts = report["run_started_utc"].replace(":", "").replace("-", "")[:15]

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    write_json_array(out / f"kalshi_markets_{ts}.json", records)
    df = pd.DataFrame(records)
    if not df.empty:
        df["levels_yes"] = df["orderbook_yes"].str.len()
        df["levels_no"] = df["orderbook_no"].str.len()
        df["resolution_source"] = df["resolution_source"].map(lambda s: "; ".join(x.get("name", "") for x in s))
        df["tags"] = df["tags"].map(lambda t: ", ".join(t))
        df.drop(columns=LADDERS).to_csv(out / f"kalshi_markets_{ts}.csv", index=False)
    (out / f"kalshi_report_{ts}.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    (out / "watchlist.txt").write_text("\n".join(r["market_id"] for r in records) + "\n")

    samples = ROOT / "samples"
    samples.mkdir(exist_ok=True)
    top = sorted(records, key=lambda r: r["volume"] or 0, reverse=True)[:100]
    (samples / "kalshi_sample.json").write_text(json.dumps(top, indent=2, ensure_ascii=False))

    print(f"run {report['run_started_utc']}  elapsed {report['elapsed_s']}s  http {report['http']}")
    print(f"universe: {report['universe']}")
    print("funnel:")
    for st in report["funnel"]:
        print(f"  {st['stage']:<36} {st['remaining']:>8,}")
    integ = report["integrity"]
    print(f"book shape: {integ['book_shape']}")
    print(f"missing rate: {integ['missing_rate']}")
    for k in ["price_out_of_0_1", "crossed_book_bid_gt_ask",
              "orderbook_vs_market_object_yes_ask_mismatch", "settlement_source_unfilled_template"]:
        print(f"{k}: {integ[k]['count']}")
    print(f"wrote {len(records)} records to {out}")


if __name__ == "__main__":
    main()
