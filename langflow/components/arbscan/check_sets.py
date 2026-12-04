"""Check Sets: the one tool of the rules-reading Seeker agent (flow "seeker-agent").

The agent writes the Kalshi contract and each Polymarket candidate as a set of outcomes and calls
this tool. The tool decides nothing itself: it forwards the call to the scanner's API
(``POST /api/seeker-agent/check``), where ``arbscan.agents.rules_seeker`` decides by exact set
arithmetic whether a group of the Polymarket markets has the Kalshi YES set ("same"), its NO set
("complement") or neither, keeps the call with the run, and returns the verdict with its reason.

Langflow tool rules (see seeker_pairs.py beside this file): flat imports at the top, other
imports inside the method, the tool name is the Output's method, its description the Output's info.
"""

from lfx.custom import Component
from lfx.io import MessageTextInput, Output
from lfx.schema import Data

DEFAULT_API = "http://api:8000"

_DESC = (
    "Compares the sets by exact set arithmetic and returns a verdict with the reason. "
    '"same": a group of the Polymarket markets has exactly the Kalshi YES set. '
    '"complement": a group has exactly the Kalshi NO set. '
    '"no_match": no group does. '
    '"needs_rules": a group does, but only with a market that carries a doubt, so the match is held back. '
    '"needs_review": the same, when the rules of both sides were in the input: a person has to look. '
    '"invalid": the input broke a rule; the message says which. '
    "Takes one argument, `call`: the JSON object described in your instructions under THE TOOL HERE, "
    "with the input's key copied exactly."
)


class CheckSets(Component):
    display_name = "Check Sets"
    description = "The rules-reading Seeker's tool: exact set arithmetic over the sets the agent wrote, decided by the scanner."
    icon = "sigma"
    name = "CheckSets"

    inputs = [
        MessageTextInput(
            name="call",
            display_name="Call",
            info="The arguments of check_sets as one JSON object: key, variable, domain, universe, kalshi, candidates, revision.",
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

    outputs = [Output(display_name="Check sets", name="check_sets", method="check_sets", info=_DESC)]

    def check_sets(self) -> Data:
        import json
        import os
        import urllib.error
        import urllib.request

        base = (str(self.api_url or "").strip() or os.environ.get("ARBSCAN_API_URL") or DEFAULT_API).rstrip("/")
        body = json.dumps({"call": str(self.call or "")}).encode()
        request = urllib.request.Request(f"{base}/api/seeker-agent/check", data=body, headers={"content-type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return Data(data=json.loads(response.read()))
        except urllib.error.HTTPError as error:
            msg = f"The scanner API answered HTTP {error.code}: {error.read().decode(errors='replace')[:300]}"
            raise ValueError(msg) from error
        except OSError as error:
            msg = f"The scanner API could not be reached at {base} ({error}). Is the api service running?"
            raise ValueError(msg) from error
