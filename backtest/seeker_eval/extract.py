#!/usr/bin/env python3
"""Run the Seeker's reading step and score it.

    fed        every event of the window's universe -> one claim per contract, as the Seeker's model
               states it; scored against the reference claims (backtest/seeker_eval/reference.py)
    bench      the past project's 300 hand-labelled Kalshi markets, each with its candidate
               Polymarket markets (titles only, as that project's agent saw them) -> claims ->
               the equivalent subset computed by code -> exact-match accuracy against the labels,
               split into score-bucket markets (Rotten Tomatoes, Metacritic) and the rest
    pending    which questions still have no answer in the store, in batches

    demo/backend/.venv/bin/python -I backtest/seeker_eval/extract.py fed   --eval /Volumes/T7/data/seeker_eval --run runs/<name>
    demo/backend/.venv/bin/python -I backtest/seeker_eval/extract.py bench --eval /Volumes/T7/data/seeker_eval --run runs/<name> --labels <past project>/data

Answers come from whatever is configured (``arbscan.agents.seeker_llm``): OpenAI's API when
``OPENAI_API_KEY`` is set, otherwise only what is already stored under ``<run>/responses``.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I keeps the script's folder off the path

from arbscan.agents.seeker_llm import Recorded, ask_all, transport_from_env  # noqa: E402
from arbscan.agents.seeker_prompt import ContractText, Request, claims_request, read_claims, read_rules, rules_request  # noqa: E402
from arbscan.relations.claims import Category, Claim, Deadline, Numeric, OtherBucket, Unmodelled, claim_json, describe, parse_claim  # noqa: E402
from arbscan.relations.derive import equivalent_subset  # noqa: E402
from arbscan.relations.world import FOMC_DECISION_DAYS, Frame, TooLarge, Unknowable  # noqa: E402
from reference import load_world  # noqa: E402

MEETINGS = [day for day in FOMC_DECISION_DAYS if date(2025, 9, 1) <= day <= date(2028, 1, 31)]


# --------------------------------------------------------------------------------------------
# The window's universe
# --------------------------------------------------------------------------------------------


def fed_requests(folder: Path) -> list[tuple[tuple[str, str], list[dict], Request, list[ContractText]]]:
    rows = [json.loads(line) for line in open(folder / "universe" / "contracts.jsonl", encoding="utf-8")]
    events: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        events[(row["venue"], row.get("event_ref") or row["id"])].append(row)
    out = []
    for (venue, event), members in sorted(events.items()):
        texts = [
            ContractText(venue=venue, id=row["id"], title=row["title"], label=(row.get("outcome_label") or "").strip() or None, rules=row.get("rules") or "", listed=(row.get("listed_at") or "")[:10] or None,
                         closes=str(row.get("end_date") or row.get("close_at") or "")[:10] or None, strike=row.get("strike") or {}, event_title=row.get("event_title"))
            for row in members
        ]  # fmt: skip
        context = f"These are all the contracts of one event on {venue.title()}: {members[0].get('event_title') or event!r}. State the claim of each."
        out.append(((venue, event), members, claims_request(texts, context=context, meetings=MEETINGS), texts))
    return out


def same_set(frame: Frame, a: Claim, b: Claim) -> bool | None:
    """Whether two claims pay in the same cases, here and now. None when one of them cannot be evaluated.

    A quantity outside the rate path is named freely by whoever states the claim, so two such claims
    for the same contract are compared by their values, not by the name.
    """
    if isinstance(a, OtherBucket) or isinstance(b, OtherBucket):
        return type(a) is type(b)
    if isinstance(a, Numeric) and isinstance(b, Numeric):
        return a.values == b.values
    if isinstance(a, Category) and isinstance(b, Category):
        return a.values == b.values
    if isinstance(a, Deadline) and isinstance(b, Deadline):
        return a.by == b.by
    try:
        first, second = frame.compile(a), frame.compile(b)
        table = frame.table([first, second])
    except (Unknowable, TooLarge):
        return None
    return frame.mask(first, table) == frame.mask(second, table)


def run_fed(args: argparse.Namespace) -> int:
    run = args.eval / args.run
    transport, note = transport_from_env(run)
    requests = fed_requests(args.eval)
    answers = ask_all(transport, [request for _, _, request, _ in requests], workers=args.workers)
    missing = sum(answer is None for answer in answers)
    print(f"{len(requests)} events, {len(requests) - missing} answered by {transport.label}" + (f"; {missing} waiting in {run / 'requests'}" if missing else "") + (f" ({note})" if note else ""))
    if missing:
        return 2

    reference = {(row["venue"], row["id"]): row for row in map(json.loads, open(args.eval / "universe" / "reference_claims.jsonl", encoding="utf-8"))}
    world = load_world(args.eval / "universe", date.fromisoformat(args.as_of))
    frame = Frame(world)
    extracted = []
    for ((venue, event), members, _, texts), answer in zip(requests, answers):
        for row, item in zip(members, read_claims(answer, texts)):
            extracted.append((venue, event, row, item))
    for _, _, _, item in extracted:
        frame.register(item.claim)
    for row in reference.values():
        frame.register(parse_claim(row["claim"]))

    tally: Counter = Counter()
    by_kind: dict[str, Counter] = defaultdict(Counter)
    wrong = []
    with open(run / "agent_claims.jsonl", "w", encoding="utf-8") as handle:
        for venue, event, row, item in extracted:
            ref = parse_claim(reference[(venue, row["id"])]["claim"])
            if isinstance(ref, Unmodelled):
                verdict = "outside the reference" if not isinstance(item.claim, Unmodelled) else "both unmodelled"
            elif isinstance(item.claim, Unmodelled):
                verdict = "agent did not model it"
            else:
                equal = same_set(frame, item.claim, ref)
                verdict = "same" if equal else "different" if equal is False else "cannot compare"
            tally[verdict] += 1
            by_kind[ref.kind][verdict] += 1
            if verdict in ("different", "agent did not model it", "cannot compare"):
                wrong.append((venue, row["id"], (row.get("outcome_label") or "").strip(), describe(ref), describe(item.claim), item.problem or item.note or ""))
            handle.write(json.dumps({
                "venue": venue, "id": row["id"], "event": event, "label": row.get("outcome_label"), "title": row["title"], "claim": claim_json(item.claim),
                "quote": item.quote, "quote_found": item.quote_found, "note": item.note, "problem": item.problem, "against_reference": verdict,
            }, ensure_ascii=False) + "\n")  # fmt: skip
    scored = tally["same"] + tally["different"] + tally["agent did not model it"] + tally["cannot compare"]
    quotes = [item.quote_found for _, _, _, item in extracted if item.quote_found is not None]
    summary = {
        "transport": transport.label, "events": len(requests), "contracts": len(extracted), "scored_against_reference": scored, "same_as_reference": tally["same"],
        "accuracy": round(tally["same"] / scored, 4) if scored else None, "verdicts": dict(tally), "by_reference_kind": {kind: dict(counts) for kind, counts in sorted(by_kind.items())},
        "quotes_given": len(quotes), "quotes_found_in_text": sum(quotes), "usage": getattr(transport, "usage", None), "served_as": sorted(getattr(transport, "served_as", [])),
    }  # fmt: skip
    (run / "fed_score.json").write_text(json.dumps(summary, indent=1) + "\n")
    print(f"claims equal to the reference: {tally['same']} of {scored} ({summary['accuracy']:.1%}); quotes found in the text: {sum(quotes)} of {len(quotes)}")
    for kind, counts in sorted(by_kind.items()):
        print(f"  {kind:<14} {dict(counts)}")
    for venue, ident, label, ref, got, why in wrong[: args.show]:
        print(f"  DIFFERENT {venue[:1]}:{ident[:34]} [{label[:20]}]\n      reference: {ref}\n      agent:     {got}  {('| ' + why[:160]) if why else ''}")
    return 0


# --------------------------------------------------------------------------------------------
# The past project's hand labels
# --------------------------------------------------------------------------------------------


def bench_tasks(labels_folder: Path) -> list[dict]:
    csv.field_size_limit(10**9)
    labels = json.loads((labels_folder / "MarketMatchCheck_sample_labeled.json").read_text())
    candidates: dict[str, list[dict]] = defaultdict(list)
    with open(labels_folder / "MarketMatchCheck_sample.csv", newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            candidates[row["ticker.kalshi"]].append(row)
    past = {row["ticker_kalshi"]: {str(market["id"]) for market in row.get("polymarket_markets", [])} for row in json.loads((labels_folder / "OpenAIResponses_gpt-4.1.json").read_text())}
    tasks = []
    for label in labels:
        ticker = label["ticker.kalshi"]
        rows = candidates[ticker]
        title = rows[0]["title.kalshi"]
        texts = [ContractText(venue="KALSHI", id=ticker, title=title, label=rows[0]["yes_sub_title.kalshi"] or None)]
        texts += [ContractText(venue="POLYMARKET", id=str(row["id.polym"]), title=row["question.polym"]) for row in rows]
        context = (
            "The first contract is listed on Kalshi. The others are contracts on Polymarket from an event that may or may not concern the same question. "
            "Only titles are available. State the claim of each contract; give contracts about the same quantity the same variable or event name."
        )
        tasks.append({
            "ticker": ticker, "title": title, "texts": texts, "request": claims_request(texts, context=context),
            "label": {str(market["id.polym"]) for market in label["markets"]}, "past": past.get(ticker),
            "score_buckets": "Rotten Tomatoes" in title or "Metacritic" in title,
        })  # fmt: skip
    return tasks


def run_bench(args: argparse.Namespace) -> int:
    run = args.eval / args.run
    transport, note = transport_from_env(run)
    tasks = bench_tasks(args.labels)
    answers = ask_all(transport, [task["request"] for task in tasks], workers=args.workers)
    missing = sum(answer is None for answer in answers)
    print(f"{len(tasks)} labelled markets, {len(tasks) - missing} answered by {transport.label}" + (f"; {missing} waiting in {run / 'requests'}" if missing else "") + (f" ({note})" if note else ""))
    if missing:
        return 2
    groups = {"all": [], "score buckets (Rotten Tomatoes, Metacritic)": [], "other markets": []}
    rows = []
    for task, answer in zip(tasks, answers):
        claims = read_claims(answer, task["texts"])
        got = equivalent_subset(claims[0].claim, [(item.id, item.claim) for item in claims[1:]])
        correct, past_correct = got == task["label"], task["past"] == task["label"]
        for name in ("all", "score buckets (Rotten Tomatoes, Metacritic)" if task["score_buckets"] else "other markets"):
            groups[name].append((correct, past_correct))
        rows.append({
            "ticker": task["ticker"], "title": task["title"], "score_buckets": task["score_buckets"], "label": sorted(task["label"]), "seeker": sorted(got), "correct": correct,
            "past_gpt41": sorted(task["past"] or []), "past_correct": past_correct, "kalshi_claim": describe(claims[0].claim),
            "candidate_claims": {item.id: describe(item.claim) for item in claims[1:]}, "problems": [item.problem for item in claims if item.problem],
        })  # fmt: skip
    summary = {"transport": transport.label, "usage": getattr(transport, "usage", None), "served_as": sorted(getattr(transport, "served_as", [])), "groups": {}}
    for name, results in groups.items():
        ours, theirs = sum(correct for correct, _ in results), sum(past for _, past in results)
        summary["groups"][name] = {"markets": len(results), "seeker_correct": ours, "seeker_accuracy": round(ours / len(results), 4), "past_gpt41_correct": theirs, "past_gpt41_accuracy": round(theirs / len(results), 4)}
        print(f"  {name:<46} n={len(results):<4} Seeker {ours:>3} ({ours / len(results):.1%})   past project, gpt-4.1 {theirs:>3} ({theirs / len(results):.1%})")
    (run / "bench_score.json").write_text(json.dumps(summary, indent=1) + "\n")
    (run / "bench_rows.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False) + "\n")
    for row in [row for row in rows if not row["correct"]][: args.show]:
        print(f"  WRONG {row['ticker']} | {row['title'][:70]}\n      label {row['label']}  seeker {row['seeker']}  | K: {row['kalshi_claim'][:110]}")
    return 0


# --------------------------------------------------------------------------------------------
# The rule texts behind the relations
# --------------------------------------------------------------------------------------------


def run_rules(args: argparse.Namespace) -> int:
    """Have the model compare the rule texts of the relations that matter: the ones the backtest flagged and the cross-venue ties.

    Relations between the same two events share their rule texts apart from the bucket, so one of
    each group is read and its verdict stands for the group.
    """
    run = args.eval / args.run
    transport, note = transport_from_env(run)
    contracts = {(row["venue"], row["id"]): row for row in map(json.loads, open(args.eval / "universe" / "contracts.jsonl", encoding="utf-8"))}
    relations = json.loads((args.eval / args.relations).read_text())["relations"]
    flagged = set()
    episodes = args.eval / args.backtest / "episodes.csv"
    if episodes.exists():
        flagged = {row["relation"] for row in csv.DictReader(open(episodes))}
    chosen = [relation for relation in relations if relation["key"] in flagged or (relation["cross_venue"] and relation["strength"] == "STRICT" and relation["type"] in ("EQUIVALENT", "COMPLEMENT"))]
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for relation in chosen:
        groups[(relation["shape"], relation["strength"], tuple((member["venue"], member["event"]) for member in relation["members"]))].append(relation)

    world = load_world(args.eval / "universe", date.fromisoformat(args.as_of))
    held = [day for day in FOMC_DECISION_DAYS if world.history_from <= day < world.as_of and not any(move.on == day for move in world.history)]
    settled = (
        f"As of {world.as_of}: the upper bound of the target range stands at {world.level_bps / 100:.2f}%. "
        + "Scheduled meetings that changed it: " + (", ".join(f"{move.on} ({move.bps:+d} bp)" for move in world.history) or "none") + ". "
        + "Scheduled meetings that left it unchanged: " + (", ".join(str(day) for day in held) or "none") + ". "
        + f"There has been no unscheduled move since {world.history_from}. Every later meeting is still to come."
    )

    def text_of(member: dict) -> ContractText:
        row = contracts[(member["venue"], member["id"])]
        return ContractText(venue=member["venue"], id=member["id"], title=row["title"], label=(row.get("outcome_label") or "").strip() or None, rules=row.get("rules") or "")

    tasks = []
    for key, members in sorted(groups.items(), key=lambda item: str(item[0])):
        first = next((relation for relation in members if relation["key"] in flagged), members[0])
        texts = [text_of(member) for member in first["members"]]
        tasks.append((members, first, texts, rules_request(first["statement"], [(contract, member["claim"]) for contract, member in zip(texts, first["members"])], settled=settled)))
    answers = ask_all(transport, [task[3] for task in tasks], workers=args.workers)
    missing = sum(answer is None for answer in answers)
    print(f"{len(chosen)} relations in {len(tasks)} groups, {len(tasks) - missing} answered by {transport.label}" + (f"; {missing} waiting in {run / 'requests'}" if missing else "") + (f" ({note})" if note else ""))
    if missing:
        return 2
    out, tally, quotes = {}, Counter(), [0, 0]
    for (members, first, texts, _), answer in zip(tasks, answers):
        comparison = read_rules(answer, texts)
        for difference in comparison.differences:
            quotes[0] += len(difference.quotes)
            quotes[1] += sum(quote["found"] for quote in difference.quotes)
        record = {
            "verdict": comparison.verdict, "summary": comparison.summary, "read_on": first["key"], "claims_misread": comparison.claims_misread,
            "differences": [{"aspect": d.aspect, "case": d.case, "severity": d.severity, "quotes": d.quotes} for d in comparison.differences],
        }  # fmt: skip
        for relation in members:
            out[relation["key"]] = record
            tally[(relation["type"], relation["strength"] + (" + move cap" if relation.get("needs_move_cap") else ""), comparison.verdict, relation["key"] in flagged)] += 1
    (run / "rule_checks.json").write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    print(f"quotes given {quotes[0]}, found in the rule texts {quotes[1]}")
    for (kind, strength, verdict, was_flagged), count in sorted(tally.items()):
        print(f"  {kind:<14} {strength:<32} {verdict:<16} {'flagged by the backtest' if was_flagged else 'not flagged':<24} {count:>4}")
    return 0


def run_pending(args: argparse.Namespace) -> int:
    store = Recorded(args.eval / args.run)
    waiting = sorted(path for path in (store.folder / "requests").glob("*.json") if not (store.folder / "responses" / path.name).exists())
    print(f"{len(waiting)} questions without an answer under {store.folder}")
    for start in range(0, len(waiting), args.batch):
        print(f"batch {start // args.batch + 1}: " + " ".join(path.name for path in waiting[start : start + args.batch]))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, handler in (("fed", run_fed), ("bench", run_bench), ("rules", run_rules), ("pending", run_pending)):
        sub = commands.add_parser(name)
        sub.add_argument("--eval", type=Path, required=True, help="the seeker_eval folder")
        sub.add_argument("--run", required=True, help="folder under --eval that holds this run's questions and answers")
        sub.add_argument("--workers", type=int, default=6)
        sub.add_argument("--show", type=int, default=25, help="how many disagreements to print")
        sub.add_argument("--as-of", default="2026-05-14")
        sub.add_argument("--labels", type=Path, help="bench: the past project's data folder")
        sub.add_argument("--batch", type=int, default=20)
        sub.add_argument("--relations", default="universe/relations_reference.json")
        sub.add_argument("--backtest", default="backtest_full", help="the backtest output folder under --eval")
        sub.set_defaults(handler=handler)
    args = parser.parse_args()
    if args.command == "bench" and args.labels is None:
        parser.error("bench needs --labels")
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
