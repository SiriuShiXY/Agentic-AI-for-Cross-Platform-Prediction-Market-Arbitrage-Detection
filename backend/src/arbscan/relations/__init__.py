"""Logical relations between contracts, and what each one is worth when prices violate it.

Two contracts on different venues - or on the same one - can be tied together by what they pay
on, not by their names:

    EQUIVALENT     A and B pay in exactly the same cases           P(A) = P(B)
    COMPLEMENT     exactly one of A and B pays                     P(A) + P(B) = 1
    SUBSET         whenever A pays, B pays                         P(A) <= P(B)
    PARTITION      exactly one of A1 ... An pays                   sum of P(Ai) = 1
    CROSS_HORIZON  an earlier contract decides, or bounds, a later one

The Seeker (``arbscan.agents.seeker``) reads each contract's rules and states what it pays on as a
``Claim`` (``claims``): a set of outcomes of a named quantity. Everything after that is code:

    world     the quantities, how they move, and which outcomes are still possible
    derive    which relation holds between claims, by going through every possible outcome
    basket    the positions that are worth at least a known amount if the relation holds,
              and what they cost at the prices and sizes in the order books

No relation is taken from a model's word. A model that states a claim wrongly produces a wrong
relation, which is why claims are checked against each other (the buckets of an event have to
tile it) and against the venues' own strike fields before anything is proposed.
"""
