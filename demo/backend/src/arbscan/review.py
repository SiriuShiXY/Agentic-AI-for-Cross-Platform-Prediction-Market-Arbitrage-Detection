"""Manual review of candidate pairs - the watchlist.

A person approves a pair, rejects it, or takes an earlier decision back. Each decision is stored
as a MANUAL match verdict for the two rule versions in force at that moment:

    APPROVE -> EQUIVALENT       the pair is tracked and its evaluations can pass
    REJECT  -> NON_EQUIVALENT   the pair is no longer scanned
    RESET   -> NEEDS_REVIEW     the pair waits for review again

Verdicts are never edited: a new decision is a new row, and the newest manual verdict for the
current rule versions is the one in force. When a venue changes its rule text, no verdict exists
for the new version, so the pair drops back to PENDING until someone looks at it again.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from arbscan.contracts import ReviewDecision, ReviewStatus, Verdict, VerdictSource
from arbscan.db.models import CandidatePairRow, MatchVerdictRow
from arbscan.db.queries import rule_version_as_of, verdict_for_rule_versions

REVIEW_POLICY = "manual-review-v1"

_VERDICT = {
    ReviewDecision.APPROVE: Verdict.EQUIVALENT,
    ReviewDecision.REJECT: Verdict.NON_EQUIVALENT,
    ReviewDecision.RESET: Verdict.NEEDS_REVIEW,
}
_STATUS = {
    Verdict.EQUIVALENT.value: ReviewStatus.APPROVED,
    Verdict.NON_EQUIVALENT.value: ReviewStatus.REJECTED,
    Verdict.NEEDS_REVIEW.value: ReviewStatus.PENDING,
}


class ReviewError(ValueError):
    pass


def review_status(verdict: MatchVerdictRow | None) -> ReviewStatus:
    """Where a pair stands, given the verdict in force for its current rule versions."""
    return _STATUS[verdict.verdict] if verdict is not None else ReviewStatus.PENDING


def current_status(session: Session, pair: CandidatePairRow, as_of: datetime | None = None) -> ReviewStatus:
    return review_status(verdict_for_rule_versions(session, pair, as_of or datetime.now(timezone.utc)))


def review_pair(
    session: Session,
    pair_id: UUID,
    decision: ReviewDecision,
    *,
    reviewer: str,
    note: str | None = None,
    now: datetime | None = None,
) -> MatchVerdictRow:
    """Record a person's decision on a pair and return the verdict it created."""
    reviewer = reviewer.strip()
    if not reviewer:
        raise ReviewError("a review needs the reviewer's name")
    pair = session.get(CandidatePairRow, pair_id)
    if pair is None:
        raise ReviewError(f"no pair {pair_id}")
    now = now or datetime.now(timezone.utc)
    kalshi_rules = rule_version_as_of(session, pair.kalshi_market_id, now)
    polymarket_rules = rule_version_as_of(session, pair.polymarket_market_id, now)
    if kalshi_rules is None or polymarket_rules is None:
        raise ReviewError("the pair has no rule text on one side yet, so there is nothing to review")

    verdict = MatchVerdictRow(
        id=uuid4(),
        pair_id=pair.id,
        kalshi_rule_version_id=kalshi_rules.id,
        polymarket_rule_version_id=polymarket_rules.id,
        verdict=_VERDICT[decision].value,
        reasons=[f"MANUAL_{decision.value}"],
        evidence=[],
        counterexample=None,
        unresolved_fields=[],
        source=VerdictSource.MANUAL.value,
        decided_by=reviewer,
        model=None,
        policy_version=REVIEW_POLICY,
        decided_at=now,
        notes=(note or "").strip() or None,
    )
    session.add(verdict)
    session.flush()
    return verdict
