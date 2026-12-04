import argparse
from collections import Counter
from arbscan.semantic_matching import load_markets, candidates
p=argparse.ArgumentParser()
p.add_argument('files', nargs='+')
a=p.parse_args()
rows=[]
for path in a.files:
    batch=load_markets(path)
    print(path, len(batch))
    rows.extend(batch)
rows=list({(m['platform'],m['market_id']):m for m in rows}.values())
print('Unique records:',dict(Counter(m['platform'] for m in rows)))
left=[m for m in rows if m['platform']=='kalshi']; right=[m for m in rows if m['platform']=='polymarket']
ranked=sorted(candidates(left,right),key=lambda r:r[2],reverse=True)
print('Retrieved candidates:',len(ranked),'(not verified matches)')
for a,b,s in ranked[:5]: print(a['market_id'],b['market_id'],round(s,4))
