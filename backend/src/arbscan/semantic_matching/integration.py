"""Team interface: NormalizedMarket -> MatchVerdict. No Langflow dependency."""
from datetime import datetime, timezone
import json
import hashlib
from .logic import REQUIRED, sets, empty
from .logic import Market, verify_pair, verify_group, PROMPT


def as_market(m):
    return Market(m.venue.value.lower(), m.external_id, m.title, m.rules.raw_rules)


def parse_with(call_text):
    """call_text(prompt) -> JSON text; supplied by the orchestration layer."""
    def parse(m):
        prompt = PROMPT + '\nReturn also evidence_quotes: verbatim excerpts from rules supporting extraction.\n' + json.dumps(vars(m))
        from .logic import sets, REQUIRED, empty
        for attempt in range(2):
            try:
                raw = call_text(prompt)
                if not isinstance(raw,str) or len(raw)>100000: raise ValueError('Invalid response size or type')
                p = json.loads(raw, parse_constant=lambda x: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))
                if not isinstance(p,dict) or not isinstance(p.get('uncertainties'),list): raise ValueError('Expected object with uncertainties list')
                quotes = p.get('evidence_quotes', [])
                if not isinstance(quotes, list) or not quotes or any(not isinstance(q,str) or not q or q not in m.rules for q in quotes):
                    raise ValueError('Missing or invalid verbatim rule evidence')
                if not p.get('uncertainties'):
                    if any(p.get(k) is None for k in REQUIRED):
                        raise ValueError('Missing required fields; report unknowns explicitly')
                    a,u = sets(p)
                    if empty(u) or not empty(a-u):
                        raise ValueError('Invalid outcome universe')
                return p
            except Exception as exc:
                if attempt:
                    raise ValueError('Extraction validation failed after retry: '+type(exc).__name__) from None
                prompt += '\nValidation error: '+type(exc).__name__+'\nCorrect the extraction using the original text; do not invent missing facts.'
    return parse


def semantic_match(kalshi_market, polymarket_market, call_text, model, *, rules_confirmed=False, reviewed=None):
    """Return team MatchVerdict plus full mathematical diagnostics.

    rules_confirmed is an explicit external attestation of both original rules and
    extracted conditions, not an LLM confidence score. Default never auto-approves.
    """
    from ..contracts import MatchVerdict, Citation, Verdict, VerdictSource
    k, p = kalshi_market, polymarket_market
    if k.venue.value != 'KALSHI' or p.venue.value != 'POLYMARKET':
        raise ValueError('Expected Kalshi then Polymarket')
    if not isinstance(model,str) or not model.strip(): raise ValueError('Actual model version required')
    if type(rules_confirmed) is not bool: raise ValueError('rules_confirmed must be Boolean')
    if rules_confirmed and reviewed is None: raise ValueError('Use persisted reviewed extractions; do not re-extract during approval')
    if reviewed is not None:
        if not rules_confirmed: raise ValueError('Explicit confirmation required for reviewed inputs')
        expected = [(k.external_id,k.rules.rule_hash),(p.external_id,p.rules.rule_hash)]
        if [(x['external_id'],x['rule_hash']) for x in reviewed] != expected: raise ValueError('Review targets different market or rule version')
        extractions = {('kalshi', k.external_id): reviewed[0]['extraction'], ('polymarket', p.external_id): reviewed[1]['extraction']}
        result = verify_pair(as_market(k),as_market(p),lambda m: parse_with(lambda _:json.dumps(extractions[(m.platform,m.market_id)]))(m),True)
    else:
        result = verify_pair(as_market(k), as_market(p), parse_with(call_text), False)
    parsed = result.get('parsed', [])
    evidence = tuple(Citation(venue=m.venue, rule_hash=m.rules.rule_hash,
                              locator='raw_rules', quote=q)
                     for m, extraction in zip((k,p), parsed)
                     for q in extraction.get('evidence_quotes', []))
    verdict = Verdict.NEEDS_REVIEW
    if rules_confirmed and result['status'] in ('verified','rejected'):
        verdict = Verdict.EQUIVALENT if 'equivalence' in result['relationships'] else Verdict.NON_EQUIVALENT
    if k.payout_per_contract != p.payout_per_contract or k.quote_currency != p.quote_currency or k.rules.rule_hash != hashlib.sha256(k.rules.raw_rules.encode()).hexdigest() or p.rules.rule_hash != hashlib.sha256(p.rules.raw_rules.encode()).hexdigest():
        verdict = Verdict.NEEDS_REVIEW
        result['reason'] = 'Payout, currency or rule hash mismatch'
    v = MatchVerdict(kalshi_external_id=k.external_id, polymarket_external_id=p.external_id,
        kalshi_rule_hash=k.rules.rule_hash, polymarket_rule_hash=p.rules.rule_hash,
        verdict=verdict, reason_codes=('DETERMINISTIC_SET_CHECK',), evidence=evidence,
        counterexample=result['counterexamples'].get('equivalence'),
        unresolved_fields=(result['reason'],) if verdict == Verdict.NEEDS_REVIEW else (),
        source=VerdictSource.AGENT, decided_by='semantic_matching', model=model,
        policy_version='set-verifier-v2', decided_at=datetime.now(timezone.utc),
        notes='Set checks conditional on extracted conditions; external review required for approval.')
    return v, result
