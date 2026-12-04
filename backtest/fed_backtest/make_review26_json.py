"""R26 step 1: builds review/review26.json for the 26 pairs behind the gap-900 headline. Read-only on everything else."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import csv, glob, hashlib, json, sys
from collections import Counter
sys.path.insert(0, str(REPO_ROOT / "backtest" / "fed_replay"))
import replay  # noqa: E402

ORDER = """dec-sep-H25-in level-dec26-T3.00-le level-oct-T5.25-in-hit5.25 cut-at-jun-C25-in-cutby dec-sep-H0 cuts2026-0
level-dec26-T3.25-le ratecut2026-vs-zero-cuts dec-jul-C25-in dec-jun-H25-in hike2026-in-fedhike-dec31 dec-jul-H0 dec-jul-H25-in
dec-jul-C26 dec-sep-C25-in level-dec26-T5.00 dec-jun-C25-in dec-jun-H0 level-dec26-T2.75-le level-dec26-T3.50-le level-dec26-T4.50
hike-at-jul-H25-in-hikeby level-dec26-T4.75 dec-jun-C26 cut-at-sep-C25-in-cutby dec-sep-H26""".split()
EXPECT = [451, 156, 128, 46, 40, 25, 20, 20, 18, 8, 7, 6, 6, 5, 5, 5, 4, 4, 4, 4, 4, 3, 3, 2, 1, 1]

raw = json.load(open('out_b/pairs.json')); PL = raw['pairs'] if isinstance(raw, dict) else raw
P = {p['pair_id']: p for p in PL}
eps = [e for e in csv.DictReader(open('out_b/main_gap900/episodes_executable.csv')) if float(e['duration_s']) >= 1.0]
by_pair = Counter(e['pair_id'] for e in eps); by_hedge = Counter((e['pair_id'], e['hedge']) for e in eps)
assert [by_pair[p] for p in ORDER] == EXPECT and sum(by_pair.values()) == 976 and len(by_pair) == 26, 'counts differ'
H = {}
for h in replay.hedges_from_pairs(PL):
    H.setdefault(h.pair_id, []).append(h)
SC = {s['pair_id']: s for s in json.load(open('out_b/settlement_check.json'))['pairs']}
Mraw = json.load(open('out_b/markets.json')); M = Mraw['markets'] if isinstance(Mraw, dict) else Mraw
MK = {(m['venue'], m['market_id']): m for m in M}

def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values(): yield from walk(v)
    elif isinstance(o, list):
        for v in o: yield from walk(v)
KR, PR, KE, PE = {}, {}, {}, {}
for f in sorted(glob.glob('out_b/api/kalshi/*.json')):
    for o in walk(json.load(open(f, encoding='utf-8'))):
        if 'ticker' in o and 'rules_primary' in o: KR.setdefault(o['ticker'], []).append((f, o))
        if 'event_ticker' in o and 'title' in o and 'ticker' not in o: KE.setdefault(o['event_ticker'], o)
for f in sorted(glob.glob('out_b/api/polymarket/*.json')):
    for o in walk(json.load(open(f, encoding='utf-8'))):
        if 'conditionId' in o and 'question' in o: PR.setdefault(o['conditionId'], []).append((f, o))
        if 'markets' in o and 'title' in o and isinstance(o['markets'], list):
            for mm in o['markets']:
                if isinstance(mm, dict) and mm.get('conditionId'): PE.setdefault(mm['conditionId'], o['title'])

texts, tid, variants = {}, {}, []
def text_id(t):
    if t not in tid:
        tid[t] = f'T{len(tid) + 1:02d}'; texts[tid[t]] = t
    return tid[t]
def pick(copies, fields, prefix):
    """the per-market file (hm_/mc_) if there is one, else the first file; record disagreements between copies."""
    best = next((c for c in copies if c[0].split('/')[-1].startswith(prefix)), copies[0])
    for f, o in copies:
        for k in fields:
            if o.get(k) != best[1].get(k): variants.append({'file': f, 'field': k, 'chosen_file': best[0]})
    return best

pairs, markets, used = [], {}, []
for n, pid in enumerate(ORDER, 1):
    hs = []
    for h in H[pid]:
        hs.append({'name': h.name, 'legs': [{'venue': v, 'market': m, 'outcome': o} for v, m, o in h.legs], 'episodes': by_hedge[(pid, h.name)]})
        used += [(v, m) for v, m, _ in h.legs]
    assert sum(x['episodes'] for x in hs) == by_pair[pid]
    pairs.append({'n': n, 'pair_id': pid, 'episodes': by_pair[pid], 'entry': P[pid], 'hedges': hs, 'settlement': SC.get(pid)})
for v, m in dict.fromkeys(used):
    st = MK[(v, m)]
    if v == 'KALSHI':
        f, o = pick(KR[m], ('title', 'subtitle', 'yes_sub_title', 'no_sub_title', 'rules_primary', 'rules_secondary'), 'hm_')
        rec = {'venue': v, 'title': o['title'], 'source_file': f,
               'rules': [text_id(o[k]) for k in ('rules_primary', 'rules_secondary') if o.get(k)],
               'url': f"https://kalshi.com/markets/{st['series'].lower()}", 'url_from': {'series': st['series']},
               'closes': st.get('close_time'), 'expected_expiration': st.get('expected_expiration')}
        for k in ('subtitle', 'yes_sub_title', 'no_sub_title'):
            if o.get(k): rec[k] = o[k]
        ev = KE.get(o.get('event_ticker'))
        if ev: rec['event_title'] = ev['title']
        if st.get('contract_terms'): rec['terms_url'] = st['contract_terms']
    else:
        f, o = pick(PR[m], ('question', 'description'), 'mc_')
        rec = {'venue': v, 'title': o['question'], 'source_file': f, 'rules': [text_id(o['description'])] if o.get('description') else [],
               'url': f"https://polymarket.com/event/{st['event']}", 'url_from': {'event': st['event']},
               'closes': st.get('close_time'), 'end_date': st.get('end_date')}
        evs = o.get('events') or []
        if evs and evs[0].get('title'): rec['event_title'] = evs[0]['title']
        elif m in PE: rec['event_title'] = PE[m]
    if st.get('result') is not None: rec['result'] = st['result']
    markets[m] = rec
obj = {'pairs': pairs, 'markets': markets, 'texts': texts,
       'about': 'pairs: entry from out_b/pairs.json, hedges from replay.hedges_from_pairs, episodes = rows with duration_s >= 1 in out_b/main_gap900/episodes_executable.csv, settlement = the pair\'s record in out_b/settlement_check.json (null if absent). '
                'markets: title, subtitles, rules texts and event_title (where stored) from the raw API copies in out_b/api (per-market hm_/mc_ file, source_file names it); url, closes, end_date, expected_expiration, terms_url and result from out_b/markets.json.'}
s = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
open('review/review26.json', 'w', encoding='utf-8', newline='').write(s)
b = s.encode('utf-8')
print('markets', len(markets), 'texts', len(texts), 'settled pairs', sum(p['settlement'] is not None for p in pairs))
print('copy disagreements', len(variants), variants[:5])
print('sha256', hashlib.sha256(b).hexdigest(), 'bytes', len(b), 'chars', len(s))
