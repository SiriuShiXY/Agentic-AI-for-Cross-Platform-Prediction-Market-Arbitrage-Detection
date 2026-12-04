"""The agents that prepare what the scanner trades on.

The pairing side runs once a day, in this order:

    Verifier   reads both venues' fee rules and the topic's listed contracts, checks the scanner's
               own fee code against the examples the venues publish, and queues what is new
    Seeker     takes that queue, states what each contract pays on, and derives how the contracts
               are tied to each other: the same bet on the other venue, but also complements,
               subsets, partitions and ties across horizons (``python -m arbscan.agents.seeker``)
    a person   approves or rejects each proposed pair on the Watchlist page; the other
               relations are served by ``GET /api/agents/seeker``

Only an approved pair reaches the trading side. An agent never approves anything, and nothing an
agent writes changes a price: fees used in pricing still come from the venue adapters.
"""
