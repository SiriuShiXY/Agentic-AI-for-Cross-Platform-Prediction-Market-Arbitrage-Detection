"""The rules-reading Seeker: the benchmark's tool-calling agent, run as a Langflow agent over the Fed contracts.

    check.py   the tool, check_sets: exact set arithmetic decides "same", "complement" or neither
    prompt.py  the agent's instructions (the benchmark agent's prompt with the rules)
    items.py   one Kalshi contract and its Polymarket candidates, with both rule texts
    tool.py    the tool as the scanner's API runs it for the agent, and the record of its calls
    run.py     one run over a data folder (python -m arbscan.agents.rules_seeker)
"""
