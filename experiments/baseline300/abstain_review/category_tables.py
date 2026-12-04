"""C1 step 5 tables (i)-(v) from abstain_categories_run1.json (my reading) and abstain_doubts_run1.json."""
import json
from collections import Counter
O = 'out_a/gpt-4.1/'
cat = json.load(open(O + 'abstain_categories_run1.json', encoding='utf-8'))
doc = json.load(open(O + 'abstain_doubts_run1.json', encoding='utf-8'))
K = 'ABCDEFG'
main = Counter(cat[c['ticker']]['main'] for c in doc)
anyc = Counter(x for c in doc for x in {cat[c['ticker']]['main'], *cat[c['ticker']]['also']})
res = {'n': len(doc),
       'i_main': {k: main[k] for k in K},
       'ii_any': {k: anyc[k] for k in K}}
outs = sorted({c['if_ignored'] for c in doc})
res['iii_main_x_if_ignored'] = {k: {o: sum(1 for c in doc if cat[c['ticker']]['main'] == k and c['if_ignored'] == o) for o in outs} for k in K}
res['iv_main_x_group'] = {k: {g: sum(1 for c in doc if cat[c['ticker']]['main'] == k and c['numeric'] == (g == 'numeric')) for g in ('numeric', 'ordinary')} for k in K}
v = {}
for k in K:
    ms = [c for c in doc if cat[c['ticker']]['main'] == k]
    pick = sorted({0, len(ms) // 2, len(ms) - 1}) if ms else []
    v[k] = [{'ticker': ms[j]['ticker'], 'kalshi': ms[j]['kalshi'], 'first_doubt': ms[j]['doubts'][0]} for j in pick]
res['v_examples_rule'] = 'first, middle and last market (file order) with that main category; its first-listed doubt verbatim'
res['v_examples'] = v
# material for (vi)
res['vi'] = {
  'label_with_match_by_main': {k: sum(1 for c in doc if cat[c['ticker']]['main'] == k and c['label_has_match']) for k in K},
  'markets_with_F_anywhere_if_ignored': dict(Counter(c['if_ignored'] for c in doc if 'F' in {cat[c['ticker']]['main'], *cat[c['ticker']]['also']})),
  'markets_with_only_E_or_B_categories': sum(1 for c in doc if {cat[c['ticker']]['main'], *cat[c['ticker']]['also']} <= {'E', 'B'}),
  'numeric_main_B': sum(1 for c in doc if c['numeric'] and cat[c['ticker']]['main'] == 'B'),
  'n_numeric': sum(1 for c in doc if c['numeric']),
}
json.dump(res, open(O + 'abstain_category_tables_run1.json', 'w', encoding='utf-8'), indent=1, ensure_ascii=False)
print(json.dumps(res, indent=1, ensure_ascii=False))
