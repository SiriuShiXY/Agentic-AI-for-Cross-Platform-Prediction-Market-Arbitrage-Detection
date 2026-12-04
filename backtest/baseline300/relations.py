"""Every relation between one Kalshi market and Polymarket markets that a hedge can be built on. Set arithmetic only.

agent.py's check_sets decides "same" and "complement". The backtest (experiments/fed_replay) also
prices one-sided relations and groups, so this file finds them from the same sets:

    equivalent          the candidate has exactly the Kalshi YES set       NO K + YES P,  YES K + NO P
    complement          exactly the Kalshi NO set                          YES K + YES P, NO K + NO P
    kalshi_inside       Kalshi YES forces the candidate YES                NO K + YES P
    polymarket_inside   the candidate YES forces Kalshi YES                YES K + NO P
    exclusive           the two cannot both be YES                         NO K + NO P
    exhaustive          at least one of the two is YES                     YES K + YES P
    cover_yes           several candidates, no two both YES, together      NO K + YES of each
                        YES wherever Kalshi is YES
    cover_no            the same for the Kalshi NO side                    YES K + YES of each

Every hedge pays at least 1 whatever happens. A candidate comes with a "fit":
    exact      it is YES on exactly the outcomes of its set
    at_least   it is YES on these outcomes for certain, and perhaps on others (a wider window, say)
    at_most    it can be YES only on these outcomes, and may be NO even there (a narrower window)
An "at_least" candidate can only contain the Kalshi side or complete it; an "at_most" candidate can
only lie inside it or exclude it. Groups are built from exact candidates.

Each relation is looked for twice: on the sets as written (basis "exact") and, when the variable
has a step, on the multiples of that step only (basis "grid": it holds as long as the variable
stays on the grid, for example a rate that moves in quarter points). Candidates are compared
within their own Polymarket event, and of several hedges with the same Kalshi leg only the
tightest is kept: "above 4.25" lies inside "4.25 or more", so "4 or more" is not reported as well.
"""
from __future__ import annotations

import sympy as s

FITS = ('exact', 'at_least', 'at_most')
SINGLE = ('equivalent', 'complement', 'kalshi_inside', 'polymarket_inside', 'exclusive', 'exhaustive')
COVERS = ('cover_yes', 'cover_no')
TYPES = SINGLE + COVERS
# what to buy on each side: (Kalshi outcome, outcome of every Polymarket market of the relation)
HEDGES = {'equivalent': (('NO', 'YES'), ('YES', 'NO')), 'complement': (('YES', 'YES'), ('NO', 'NO')),
          'kalshi_inside': (('NO', 'YES'),), 'polymarket_inside': (('YES', 'NO'),),
          'exclusive': (('NO', 'NO'),), 'exhaustive': (('YES', 'YES'),),
          'cover_yes': (('NO', 'YES'),), 'cover_no': (('YES', 'YES'),)}
SAYS = {'equivalent': 'has exactly the Kalshi YES set', 'complement': 'has exactly the Kalshi NO set',
        'kalshi_inside': 'is YES whenever Kalshi is YES', 'polymarket_inside': 'can be YES only when Kalshi is YES',
        'exclusive': 'and Kalshi cannot both be YES', 'exhaustive': 'or Kalshi is always YES',
        'cover_yes': 'together are YES wherever Kalshi is YES', 'cover_no': 'together are YES wherever Kalshi is NO'}


def _empty(x) -> bool:
    if x.is_empty is None:
        raise ValueError('undecidable set operation')
    return bool(x.is_empty)


def _pieces(x) -> list[tuple]:
    if isinstance(x, s.Union):
        return [p for arg in x.args for p in _pieces(arg)]
    if isinstance(x, s.Interval):
        return [(x.start, x.end, bool(x.left_open), bool(x.right_open))]
    if isinstance(x, s.FiniteSet):
        return [(v, v, False, False) for v in x.args]
    raise ValueError(f'unexpected set {x}')


def no_point(x, step=None) -> bool:
    """True when the set holds nothing: no outcome at all, or with a step no multiple of the step."""
    if _empty(x):
        return True
    if step is None:
        return False
    for lo, hi, left_open, right_open in _pieces(x):
        if lo == -s.oo or hi == s.oo:
            return False
        first, last = s.ceiling(lo / step), s.floor(hi / step)
        if left_open and first * step == lo:
            first += 1
        if right_open and last * step == hi:
            last -= 1
        if first <= last:
            return False
    return True


def _strictly_inside(x, y, none) -> bool:
    return none(x - y) and not none(y - x)


def _one_basis(a, u, cands: dict, events: dict, none) -> list[dict]:
    """The relations on one basis. cands: {id: (set, fit)}; events: {id: the Polymarket event it belongs to}.

    Every relation is one or two hedges: a Kalshi leg plus Polymarket legs that surely pay wherever the
    Kalshi leg does not. Hedges with the same Kalshi leg inside one Polymarket event are compared by
    where their Polymarket legs pay: one whose legs pay on strictly less is cheaper in a consistent
    book, so the wider one is dropped ("4 or more" beside "4.25 or more"; "not the 3.00 bucket" beside
    "one of the buckets up to 2.75"). Equal sets are kept side by side; of an equal single market and
    a group, the single market."""
    rest = u - a
    if none(a) or none(rest):                  # on this basis the Kalshi market is always NO or always YES
        return []
    hedges = []                                # (event, Kalshi leg, kind, ids, where the Polymarket legs pay)
    for i, (b, fit) in sorted(cands.items()):
        if none(b) or none(u - b):             # never YES, or always YES: it says nothing about Kalshi
            continue
        e = str(events.get(i))
        if fit in ('exact', 'at_least'):       # YES for certain on b
            if none(a - b):
                hedges.append((e, 'NO', 'kalshi_inside', [i], b))
            if none(rest - b):
                hedges.append((e, 'YES', 'exhaustive', [i], b))
        if fit in ('exact', 'at_most'):        # NO for certain outside b
            if none(b - a):
                hedges.append((e, 'YES', 'polymarket_inside', [i], u - b))
            if none(b.intersect(a)):
                hedges.append((e, 'NO', 'exclusive', [i], u - b))
    # groups: the exact candidates of one event that touch a side, no two of them both YES, nothing of the side left over
    for e in sorted({str(events.get(i)) for i in cands}):
        exact = {i: b for i, (b, fit) in cands.items()
                 if fit == 'exact' and str(events.get(i)) == e and not none(b) and not none(u - b)}
        for name, side, leg in (('cover_yes', a, 'NO'), ('cover_no', rest, 'YES')):
            touch = sorted(i for i, b in exact.items() if not none(b.intersect(side)))
            if len(touch) < 2 or any(not none(exact[i].intersect(exact[j])) for n, i in enumerate(touch) for j in touch[n + 1:]):
                continue
            union = s.Union(*(exact[i] for i in touch))
            if none(side - union) and not none(u - union):   # if they cover everything, the Kalshi leg adds nothing
                hedges.append((e, leg, name, touch, union))
    kept = []
    for h in hedges:
        beaten = False
        for g in hedges:
            if g is h or g[0] != h[0] or g[1] != h[1]:
                continue
            if _strictly_inside(g[4], h[4], none) or (len(g[3]) < len(h[3]) and none(g[4] - h[4]) and none(h[4] - g[4])):
                beaten = True
                break
        if not beaten:
            kept.append(h)
    out, single = [], {}
    for e, leg, kind, ids, where in kept:
        if kind in COVERS:
            out.append({'relation': kind, 'ids': ids})
        else:
            single.setdefault(ids[0], set()).add(kind)
    for i in sorted(single):
        f = single[i]
        if {'kalshi_inside', 'polymarket_inside'} <= f:
            out.append({'relation': 'equivalent', 'ids': [i]})
            f = f - {'kalshi_inside', 'polymarket_inside'}
        if {'exclusive', 'exhaustive'} <= f:
            out.append({'relation': 'complement', 'ids': [i]})
            f = f - {'exclusive', 'exhaustive'}
        out.extend({'relation': kind, 'ids': [i]} for kind in SINGLE[2:] if kind in f)
    order = {k: n for n, k in enumerate(TYPES)}
    return sorted(out, key=lambda r: (order[r['relation']], r['ids']))


def find(a, u, cands: dict, events: dict | None = None, step=None) -> list[dict]:
    """Every relation between the Kalshi YES set `a` (inside the universe `u`) and the candidates.

    cands: {id: (sympy set, fit)}. Returns [{'relation', 'ids', 'basis': 'exact' | 'grid'}], the exact
    ones first; a relation that already holds exactly is not listed again for the grid."""
    events = events or {}
    out = [{**r, 'basis': 'exact'} for r in _one_basis(a, u, cands, events, _empty)]
    if step is not None:
        seen = {(r['relation'], tuple(r['ids'])) for r in out}
        for r in _one_basis(a, u, cands, events, lambda x: no_point(x, step)):
            if (r['relation'], tuple(r['ids'])) not in seen:
                out.append({**r, 'basis': 'grid'})
    return out


def legs(relation: str, ids: list) -> list[list]:
    """The hedges of a relation: each a list of [side, market, outcome] with side 'kalshi' or 'polymarket'.
    The Kalshi leg carries no id here: the caller knows the market."""
    return [[['kalshi', None, k]] + [['polymarket', i, p] for i in ids] for k, p in HEDGES[relation]]


def say(relation: str, ids: list) -> str:
    """One relation in words, for the tool's message."""
    who = ('Candidate ' + str(ids[0])) if len(ids) == 1 else 'Candidates ' + ', '.join(map(str, ids))
    buy = ' or '.join(f'{k} Kalshi + ' + ' + '.join(f'{p} {i}' for i in ids) for k, p in HEDGES[relation])
    return f'{who} {SAYS[relation]} (buy {buy}: pays at least 1)'
