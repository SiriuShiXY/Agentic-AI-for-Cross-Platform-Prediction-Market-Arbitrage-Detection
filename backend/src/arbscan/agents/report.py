"""What the Verifier reports. Stored as JSON with each run, served by the API unchanged.

Everything a reader needs to check a statement is in the report itself: which source it came
from, what the source said, and what the scanner computed beside it.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from arbscan.contracts import FeeSchedule, Venue

REPORT_VERSION = "verifier-1"


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentStatus(StrEnum):
    RUNNING = "RUNNING"
    OK = "OK"  # nothing a person has to look at
    ATTENTION = "ATTENTION"  # at least one finding needs a person
    FAILED = "FAILED"  # the run could not finish


class Severity(StrEnum):
    INFO = "INFO"
    REVIEW = "REVIEW"  # a person should look before trusting the fee figures or the listing


class TaskReason(StrEnum):
    """Why a contract is in the Seeker's queue."""

    BASELINE = "BASELINE"  # listed when the topic was first read, and not in any pair
    NEW_CONTRACT = "NEW_CONTRACT"  # listed since the previous run
    RULES_CHANGED = "RULES_CHANGED"  # its rule text changed


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    DONE = "DONE"  # the Seeker dealt with it
    DISMISSED = "DISMISSED"  # nothing left to do, e.g. the contract closed first


class SourceKind(StrEnum):
    API = "API"  # structured fields read from a venue API
    DOCUMENT = "DOCUMENT"  # a page of text
    FILE = "FILE"  # a file whose text is not read, only its identity


class SourceState(StrEnum):
    FIRST_READ = "FIRST_READ"  # never stored before: nothing to compare with
    UNCHANGED = "UNCHANGED"
    CHANGED = "CHANGED"
    UNREADABLE = "UNREADABLE"


class Finding(Model):
    severity: Severity
    area: Literal["FEES", "CONTRACTS", "RULES", "SOURCES", "AGENT"]
    venue: Venue | None = None
    title: str
    detail: str | None = None
    source_key: str | None = None


class FactChange(Model):
    """One entry of an API source that differs from the stored version."""

    key: str  # e.g. a series ticker or a market id
    change: Literal["ADDED", "REMOVED", "CHANGED"]
    before: Any = None
    after: Any = None


class SourceReport(Model):
    key: str
    venue: Venue
    kind: SourceKind
    title: str
    url: str
    why: str  # what the scanner takes from this source
    state: SourceState
    error: str | None = None  # why it could not be read
    standing: bool = False  # unreadable by design (a site that refuses automated readers), not a new failure
    content_hash: str | None = None
    version_since: datetime | None = None  # when the content now in force was first seen
    previous_hash: str | None = None
    diff: str | None = None  # documents: unified diff against the stored version
    changes: list[FactChange] = Field(default_factory=list)  # API sources
    changes_total: int = 0
    summary: str | None = None  # the facts read from it, in one line


class AnchorCheck(Model):
    """A figure a venue publishes, set beside what the scanner's own fee code gives for the same case."""

    source_key: str
    venue: Venue
    name: str
    what: str  # the case, in words
    state: Literal["PASS", "FAIL", "MISSING"]  # MISSING: the passage is no longer on the page
    published: str | None = None
    scanner: str | None = None
    detail: str | None = None


class FeeModel(Model):
    """The taker schedule the scanner prices one family's contracts with on one venue."""

    venue: Venue
    family: str
    applies_to: str  # e.g. "series KXFEDDECISION, 50 open contracts"
    schedule: FeeSchedule | None  # None: the adapter cannot model what the venue reports
    formula: str
    problem: str | None = None


class ContractBrief(Model):
    venue: Venue
    external_id: str
    title: str
    event_title: str | None = None
    event_ref: str | None = None
    series_ref: str | None = None
    family: str | None = None
    listed_at: datetime | None = None
    close_at: datetime | None = None
    url: str | None = None
    paired: bool = False  # already part of a candidate pair in the scanner
    rules_before: str | None = None  # for a changed rule text: what it said before, and now (capped)
    rules_after: str | None = None


class ListingReport(Model):
    venue: Venue
    ok: bool
    error: str | None = None
    baseline: bool = False  # the venue's first reading: its contracts are recorded, none counts as new
    series: int = 0  # Kalshi series / Polymarket events scanned
    events: int = 0
    open_contracts: int = 0
    by_family: dict[str, int] = Field(default_factory=dict)  # family key, or "other"
    paired: int = 0
    new_total: int = 0
    new: list[ContractBrief] = Field(default_factory=list)  # capped; new_total has the count
    gone_total: int = 0  # listed last time, not open any more
    rules_changed_total: int = 0
    rules_changed: list[ContractBrief] = Field(default_factory=list)


class Handoff(Model):
    """What this run put in the Seeker's queue."""

    queued: int = 0
    queued_by_reason: dict[str, int] = Field(default_factory=dict)
    pending: int = 0  # waiting in the queue after this run, from every run
    note: str | None = None  # the reviewing model's note to the Seeker, if it wrote one


class Quote(Model):
    source_key: str
    text: str
    found: bool = False  # checked by code: the text is in the source as read


class LlmFeeVerdict(Model):
    venue: Venue
    verdict: Literal["CONSISTENT", "CHANGED", "MISMATCH", "CANNOT_TELL"]
    summary: str
    quotes: list[Quote] = Field(default_factory=list)
    needs_person: bool = False
    action: str | None = None


class LlmContractNote(Model):
    venue: Venue
    external_id: str
    note: str


class LlmReview(Model):
    state: Literal["DONE", "SKIPPED", "NOT_CONFIGURED", "FAILED"]
    reason: str | None = None
    model: str | None = None  # the model that answered
    fee_rules: list[LlmFeeVerdict] = Field(default_factory=list)
    contracts: list[LlmContractNote] = Field(default_factory=list)
    attention: list[str] = Field(default_factory=list)
    handoff_note: str | None = None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)  # every fee the model asked the scanner to compute
    usage: dict[str, int] | None = None
    covered: dict[str, str] = Field(default_factory=dict)  # source key -> content hash it read


class RuleChange(Model):
    """A watchlist contract whose rule text is not what it was at the previous Verifier run."""

    pair_id: str
    pair: str  # the pair in words
    venue: Venue
    external_id: str
    title: str
    captured_at: datetime
    before: str | None = None  # None: the first rule text stored for it
    after: str
    review_status: str  # where the pair stands now; a changed text puts an approved pair back to PENDING
    was_approved: bool = False  # approved under the text before


class WatchlistRules(Model):
    """The Verifier's daily reading of every watchlist contract's rules, straight from its venue."""

    since: datetime | None = None  # changes are counted from here: the previous run, or a day back
    pairs: int = 0
    markets: int = 0
    read: int = 0
    errors: list[str] = Field(default_factory=list)
    changes: list[RuleChange] = Field(default_factory=list)


class VerifierReport(Model):
    version: str = REPORT_VERSION
    topic: str
    topic_title: str
    started_at: datetime
    finished_at: datetime | None = None
    baseline: bool = False  # the topic's first run: everything listed is recorded, nothing counts as new
    status: AgentStatus = AgentStatus.RUNNING
    headline: str = ""
    findings: list[Finding] = Field(default_factory=list)
    sources: list[SourceReport] = Field(default_factory=list)
    anchors: list[AnchorCheck] = Field(default_factory=list)
    fee_models: list[FeeModel] = Field(default_factory=list)
    listings: list[ListingReport] = Field(default_factory=list)
    watchlist_rules: WatchlistRules | None = None
    handoff: Handoff = Field(default_factory=Handoff)
    llm: LlmReview = Field(default_factory=lambda: LlmReview(state="NOT_CONFIGURED"))
    errors: list[str] = Field(default_factory=list)
