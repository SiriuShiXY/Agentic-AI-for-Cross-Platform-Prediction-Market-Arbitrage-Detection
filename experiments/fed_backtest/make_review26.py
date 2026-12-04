"""R26 step 4: builds review/pairs26_read.md and review/pairs26_review.csv from review/review26.json
(gap-900 numbering and counts, no dollar sums). Refuses to overwrite a csv whose answer columns hold anything."""
import os as _os, sys as _sys; _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # noqa: E401
from paths import FED, REPO_ROOT, WORK  # noqa: E402,F401
import csv, json, os
R = json.load(open('review/review26.json', encoding='utf-8'))
MK, TX = R['markets'], R['texts']
ANS = ['你的结论(对/不对/不确定)', '备注']
csv_out, md_out = 'review/pairs26_review.csv', 'review/pairs26_read.md'
if os.path.exists(csv_out):
    old = list(csv.DictReader(open(csv_out, encoding='utf-8-sig')))
    if any((r.get(c) or '').strip() for r in old for c in ANS):
        csv_out, md_out = 'review/pairs26_review_v2.csv', 'review/pairs26_read_v2.md'
        print('answers found in the old csv: writing _v2 files')

def legs_of(p):
    return list(dict.fromkeys(l['market'] for h in p['hedges'] for l in h['legs']))
def side(p, venue):
    ks = [k for k in legs_of(p) if MK[k]['venue'] == venue]
    if len(ks) > 2:
        urls = sorted({MK[k]['url'] for k in ks})
        return f"{len(ks)} buckets of '{MK[ks[0]].get('event_title', '')}' " + ' '.join(urls)
    return ' ; '.join(f"{MK[k]['title']} {MK[k]['url']}" for k in ks)
def settled(p):
    s = p['settlement']
    if not s: return 'not settled yet'
    res = ', '.join(f"{k.split(':')[0]} {v}" for k, v in s['results'].items())
    return f"settled ({res}); every hedge paid {'exactly' if s['exactly_promised'] else 'at least'} the promised $1"

rows = []
md = ['# The 26 pairs behind the headline (900 s gap run: 976 episodes)', '',
      'Numbered by gap-900 episodes. Each section: hedges, legs with links, our reading (rules_differences), the settlement record, and the full rules texts.',
      'Answers go in pairs26_review.csv. A pair with no answer counts as not yet checked.', '']
for p in R['pairs']:
    e = p['entry']
    rows.append({'n': p['n'], 'pair_id': p['pair_id'], 'relation': e['relation'], 'our_rules_match': e['rules_match'],
                 'episodes_gap900': p['episodes'], 'settlement': settled(p),
                 'kalshi': side(p, 'KALSHI'), 'polymarket': side(p, 'POLYMARKET'), ANS[0]: '', ANS[1]: ''})
    md += [f"## {p['n']}. {p['pair_id']}", '',
           f"relation {e['relation']} · our rules_match {e['rules_match']} · {p['episodes']} episodes (gap 900)", '', '**Hedges**', '']
    for h in p['hedges']:
        md.append(f"- {' + '.join(l['outcome'] + ' ' + l['venue'] + ' ' + (MK[l['market']]['title']) for l in h['legs'])} — {h['episodes']} episodes")
    md += ['', '**Legs**', '']
    for k in legs_of(p):
        m = MK[k]
        extra = ' · '.join(x for x in (m.get('event_title'), f"closes {m.get('closes')}", f"result {m['result']}" if 'result' in m else 'no result yet') if x)
        md.append(f"- {m['venue']} `{k}`: {m['title']} — {extra} — {m['url']}" + (f" — terms {m['terms_url']}" if m.get('terms_url') else ''))
    md += ['', '**Our reading (rules_differences)**', ''] + [f'- {r}' for r in e['rules_differences']]
    if e.get('note'): md += ['', f"Note: {e['note']}"]
    md += ['', f"**Settlement:** {settled(p)}", '', '**Rules texts (verbatim)**', '']
    for k in legs_of(p):
        m = MK[k]
        for t in m['rules']:
            md += [f"> {m['venue']} {k} [{t}]", '>'] + ['> ' + line if line else '>' for line in TX[t].split('\n')] + ['']
with open(csv_out, 'w', newline='', encoding='utf-8-sig') as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
open(md_out, 'w', encoding='utf-8').write('\n'.join(md) + '\n')
print(csv_out, md_out)
