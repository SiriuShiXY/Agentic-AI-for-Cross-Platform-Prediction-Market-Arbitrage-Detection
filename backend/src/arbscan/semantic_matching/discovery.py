"""Lightweight candidate retrieval baseline; not a proof of equivalence."""
import re
from collections import defaultdict, Counter
from math import sqrt, log


def tokens(m):
    text = ' '.join(str(m.get(k) or '') for k in ('title','event_title','outcome_label','rules'))
    return Counter(re.findall(r'[a-z0-9]+', text.lower()))


def candidates(left, right, top_k=5):
    if type(top_k) is not int or not 1 <= top_k <= 100: raise ValueError("top_k must be 1..100")
    right = list(right)
    docs = [tokens(m) for m in right]
    index = defaultdict(list)
    for i,d in enumerate(docs):
        for t in d: index[t].append(i)
    weights = {t:log((len(docs)+1)/(len(ids)+1))+1 for t,ids in index.items()}
    norms = [sqrt(sum((n*weights[t])**2 for t,n in d.items())) for d in docs]
    for a in left:
        q=tokens(a); scores=defaultdict(float)
        norm=sqrt(sum((n*weights.get(t,1))**2 for t,n in q.items()))
        for t,n in q.items():
            for i in index.get(t,[]): scores[i]+=n*docs[i][t]*weights[t]**2
        ranked=sorted(((v/(norm*norms[i]),i) for i,v in scores.items() if norm and norms[i]),reverse=True)
        for score,i in ranked[:top_k]:
            yield a,right[i],score
