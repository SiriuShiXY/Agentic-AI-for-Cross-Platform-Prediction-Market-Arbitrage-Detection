"""check_sets: the Seeker's one tool, decided by exact set arithmetic. The one copy.

The model writes each market as a set of outcomes; this code, never the model, says whether a
group of Polymarket markets has the Kalshi market's YES set ("same"), its NO set ("complement"),
and in relations mode which one-sided relations and groups hold (``relations.py``). The benchmark
agent (``backtest/baseline300/agent.py``) calls it in-process; the agent in Langflow calls it through
the scanner's API (``tool.py``).

An item is one Kalshi market and its candidate Polymarket markets:
    {"ticker", "series", "title", "sub", "candidates": [{"id": int, "question": str, ...}]}
``texts`` carries the rules the model was shown: {"kalshi": {field: text}, <candidate id>: {...}}.
"""
from __future__ import annotations

import re
from decimal import Decimal

import sympy as s

from arbscan.agents.rules_seeker import relations
from arbscan.agents.rules_seeker.prompt import KINDS, MATCH, MAX_CALLS  # noqa: F401  (MAX_CALLS: the loop's limit)
from arbscan.semantic_matching.logic import empty, intervals

class Bad(ValueError):
    """Input that breaks a rule. The text goes back to the model, so it says what to fix."""


# The rules fields a model is shown: the rules text. Titles are in the record already. When trading was
# to end (close_time, endDate) is left out: it is not the deadline the rules name, and the two venues


_MARKS = str.maketrans({'‘': "'", '’': "'", '“': '"', '”': '"', '–': '-', '—': '-', '−': '-', ' ': ' '})
HALF = s.Rational(1, 2)
KEY = {'integer': 'ranges', 'continuous': 'intervals', 'categorical': 'values'}
SHAPE = {'integer': '{"ranges": [{"lo": 76, "hi": 100}]}',
         'continuous': '{"intervals": [{"lo": "15", "hi": "20", "left_closed": true, "right_closed": false}]}',
         'categorical': '{"values": ["Anora"]}'}


def _plain(text) -> str:
    """Case, spacing and the style of quotes and dashes do not count when words are compared."""
    return ' '.join(str(text).translate(_MARKS).casefold().split())


def _listing(xs, cap: int = 8) -> str:
    xs = [str(x) for x in xs]
    if len(xs) > cap:
        xs = xs[:cap] + [f'{len(xs) - cap} more']
    return xs[0] if len(xs) == 1 else ', '.join(xs[:-1]) + ' and ' + xs[-1]


def _num(v) -> str:
    v = s.Rational(v)
    return str(v.p) if v.q == 1 else format(Decimal(int(v.p)) / Decimal(int(v.q)), 'f')


def _parts(x) -> list[tuple]:
    """A sympy set of numbers as sorted (lo, hi, left_open, right_open) pieces."""
    if isinstance(x, s.Union):
        return sorted((p for arg in x.args for p in _parts(arg)), key=lambda p: (float(p[0]), float(p[1])))
    if isinstance(x, s.Interval):
        return [(x.start, x.end, bool(x.left_open), bool(x.right_open))]
    if isinstance(x, s.FiniteSet):
        return [(v, v, False, False) for v in sorted(x.args)]
    raise ValueError(f'unexpected set {x}')


def _show(x, domain: str, names: list[str]) -> str:
    """A set in the prompt's own notation: 76..100, [15, 20), Anora. Only for messages."""
    try:
        if empty(x):
            return 'nothing'
        if domain == 'categorical':
            return _listing(names[int(c)] for c in sorted(x.args))
        out = []
        for lo, hi, left_open, right_open in _parts(x):
            if domain == 'integer':            # (lo - 1/2, hi + 1/2] stands for the whole numbers lo..hi
                a, b = (None if lo == -s.oo else lo + HALF), (None if hi == s.oo else hi - HALF)
                out.append('every whole number' if a is None and b is None else f'{b} and below' if a is None
                           else f'{a} and up' if b is None else str(a) if a == b else f'{a}..{b}')
            elif lo == hi:
                out.append('{' + _num(lo) + '}')
            else:
                out.append(('(' if left_open else '[') + ('-inf' if lo == -s.oo else _num(lo)) + ', '
                           + ('inf' if hi == s.oo else _num(hi)) + (')' if right_open else ']'))
        return _listing(out)
    except Exception:
        return str(x)


def _whole(x) -> int:
    if isinstance(x, float) and x.is_integer():
        x = int(x)
    if isinstance(x, str) and re.fullmatch(r'[+-]?\d{1,15}', x.strip()):
        x = int(x)
    if type(x) is not int or abs(x) > 10 ** 15:
        raise Bad('in the integer domain "lo" and "hi" are whole numbers or null; decimals need the continuous domain')
    return x


def _name(x) -> str:
    """One spelling per outcome: case, spacing and quote style do not make a new outcome."""
    if isinstance(x, float) and x.is_integer():
        x = int(x)
    if isinstance(x, bool) or not isinstance(x, (str, int, float)) or not str(x).strip():
        raise Bad('an outcome is a non-empty string')
    return _plain(x)


def _set(part, domain: str, codes: dict):
    """One set of the call as a sympy set."""
    if domain == 'categorical' and isinstance(part, list):
        part = {'values': part}                # the prompt writes the yes/no universe as a bare list
    body = part.get(KEY[domain]) if isinstance(part, dict) else None
    if not isinstance(body, list) or len(body) > 1000:
        raise Bad(f'in the {domain} domain a set is written {SHAPE[domain]}')
    if domain == 'integer':
        out = s.EmptySet
        for r in body:
            if not isinstance(r, dict) or not {'lo', 'hi'} <= set(r):
                raise Bad('a range is written {"lo": 76, "hi": 100}')
            lo, hi = (None if r[k] is None else _whole(r[k]) for k in ('lo', 'hi'))
            if lo is not None and hi is not None and lo > hi:
                raise Bad(f'the range {lo}..{hi} is reversed')
            out = out.union(s.Interval(-s.oo if lo is None else lo - HALF, s.oo if hi is None else hi + HALF, True, False))
        return out
    if domain == 'continuous':
        try:
            return intervals(body)
        except (KeyError, TypeError, ValueError) as exc:
            raise Bad('an interval is written {"lo": "15", "hi": "20", "left_closed": true, "right_closed": false} '
                      f'({type(exc).__name__}: {exc})') from None
    spelled = [_name(v) for v in body]
    unknown = [str(v) for v, n in zip(body, spelled) if n not in codes]
    if unknown:
        raise Bad(f'{_listing(map(repr, unknown))} {"is" if len(unknown) == 1 else "are"} not in the universe; '
                  'spell each outcome as the universe does, or add it to the universe')
    return s.FiniteSet(*(codes[n] for n in spelled))


def _universe(part, domain: str):
    """(sympy set, {outcome spelling: code}, [outcome as written]). Named outcomes become their
    position in the universe: sympy cannot tell two symbols apart, but it can tell 0 from 1."""
    codes, names = {}, []
    if domain == 'categorical':
        body = part if isinstance(part, list) else part.get('values') if isinstance(part, dict) else None
        if not isinstance(body, list) or len(body) > 1000:
            raise Bad(f'in the categorical domain a set is written {SHAPE["categorical"]}')
        for v in body:
            n = _name(v)
            if n in codes:
                raise Bad(f'{str(v)!r} is listed twice; spell each outcome one way')
            codes[n] = len(names)
            names.append(str(v).strip())
    u = _set(part, domain, codes)
    if empty(u):
        raise Bad('it is empty')
    return u, codes, names


def _doubt(d, item: dict, question: str, ours_rules: dict | None = None, theirs_rules: dict | None = None) -> dict:
    """A doubt as it is stored. Both quotes must be words of the two titles, and must differ. Where
    the input carries the rules of a side, the quote from that side may be words of its rules."""
    if not isinstance(d, dict) or d.get('kind') not in KINDS:
        raise Bad('a doubt is written {"kind": "entity" | "deadline" | "source" | "event", '
                  '"kalshi_words": "...", "polymarket_words": "..."}')
    theirs, ours = d.get('polymarket_words'), d.get('kalshi_words')
    if not all(isinstance(w, str) and _plain(w) and len(w) <= 200 for w in (ours, theirs)):
        raise Bad('a doubt quotes the differing words of both titles')
    if not any(_plain(ours) in _plain(t) for t in (item['title'], item['sub'], *(ours_rules or {}).values())):
        raise Bad(f'the doubt quotes {ours!r}, which is not in the Kalshi title'
                  + (' or rules; copy the words exactly' if ours_rules else '; copy the words from the title'))
    if not any(_plain(theirs) in _plain(t) for t in (question, *(theirs_rules or {}).values())):
        raise Bad(f"the doubt quotes {theirs!r}, which is not in this market's title"
                  + (' or rules; copy the words exactly' if theirs_rules else '; copy the words from the title'))
    if _plain(ours) == _plain(theirs):
        raise Bad(f'the doubt quotes the same words, {ours!r}, from both titles; a doubt is about words that differ')
    return {'kind': d['kind'], 'kalshi_words': ours.strip(), 'polymarket_words': theirs.strip()}


def _cover(target, cands: dict, none=empty) -> tuple[list[int], object]:
    """The candidates inside `target` that are not strictly inside another one, and their union
    (nested thresholds such as "at least 80" and "at least 82" are not a partition). `none` says
    when a set holds nothing: `empty`, or in relations mode "no multiple of the step"."""
    inside = {i: b for i, b in cands.items() if none(b - target)}
    top = sorted(i for i, b in inside.items()
                 if not any(j != i and none(b - c) and not none(c - b) for j, c in inside.items()))
    return top, (s.Union(*(inside[i] for i in top)) if top else s.EmptySet)


def _decide(a, rest, cands: dict, none=empty) -> dict:
    """bench.solve_one's order: the same YES set first, then the exact complement, else nothing."""
    yes = _cover(a, cands, none)
    if yes[0] and none(a - yes[1]):            # the union lies inside the target, so this is equality
        return {'verdict': 'same', 'ids': yes[0], 'yes': yes, 'no': None}
    no = _cover(rest, cands, none)
    if no[0] and none(rest - no[1]):
        return {'verdict': 'complement', 'ids': no[0], 'yes': yes, 'no': no}
    return {'verdict': 'no_match', 'ids': [], 'yes': yes, 'no': no}


def _step(x, domain: str):
    """The step of the variable as a sympy number, or None. Named outcomes have no step."""
    if x is None or domain == 'categorical':
        return None
    try:
        step = s.Rational(str(x).strip())
    except (TypeError, ValueError):
        raise Bad('"step" is a number such as "0.25" or 25, or null') from None
    if not step.is_finite or step <= 0:
        raise Bad('"step" must be greater than 0, or null')
    if domain == 'integer' and step.q != 1:
        raise Bad('in the integer domain "step" is a whole number, or null')
    return step


def _side(name: str, target, cover: tuple, show) -> str:
    top, union = cover
    if not top:
        return f'Inside {name}: no candidate.'
    one = len(top) == 1
    return (f'Inside {name}: {_listing(top)} cover{"s" if one else ""} {show(union)} '
            f'and miss{"es" if one else ""} {show(target - union)}.')


def _invalid(problems: list[str], doubts: dict | None = None) -> dict:
    text = problems[0] if len(problems) == 1 else ' '.join(f'({n}) {p}' for n, p in enumerate(problems[:6], 1))
    more = f' (and {len(problems) - 6} more)' if len(problems) > 6 else ''
    return {'verdict': 'invalid', 'polymarket_ids': [], 'detail': f'Fix this and call check_sets again: {text}{more}.',
            '_log': {'problems': problems, 'doubts': {str(i): d for i, d in (doubts or {}).items()}}}


def check_sets(args, item: dict, standing: dict | None = None, texts: dict | None = None, rel: bool = False) -> dict:
    """The tool. `args` is the model's call, `item` the benchmark market it is about.

    Returns {verdict, polymarket_ids, detail} for the model, plus '_log' for the record only.
        same         a group of undoubted candidates has exactly the Kalshi YES set
        complement   ... exactly the Kalshi NO set (the benchmark counts the opposite as equivalent)
        no_match     no group does, even with the doubted candidates counted in
        needs_rules  a group does, but only with a doubted candidate; or the Kalshi market has no set
        invalid      the call broke a rule; detail names every problem found
    A doubted candidate that turns out to mean something else is a null, and a match that stands
    without it stands either way: so a match from undoubted candidates alone is returned, and one
    that needs a doubted candidate is held back.
    `standing` holds the doubts of earlier calls of the same conversation, {id: doubt}. A doubt
    once raised stays while that market has a set: the model cannot drop it to free a match.

    `texts` is given when the input carries the rules (see stored_rules). Whether two rules mean
    the same is the model's judgement, made before it calls: a market it finds different comes as
    null, one it cannot settle comes with a doubt. The sets are decided as above. Two things differ:
    a doubt may quote the rules of a side as well as its title, and
        needs_review  a group fits only with doubted candidates, and the model had the rules of both
                      sides for each of them; or the Kalshi market has no set although its rules
                      were there. More rules text cannot settle it: a person has to look.

    `rel` is the relations mode (see relations.py and SYSTEM_REL). The call then also carries a
    "step" and a "fit" per candidate, "same" and "complement" are also looked for on the multiples
    of the step, and the result lists every relation found under 'relations':
        related       no group is the same or the complement, but a one-sided relation or a group
                      holds without any doubted candidate
    """
    try:
        return _check(args, item, standing or {}, texts, rel)
    except Exception as exc:                   # the arithmetic itself failed: never guess
        return _invalid([f'the sets could not be compared ({type(exc).__name__}: {str(exc)[:120]})'])


def _check(args, item: dict, standing: dict, texts: dict | None = None, rel: bool = False) -> dict:
    have = texts or {}                         # the rules in the input, per market; empty for a titles-only run
    both = lambda i: bool(have.get('kalshi') and have.get(i))   # noqa: E731  (the model had the rules of both sides)
    if not isinstance(args, dict):
        return _invalid(['the arguments must be one JSON object'])
    if 'kalshi' not in args:
        return _invalid(['"kalshi" is missing: give the YES set of the Kalshi market, or null if its title cannot be written as a set'])
    if args['kalshi'] is None and have.get('kalshi'):
        return {'verdict': 'needs_review', 'polymarket_ids': [],
                'detail': 'The Kalshi market has no set even with its rules, so a person has to look.',
                '_log': {'cause': 'no Kalshi set', 'doubts': {}}}
    if args['kalshi'] is None:
        return {'verdict': 'needs_rules', 'polymarket_ids': [],
                'detail': 'The Kalshi market has no set, so nothing can be compared from the titles.',
                '_log': {'cause': 'no Kalshi set', 'doubts': {}}}
    domain = args.get('domain')
    if domain not in KEY:
        return _invalid(['"domain" must be "integer", "continuous" or "categorical"'])
    listed = args.get('candidates')
    if not isinstance(listed, list) or not all(isinstance(c, dict) for c in listed):
        return _invalid(['"candidates" is a list of {"id": ..., "set": ..., "doubt": ...}, one for every Polymarket market'])
    try:
        u, codes, names = _universe(args.get('universe'), domain)
    except Bad as exc:
        return _invalid([f'universe: {exc}'])
    show = lambda x: _show(x, domain, names)   # noqa: E731
    step, fits = None, {}
    if rel:
        try:
            step = _step(args.get('step'), domain)
        except Bad as exc:
            return _invalid([f'step: {exc}'])

    problems, notes, kept, sets, doubts, seen, a = [], [], [], {}, {}, set(), None
    try:
        a = _set(args['kalshi'], domain, codes)
        if not empty(a - u):
            problems.append(f'kalshi: {show(a - u)} is outside the universe')
        elif empty(a):
            problems.append('kalshi: the YES set is empty; write the outcomes that resolve the Kalshi market YES, '
                            'or give null if its title cannot be written as a set')
        elif empty(u - a):
            problems.append('kalshi: the YES set is the whole universe; add to the universe the outcomes that '
                            'resolve the Kalshi market NO')
    except Bad as exc:
        problems.append(f'kalshi: {exc}')

    questions = {c['id']: c['question'] for c in item['candidates']}
    for c in listed:
        cid = c.get('id')
        if isinstance(cid, float) and cid.is_integer() or isinstance(cid, str) and cid.strip().isdigit():
            cid = int(cid)
        if type(cid) is not int or cid not in questions:
            problems.append(f'{str(c.get("id"))[:40]!r} is not the id of a Polymarket market in the input')
            continue
        if cid in seen:
            problems.append(f'candidate {cid} is listed twice')
            continue
        seen.add(cid)
        if c.get('set') is None:
            continue                           # about something else: not compared
        try:
            b = _set(c['set'], domain, codes)
            if not empty(b - u):
                raise Bad(f'{show(b - u)} is outside the universe')
            if empty(b):
                notes.append(f'{cid} has an empty set and is treated as null')
                continue
            if rel:
                fits[cid] = 'exact' if c.get('fit') is None else c.get('fit')
                if fits[cid] not in relations.FITS:
                    raise Bad('"fit" is "exact", "at_least" or "at_most"')
            sets[cid] = b
            if c.get('doubt') is not None:
                doubts[cid] = _doubt(c['doubt'], item, questions[cid], have.get('kalshi'), have.get(cid))
            elif cid in standing:
                doubts[cid] = standing[cid]
                kept.append(cid)
                notes.append(f'The doubt on {cid} from your earlier call still stands')
        except Bad as exc:
            problems.append(f'candidate {cid}: {exc}')
    missing = sorted(set(questions) - seen)
    if missing:
        problems.append(f'no entry for {_listing(missing)}: give every Polymarket market a set or null')
    if problems:
        return _invalid(problems, doubts)

    rest = u - a
    pool = {i: b for i, b in sets.items() if fits[i] == 'exact'} if rel else sets   # only an exact set can equal a side
    full = _decide(a, rest, pool)
    clean = _decide(a, rest, {i: b for i, b in pool.items() if i not in doubts}) if doubts else full
    on_grid = ''
    if step is not None and clean['verdict'] not in MATCH:
        # the same question on the multiples of the step: a rate that moves in quarter points is
        # "above 3.50" exactly when it is 3.75 or more
        none = lambda x: relations.no_point(x, step)   # noqa: E731
        if not none(a) and not none(rest):
            gpool = {i: b for i, b in pool.items() if not none(b)}
            gfull = _decide(a, rest, gpool, none)
            gclean = _decide(a, rest, {i: b for i, b in gpool.items() if i not in doubts}, none) if doubts else gfull
            if gclean['verdict'] in MATCH or (full['verdict'] not in MATCH and gfull['verdict'] in MATCH):
                full, clean, on_grid = gfull, gclean, f' on the multiples of {_num(step)}'
    group = lambda ids: ('Candidate ' if len(ids) == 1 else 'Candidates ') + _listing(ids) + (' has' if len(ids) == 1 else ' together have')  # noqa: E731
    side = {'same': f'the Kalshi YES set ({show(a)}){on_grid}',
            'complement': f'the Kalshi NO set ({show(rest)}){on_grid}, the opposite side of the same question'}
    chosen, held, used = [], [], []
    if clean['verdict'] in MATCH:
        verdict, chosen = clean['verdict'], clean['ids']
        used = chosen
        detail = f'{group(chosen)} exactly {side[verdict]}.'
    elif full['verdict'] in MATCH:
        verdict, used = 'needs_rules', full['ids']
        held = [i for i in used if i in doubts]
        why = _listing(f'{i} means the same as the Kalshi market ({doubts[i]["kind"]}: "{doubts[i]["kalshi_words"]}" '
                       f'against "{doubts[i]["polymarket_words"]}")' for i in held)
        detail = (f'{group(used)} exactly {side[full["verdict"]]}, but only if {why}. '
                  'The titles do not settle that, so the match is held back.')
        if held and all(both(i) for i in held):   # the model had both rules for every doubted market the match needs
            verdict = 'needs_review'
            detail = (f'{group(used)} exactly {side[full["verdict"]]}, but only if {why}. '
                      'The rules do not settle that, so the match is held back for a person to review.')
    elif not sets:
        verdict, detail = 'no_match', 'Every Polymarket market is null, so no group can equal the Kalshi market.'
    elif not pool:
        verdict, detail = 'no_match', 'No Polymarket market has an exact set, so no group can equal the Kalshi market.'
    else:
        verdict = 'no_match'
        across = [f'{i} ({show(b)})' for i, b in sorted(pool.items())
                  if not empty(b.intersect(a)) and not empty(b.intersect(rest))]
        detail = (f'No group of candidates equals the Kalshi YES set ({show(a)}) or its complement ({show(rest)}). '
                  + _side('YES', a, full['yes'], show) + ' ' + _side('NO', rest, full['no'], show)
                  + (f' Partly in both: {_listing(across, 5)}.' if across else ''))
    # A union can equal the target without being a partition. Equal sets are two markets asking the
    # same thing; a partial overlap usually is a misread bucket edge, so the model is told.
    shared = [(i, j) for n, i in enumerate(used) for j in used[n + 1:] if not empty(sets[i].intersect(sets[j]))]
    twins = [p for p in shared if empty(sets[p[0]] - sets[p[1]])]
    for i, j in shared:
        if (i, j) not in twins:
            notes.append(f'Note that {i} and {j} both contain {show(sets[i].intersect(sets[j]))}')
    listed_rel = None
    if rel:
        # every relation a hedge can be built on (relations.py): first without the doubted candidates,
        # which is what is returned, then with them, which is what a doubt holds back
        events = {c['id']: c.get('event') for c in item['candidates']}
        cset = {i: (b, fits[i]) for i, b in sets.items()}
        every = relations.find(a, u, cset, events, step)
        free = relations.find(a, u, {i: v for i, v in cset.items() if i not in doubts}, events, step) if doubts else list(every)
        if verdict in MATCH and len(chosen) > 1:           # a group that equals a side, also where its members overlap
            name = 'cover_yes' if verdict == 'same' else 'cover_no'
            if not any(r['relation'] == name and r['ids'] == chosen for r in free):
                free.append({'relation': name, 'ids': chosen, 'exactly': True, 'basis': 'grid' if on_grid else 'exact'})
        got = {(r['relation'], tuple(r['ids'])) for r in free}
        waiting = [r for r in every if (r['relation'], tuple(r['ids'])) not in got and any(i in doubts for i in r['ids'])]
        told = lambda rs: '; '.join(relations.say(r['relation'], r['ids'])   # noqa: E731
                                    + (f', on the multiples of {_num(step)} only' if r['basis'] == 'grid' else '')
                                    for r in rs[:8]) + (f'; and {len(rs) - 8} more' if len(rs) > 8 else '')
        if verdict not in MATCH and free:
            verdict, held = 'related', []
            detail = (f'No group of candidates equals the Kalshi YES set ({show(a)}) or its complement ({show(rest)}), '
                      f'but: {told(free)}.')
        elif verdict == 'no_match' and waiting:
            held = sorted({i for r in waiting for i in r['ids'] if i in doubts})
            verdict = 'needs_review' if all(both(i) for i in held) else 'needs_rules'
            detail = (f'Only with a doubted market: {told(waiting)}. '
                      + ('The rules do not settle the doubt, so this is held back for a person to review.'
                         if verdict == 'needs_review' else 'The titles do not settle the doubt, so this is held back.'))
        elif free:
            detail += f' Also: {told(free)}.'
        listed_rel = ([{'relation': r['relation'], 'polymarket_ids': r['ids'], 'basis': r['basis'], 'status': 'returned'} for r in free]
                      + [{'relation': r['relation'], 'polymarket_ids': r['ids'], 'basis': r['basis'], 'status': 'held'} for r in waiting])
    if notes:
        detail += ' ' + '. '.join(notes) + '.'
    out = {'verdict': verdict, 'polymarket_ids': chosen, 'detail': detail,
           '_log': {'kalshi': show(a), 'doubts': {str(i): d for i, d in doubts.items()}, 'held_back_by': held,
                    'doubts_kept_by_code': kept,
                    'if_doubts_ignored': {'verdict': full['verdict'], 'polymarket_ids': full['ids']},
                    'overlaps': [list(p) for p in shared if p not in twins], 'same_set': [list(p) for p in twins]}}
    if rel:
        out['relations'] = listed_rel
        out['_log'].update({'step': None if step is None else _num(step), 'fits': {str(i): f for i, f in fits.items()},
                            'match_basis': ('grid' if on_grid else 'exact') if verdict in MATCH else None})
    if texts is not None and chosen:           # what a returned match rests on: did the model have both rules for it?
        read = [i for i in chosen if both(i)]
        out['_log']['basis'] = 'rules' if len(read) == len(chosen) else 'mixed' if read else 'titles'
    return out
