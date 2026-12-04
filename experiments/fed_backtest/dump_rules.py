"""Print each distinct rules text per series/event (one example id each). Usage: dump_rules.py CONTRACTS_JSONL [group ...]"""
import sys, json, re, collections
rows = [json.loads(l) for l in open(sys.argv[1])]
want = set(sys.argv[2:])
by = collections.defaultdict(list)
for r in rows:
    g = r.get('series_ref') if r['venue'] == 'KALSHI' else r['event_ref']
    if want and g not in want: continue
    by[g].append(r)
for g, rs in by.items():
    print('#' * 100); print(g, rs[0].get('event_title'), '| contracts:', len(rs))
    seen = {}
    for r in rs:
        key = re.sub(r'\d+(\.\d+)?', '#', r['rules'] or '')
        seen.setdefault(key, []).append(r)
    for key, ex in seen.items():
        r = ex[0]
        print('--- template used by', len(ex), 'e.g.', r['id'], '|', r['title'], '| close', r['close_at'], '| settled', r.get('settled_at'), '| sources', r.get('settlement_sources'), '| strike', r.get('strike'), '| neg_risk', r.get('neg_risk'), '| end_date', r.get('end_date'))
        print(r['rules'])
