"""Evaluate independently labeled pair verdicts. Abstentions count as missed positives."""
def metrics(rows):
    rows=list(rows)
    allowed={'EQUIVALENT','NON_EQUIVALENT','NEEDS_REVIEW'}
    if any(r['expected'] not in allowed-{'NEEDS_REVIEW'} or r['predicted'] not in allowed for r in rows): raise ValueError('Invalid or unreviewed labels')
    tp=sum(r['expected']=='EQUIVALENT' and r['predicted']=='EQUIVALENT' for r in rows)
    fp=sum(r['expected']!='EQUIVALENT' and r['predicted']=='EQUIVALENT' for r in rows)
    fn=sum(r['expected']=='EQUIVALENT' and r['predicted']!='EQUIVALENT' for r in rows)
    return dict(n=len(rows),tp=tp,fp=fp,fn=fn,precision=tp/(tp+fp) if tp+fp else None,
                recall=tp/(tp+fn) if tp+fn else None,
                accuracy=sum(r['expected']==r['predicted'] for r in rows)/len(rows) if rows else None,
                abstentions=sum(r['predicted']=='NEEDS_REVIEW' for r in rows),
                abstention_rate=sum(r['predicted']=='NEEDS_REVIEW' for r in rows)/len(rows) if rows else None)
