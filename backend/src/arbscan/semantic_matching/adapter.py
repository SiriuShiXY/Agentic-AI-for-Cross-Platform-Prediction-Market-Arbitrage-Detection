"""Read the two team market schemas without depending on their API implementation."""
import json
from pathlib import Path
from .logic import Market

def normalize(row):
    if not isinstance(row, dict): raise ValueError('Market must be an object')
    platform = str(row.get('platform') or row.get('venue') or '').lower()
    if platform not in ('kalshi', 'polymarket'):
        raise ValueError('Unknown platform')
    rules = row.get('resolution_rules') or row.get('rules_text') or '\n\n'.join(filter(None, [row.get('rules_primary'), row.get('rules_secondary')]))
    title = row.get('market_title') or row.get('title') or row.get('question')
    if not row.get('market_id') or not isinstance(title,str) or not title.strip() or not isinstance(rules,str) or not rules.strip():
        raise ValueError('Missing market ID, title or rules')
    raw = row.get('raw_json') or {}
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw,dict): raise ValueError('raw_json must be an object')
    canonical = raw.get('conditionId') or row.get('condition_id') if platform == 'polymarket' else row['market_id']
    return dict(platform=platform, market_id=str(row['market_id']), external_id=str(canonical) if canonical else None, event_id=row.get('event_id'), title=title,
                event_title=row.get('event_title'), outcome_label=row.get('outcome_label') or row.get('subtitle'),
                rules=rules, category=row.get('category'), tags=row.get('tags') or [],
                source=row.get('resolution_source') or raw.get('resolutionSource'),
                scheduled_close=row.get('scheduled_close_at') or row.get('close_time_utc'),
                expected_expiration=row.get('expected_expiration_at') or row.get('expected_expiration_utc'),
                market_start=row.get('market_start_at'), market_end=row.get('market_end_at'),
                early_close_condition=raw.get('early_close_condition'), can_close_early=row.get('can_close_early',raw.get('can_close_early')),
                status=row.get('status'), yes_token_id=row.get('yes_token_id'), no_token_id=row.get('no_token_id'))

def load_markets(path):
    data=json.loads(Path(path).read_text())
    rows=data if isinstance(data,list) else data.get('markets', data.get('records'))
    if not isinstance(rows,list): raise ValueError('Expected a list of markets or records')
    return [normalize(row) for row in rows]

def to_market(row):
    # Metadata is context only; close time is not an observation deadline.
    context={k:v for k,v in row.items() if k not in ('rules','title','platform','market_id')}
    return Market(row['platform'],row['market_id'],row['title'],row['rules'])
