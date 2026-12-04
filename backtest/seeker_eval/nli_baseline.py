#!/usr/bin/env python3
"""The baseline the relations are compared with: an off-the-shelf natural-language-inference model.

Each resolved contract is turned into a sentence ("<title> - yes."). For every pair of contracts
the model is asked, in both directions, whether one sentence entails, contradicts or is neutral
to the other. Its answers are read as relationships:

    A entails B and B entails A     the two pay in the same cases
    A entails B only                whenever A pays, B pays
    either contradicts the other    the two cannot both pay
    otherwise                       no relationship

and each relationship is checked against how the two contracts settled, exactly as the derived
relations are (``evaluate.py settlement``). The model sees titles only and knows nothing of rule
texts, dates or what has already settled - which is the point of the comparison.

It needs torch and transformers, which the project itself does not; run it in a throwaway
environment:

    HF_HOME=/Volumes/T7/data/seeker_eval/hf_cache uv run --no-project --python 3.12 --with torch --with transformers \
        python backtest/seeker_eval/nli_baseline.py /Volumes/T7/data/seeker_eval

The model (``cross-encoder/nli-roberta-base``, about 500 MB) is fetched from Hugging Face on first use.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
from collections import Counter
from pathlib import Path

MODEL = "cross-encoder/nli-roberta-base"  # trained on SNLI and MultiNLI; outputs contradiction, entailment, neutral


def sentence(row: dict) -> str:
    title = row["title"].strip()
    label = (row.get("outcome_label") or "").strip()
    if label and label.lower() not in title.lower():
        title = f"{title} ({label})"
    return f"{title} - yes."


def holds(kind: str, a: bool, b: bool) -> bool:
    return a == b if kind == "SAME" else (not (a and not b)) if kind == "IMPLIES" else not (a and b)


def informative(kind: str, a: bool, b: bool) -> bool:
    return True if kind == "SAME" else (a or not b) if kind == "IMPLIES" else (a or b)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", type=Path, help="the seeker_eval folder")
    parser.add_argument("--relations", default="universe/relations_reference.json")
    parser.add_argument("--claims", default="universe/reference_claims.jsonl")
    parser.add_argument("--batch", type=int, default=64)
    parser.add_argument("--threshold", type=float, default=0.5, help="probability a label needs to count")
    args = parser.parse_args()

    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    contracts = {(row["venue"], row["id"]): row for row in map(json.loads, open(args.root / "universe" / "contracts.jsonl", encoding="utf-8"))}
    modelled = {(row["venue"], row["id"]) for row in map(json.loads, open(args.root / args.claims, encoding="utf-8")) if row["claim"]["kind"] not in ("unmodelled", "numeric")}
    keys = sorted(key for key in modelled if contracts[key].get("result") in ("yes", "no"))
    outcome = {key: contracts[key]["result"] == "yes" for key in keys}
    pairs = list(itertools.combinations(keys, 2))
    print(f"{len(keys)} resolved contracts on the rate path, {len(pairs):,} pairs, {2 * len(pairs):,} inferences with {MODEL}", flush=True)

    device = "mps" if torch.backends.mps.is_available() else "cpu"
    tokenizer = AutoTokenizer.from_pretrained(MODEL)
    model = AutoModelForSequenceClassification.from_pretrained(MODEL).to(device).eval()
    labels = [model.config.id2label[index].lower() for index in range(model.config.num_labels)]
    entail, contra = labels.index("entailment"), labels.index("contradiction")
    text = {key: sentence(contracts[key]) for key in keys}

    directed = [(a, b) for a, b in pairs] + [(b, a) for a, b in pairs]
    scores: dict[tuple, tuple[float, float]] = {}
    began = time.time()
    with torch.no_grad():
        for start in range(0, len(directed), args.batch):
            chunk = directed[start : start + args.batch]
            encoded = tokenizer([text[a] for a, _ in chunk], [text[b] for _, b in chunk], padding=True, truncation=True, max_length=160, return_tensors="pt").to(device)
            probabilities = torch.softmax(model(**encoded).logits, dim=-1).cpu()
            for (a, b), row in zip(chunk, probabilities):
                scores[(a, b)] = (float(row[entail]), float(row[contra]))
            if start and start % (args.batch * 100) == 0:
                print(f"  {start:,} of {len(directed):,} ({time.time() - began:.0f}s)", flush=True)

    # The model's relationships.
    found: dict[tuple, str] = {}
    for a, b in pairs:
        forward, backward = scores[(a, b)], scores[(b, a)]
        if forward[0] >= args.threshold and backward[0] >= args.threshold:
            found[(a, b)] = "SAME"
        elif forward[0] >= args.threshold:
            found[(a, b)] = "IMPLIES"
        elif backward[0] >= args.threshold:
            found[(b, a)] = "IMPLIES"
        elif forward[1] >= args.threshold or backward[1] >= args.threshold:
            found[(a, b)] = "EXCLUSIVE"

    # The derived relations over the same contracts, pair by pair (before dropping the ones that follow from others).
    derived: dict[tuple, str] = {}
    for relation in json.loads((args.root / args.relations).read_text())["relations"]:
        members = [(member["venue"], member["id"]) for member in relation["members"]]
        if any(member not in outcome for member in members):
            continue
        if relation["shape"] in ("SAME", "IMPLIES"):
            derived[(members[0], members[1])] = relation["shape"]
        elif relation["shape"] == "OPPOSITE":
            derived[(members[0], members[1])] = "EXCLUSIVE"
        elif relation["shape"] in ("ONE_OF", "AT_MOST_ONE"):
            for a, b in itertools.combinations(members, 2):
                derived.setdefault((a, b), "EXCLUSIVE")

    def score(relationships: dict[tuple, str]) -> dict:
        tally: Counter = Counter()
        for (a, b), kind in relationships.items():
            ok, tells = holds(kind, outcome[a], outcome[b]), informative(kind, outcome[a], outcome[b])
            tally[(kind, "all")] += 1
            tally[(kind, "hold")] += ok
            tally[(kind, "could fail")] += tells
            tally[(kind, "could fail and held")] += tells and ok
        out = {}
        for kind in ("SAME", "IMPLIES", "EXCLUSIVE", "ALL"):
            pick = (lambda name: sum(value for (k, n), value in tally.items() if n == name)) if kind == "ALL" else (lambda name, kind=kind: tally[(kind, name)])
            total, could = pick("all"), pick("could fail")
            out[kind] = {
                "relationships": total,
                "consistent_with_settlement": pick("hold"),
                "share": round(pick("hold") / total, 4) if total else None,
                "could_have_failed": could,
                "of_those_held": pick("could fail and held"),
                "share_where_it_could_fail": round(pick("could fail and held") / could, 4) if could else None,
            }
        return out

    def undirected(relationships: dict[tuple, str]) -> dict[frozenset, tuple[str, tuple]]:
        return {frozenset(pair): (kind, pair if kind == "IMPLIES" else tuple(sorted(pair))) for pair, kind in relationships.items()}

    ours, theirs = undirected(derived), undirected(found)
    agree = sum(1 for pair, value in theirs.items() if ours.get(pair) == value)
    result = {
        "model": MODEL,
        "contracts": len(keys),
        "pairs": len(pairs),
        "threshold": args.threshold,
        "nli": score(found),
        "derived": score(derived),
        "nli_against_derived": {
            "nli_relationships": len(theirs),
            "derived_relationships": len(ours),
            "same_pair_same_relationship": agree,
            "nli_precision": round(agree / len(theirs), 4) if theirs else None,
            "nli_recall": round(agree / len(ours), 4) if ours else None,
        },
        "seconds": round(time.time() - began, 1),
    }
    out = args.root / "evaluation"
    out.mkdir(exist_ok=True)
    (out / "nli_baseline.json").write_text(json.dumps(result, indent=1) + "\n")
    (out / "nli_examples.json").write_text(json.dumps(
        [{"kind": kind, "a": text[a], "b": text[b], "a_resolved": outcome[a], "b_resolved": outcome[b], "holds": holds(kind, outcome[a], outcome[b]), "derived": ours.get(frozenset((a, b)), ("none",))[0]} for (a, b), kind in list(found.items())[:400]],
        indent=1, ensure_ascii=False) + "\n")  # fmt: skip
    for name in ("nli", "derived"):
        for kind, row in result[name].items():
            print(f"{name:<8} {kind:<10} {row['relationships']:>6} relationships, {row['consistent_with_settlement']:>6} consistent with settlement ({row['share'] if row['share'] is not None else '-'}); where settlement could contradict: {row['of_those_held']} of {row['could_have_failed']} ({row['share_where_it_could_fail'] if row['share_where_it_could_fail'] is not None else '-'})")
    print("NLI against the derived relations:", result["nli_against_derived"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
