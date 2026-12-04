"""Seeker Pairs: the tool behind the "Ask the Seeker" box.

An agent in Langflow calls it to answer "Give me some pairs of the contracts that are ...".
The tool decides nothing: it asks the scanner's own API for the relations the Seeker derived on
the run the desk works on and hands them over in a shape a model can quote. Which contracts are
tied, and how, was worked out by code in ``arbscan.relations``; no model is involved in that.
Which contracts that run covered - a recorded data folder and its window, or what the venues
list today - comes back with every answer as ``source``.

Three actions. The agent sees each one as a separate tool:

    find_pairs          contracts tied by one kind of relation, best first
    add_to_watchlist    put relations find_pairs returned on the watchlist, as candidates
    seeker_status       when the Seeker last ran and how much it has read

add_to_watchlist is the one action that changes anything, and what it may add is settled by the
API, not here and not by the model: only relations the Seeker's run holds, only strict
equivalences between a Kalshi and a Polymarket contract, a few per request, and always as a
candidate that a person still has to approve.

The four rules every Langflow tool component has to follow (three of them fail silently):

RULE 1  Module-level imports are flat and at the top of the file. Langflow runs only the
        top-level ``import`` lines and then the class body.
RULE 2  Anything else is imported INSIDE the method that uses it.
RULE 3  The tool NAME the agent sees is the Output's ``method``.
RULE 4  The tool DESCRIPTION is ``Output(info=...)``. One argument list is shared by all
        actions, so each description says which inputs it reads.

Install: this folder is mounted at LANGFLOW_COMPONENTS_PATH (see docker-compose.yml); the empty
``__init__.py`` beside this file is required. Langflow loads components when it starts, so an
edit here needs ``docker compose restart langflow``.
"""

from lfx.custom import Component
from lfx.io import MessageTextInput, Output
from lfx.schema import Data

DEFAULT_API = "http://api:8000"  # the scanner's API, by its service name on the compose network
MOST = 20  # pairs handed to the model at once

RELATIONS = {
    "EQUIVALENT": ("equivalent", "equivalence", "equivalents", "same", "identical"),
    "COMPLEMENT": ("complement", "complements", "complementary", "opposite", "opposites"),
    "SUBSET": ("subset", "subsets", "implies", "implication", "inclusion", "nested"),
    "PARTITION": ("partition", "partitions", "a partition", "exhaustive"),
    "CROSS_HORIZON": ("cross-horizon", "cross horizon", "cross_horizon", "crosshorizon", "horizon", "horizons"),
}
VENUES = {"cross": ("cross", "cross-venue", "cross venue", "across", "both", "both venues", "two venues"), "one": ("one", "same", "same venue", "single", "one venue")}
TIERS = {
    "strict": ("strict", "always", "strictly"),
    "calm": ("calm", "conditional", "no unscheduled move", "unless emergency"),
    "capped": ("capped", "move cap", "bounded"),
}
HOLDS = {
    "strict": "in every case that can still happen",
    "calm": "unless the Fed moves between scheduled meetings",
    "capped": "only while no single move exceeds 150 bp",
}

_DESC_FIND = (
    "Contracts on Kalshi and Polymarket that are tied by ONE kind of logical relation, as derived "
    "by code on the Seeker's run over the Fed contracts of the desk's data source, which is returned "
    "as `source` (a recorded data folder with its window and the day it is read as of, or what the "
    "venues list today). Kinds: equivalent (pay in exactly "
    "the same cases), complement (exactly one pays), subset (whenever one pays, the other pays), "
    "partition (exactly one contract of a set pays), cross_horizon (a tie between contracts "
    "decided on different days). Returns, best first, up to `limit` relations with: the relation "
    "in words, what must hold between the prices, how firmly it holds, each contract (venue, id, "
    "label, question, the claim it was read as, the day it is decided, link), the positions that "
    "pay at least $1 if the prices violate it, and under `watchlist` whether the pair is already on "
    "the watchlist, can be added, or cannot be added and why. Each relation has a short `ref`: pass "
    "refs to add_to_watchlist. Also returns `matching`, the number of relations that fit before the "
    "limit. No prices, no order books. Reads relation, venues, strictness, about, limit."
)

_DESC_ADD = (
    "Puts relations on the person's watchlist as candidates awaiting approval. Takes `refs`: the "
    "refs of relations that find_pairs returned, separated by commas. Call it once with all of "
    "them. Only a strict equivalence between one Kalshi and one Polymarket contract can be added, "
    "at most 5 per call; for every ref the answer says added, already_listed (with its review "
    "status), not_eligible, unknown or failed, and the reason. For a pair from a recorded data "
    "folder, `markets` says how its two contracts stand today: still open, or closed since, in "
    "which case only the recorded order books exist for it. Adding approves nothing: each "
    "added pair waits until a person approves or rejects it on the Watchlist page. Reads refs."
)

_DESC_STATUS = (
    "When the Seeker last ran and what it covered: the data source, how many contracts it saw, how many it "
    "could read into a claim (by naming rule or by a model), how many still wait for a model, how "
    "many relations it derived of each kind, and the Fed decisions it took as settled. Use it "
    "when asked how current or complete the pairs are. Reads no inputs."
)


class SeekerPairs(Component):
    display_name = "Seeker Pairs"
    description = "Relations between Kalshi and Polymarket contracts, as the Seeker derived them."
    icon = "git-compare"
    name = "SeekerPairs"

    inputs = [
        MessageTextInput(
            name="relation",
            display_name="Relation",
            info="The kind of relation: equivalent, complement, subset, partition or cross_horizon. Needed by find_pairs.",
            tool_mode=True,
        ),
        MessageTextInput(
            name="venues",
            display_name="Venues",
            info="'cross' for relations between a Kalshi and a Polymarket contract, 'one' for relations inside one venue. Empty means either.",
            tool_mode=True,
        ),
        MessageTextInput(
            name="strictness",
            display_name="Strictness",
            info=(
                "'strict' for relations that hold in every case, 'calm' for those that hold unless the Fed moves between "
                "scheduled meetings, 'capped' for those that rest on a limit to the size of a move. Empty means any, strict first."
            ),
            tool_mode=True,
        ),
        MessageTextInput(
            name="about",
            display_name="About",
            info="Optional words every returned relation must mention, e.g. 'June', 'KXFED-26DEC' or 'rate cuts in 2026'. Empty means no filter.",
            tool_mode=True,
        ),
        MessageTextInput(
            name="limit",
            display_name="Limit",
            info=f"How many relations to return, 1 to {MOST}. Defaults to 8.",
            value="8",
            tool_mode=True,
        ),
        MessageTextInput(
            name="refs",
            display_name="Refs",
            info="Refs of the relations to add, as find_pairs returned them, separated by commas. Read only by add_to_watchlist.",
            tool_mode=True,
        ),
        MessageTextInput(
            name="api_url",
            display_name="Scanner API",
            info="Address of the scanner's API as seen from the Langflow container. Empty means ARBSCAN_API_URL, then http://api:8000.",
            value="",
            advanced=True,
        ),
    ]

    # The method name is the tool name; info is the tool description.
    outputs = [
        Output(display_name="Find pairs", name="find_pairs", method="find_pairs", info=_DESC_FIND),
        Output(display_name="Add to watchlist", name="add_to_watchlist", method="add_to_watchlist", info=_DESC_ADD),
        Output(display_name="Seeker status", name="seeker_status", method="seeker_status", info=_DESC_STATUS),
    ]

    # -- helpers ------------------------------------------------------------

    def _call(self, path, query=None, body=None):
        """The scanner API's answer: GET with these parameters, or POST with this JSON body."""
        import json
        import os
        import urllib.error
        import urllib.parse
        import urllib.request

        base = (str(self.api_url or "").strip() or os.environ.get("ARBSCAN_API_URL") or DEFAULT_API).rstrip("/")
        url = f"{base}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        request = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers={"content-type": "application/json"}, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:300]
            msg = f"The scanner API answered HTTP {error.code} for {url}: {detail}"
            raise ValueError(msg) from error
        except OSError as error:
            msg = f"The scanner API could not be reached at {base} ({error}). Is the api service running?"
            raise ValueError(msg) from error

    @staticmethod
    def _choice(value, table, what):
        """The key of `table` a loosely written value stands for; empty stays empty."""
        text = str(value or "").strip().lower().replace("_", " ")
        if not text:
            return ""
        for key, words in table.items():
            if text == key.lower().replace("_", " ") or text in words:
                return key
        for key, words in table.items():  # "equivalent across venues" still means equivalent
            if any(word in text for word in sorted(words, key=len, reverse=True)):
                return key
        allowed = ", ".join(sorted(key.lower() for key in table))
        msg = f"`{what}` was {value!r}; it has to be one of: {allowed}."
        raise ValueError(msg)

    @staticmethod
    def _tier(item):
        if item.get("needs_move_cap"):
            return "capped"
        return "strict" if item.get("strength") == "STRICT" else "calm"

    # -- actions ------------------------------------------------------------

    def find_pairs(self) -> Data:
        relation = self._choice(self.relation, RELATIONS, "relation")
        if not relation:
            msg = "find_pairs needs `relation`: equivalent, complement, subset, partition or cross_horizon."
            raise ValueError(msg)
        venues = self._choice(self.venues, VENUES, "venues")
        tier = self._choice(self.strictness, TIERS, "strictness")
        try:
            limit = max(1, min(MOST, int(str(self.limit or "8").strip())))
        except ValueError:
            limit = 8
        query = {"type": relation, "limit": limit}
        if venues:
            query["where"] = venues
        if tier:
            query["tier"] = tier
        about = str(self.about or "").strip()
        if about:
            query["q"] = about
        answer = self._call("/api/agents/seeker", query)
        run = answer.get("run") or {}
        if not run:
            return Data(data={"relation": relation.lower(), "matching": 0, "pairs": [], "note": "The Seeker has not run yet. Start it with `make seeker-fed`."})

        pairs = []
        for item in answer.get("recommendations") or []:
            names = {(member["venue"], member["id"]): f"{member['venue'].title()} {member.get('label') or member['id']}" for member in item.get("members") or []}
            if item.get("on_watchlist"):
                watchlist = "already on the watchlist"
            elif item.get("cannot_add_because"):
                watchlist = f"cannot be added: {item['cannot_add_because']}"
            else:
                watchlist = "can be added with add_to_watchlist"
            pairs.append(
                {
                    "ref": item.get("ref"),
                    "relation": item.get("statement"),
                    "must_hold": item.get("must_hold"),
                    "holds": HOLDS[self._tier(item)],
                    "across_venues": bool(item.get("cross_venue")),
                    "watchlist": watchlist,
                    "contracts": [
                        {
                            "venue": member.get("venue"),
                            "id": member.get("id"),
                            "label": member.get("label"),
                            "question": member.get("title"),
                            "read_as": member.get("claim"),
                            "decided_on": member.get("decided_by"),
                            "link": member.get("url"),
                        }
                        for member in item.get("members") or []
                    ],
                    "trades_if_violated": [
                        {
                            "buy": [f"{leg['side']} of {names.get((leg['venue'], leg['id']), leg['id'])}" for leg in basket.get("legs") or []],
                            "worth_it_when": basket.get("when"),
                            "pays_at_least": basket.get("floor"),
                        }
                        for basket in item.get("baskets") or []
                    ],
                    "notes": item.get("notes") or [],
                }
            )
        return Data(
            data={
                "source": answer.get("source"),
                "relation": relation.lower(),
                "filters": {"venues": venues or "any", "strictness": tier or "any", "about": about or None},
                "matching": answer.get("matching", len(pairs)),
                "returned": len(pairs),
                "pairs": pairs,
                "seeker_run": {"started_at": run.get("started_at"), "summary": run.get("headline")},
                "caveat": "Relations are derived from each contract's stated claim. Before trading on one, a person compares the two rule texts; nothing here is approved.",
            }
        )

    def add_to_watchlist(self) -> Data:
        import re

        refs = [ref for ref in re.split(r"[\s,;]+", str(self.refs or "").strip()) if ref]
        if not refs:
            msg = "add_to_watchlist needs `refs`: the refs of relations find_pairs returned, separated by commas."
            raise ValueError(msg)
        answer = self._call("/api/desk/propose", body={"refs": refs[:20]})
        return Data(
            data={
                "added": answer.get("added"),
                "already_on_the_watchlist": answer.get("already_listed"),
                "not_added": answer.get("not_added"),
                "results": [
                    {
                        "ref": item.get("ref"),
                        "outcome": item.get("status"),
                        "relation": item.get("relation"),
                        "review_status": item.get("review_status"),
                        "reason": item.get("reason"),
                        "markets": item.get("markets"),
                        "review_page": item.get("page"),
                    }
                    for item in answer.get("results") or []
                ],
                "note": answer.get("note"),
            }
        )

    def seeker_status(self) -> Data:
        answer = self._call("/api/agents/seeker", {"limit": 1})
        run, report = answer.get("run") or {}, answer.get("report") or {}
        if not run:
            return Data(data={"ran": False, "note": "The Seeker has not run yet."})
        return Data(
            data={
                "ran": True,
                "source": answer.get("source"),
                "started_at": run.get("started_at"),
                "finished_at": run.get("finished_at"),
                "status": run.get("status"),
                "summary": run.get("headline"),
                "contracts": report.get("contracts"),
                "read_by_naming_rule": report.get("claims_by_rule"),
                "read_by_model": report.get("claims_by_model"),
                "waiting_for_a_model": report.get("waiting_for_model"),
                "relations": report.get("relations"),
                "relations_by_kind": report.get("by_type"),
                "relations_kept_for_listing": answer.get("stored"),
                "as_of": report.get("as_of"),
                "upper_bound_percent": report.get("upper_bound_percent"),
                "settled_moves": report.get("settled_moves"),
                "notes": report.get("notes"),
            }
        )
