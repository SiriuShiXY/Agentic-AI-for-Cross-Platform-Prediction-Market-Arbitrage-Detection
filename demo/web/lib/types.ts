// Shapes returned by the read API (demo/backend/src/arbscan/api/schemas.py and contracts.py).
// Prices, sizes and money are decimal strings and stay strings: the web app never does
// arithmetic on them, it only displays what was stored.

export type Decimal = string;
export type Venue = "KALSHI" | "POLYMARKET";
export type Outcome = "YES" | "NO";
export type DataOrigin = "SYNTHETIC" | "LIVE";
export type RunMode = "LIVE" | "REPLAY";
export type RunStatus = "PENDING" | "RUNNING" | "COMPLETED" | "FAILED";
export type Direction = "KALSHI_YES_POLYMARKET_NO" | "KALSHI_NO_POLYMARKET_YES";
export type Verdict = "EQUIVALENT" | "NON_EQUIVALENT" | "NEEDS_REVIEW";
export type VerdictSource = "MANUAL" | "AGENT";
export type EvaluationStatus =
  | "INSUFFICIENT_DATA"
  | "NO_POSITIVE_GROSS_SPREAD"
  | "NOT_EQUIVALENT"
  | "NEEDS_REVIEW"
  | "INSUFFICIENT_DEPTH"
  | "NO_NET_PROFIT_AFTER_FEES"
  | "PASS";
export type Stage = "BOOKS" | "GROSS_SPREAD" | "MATCH_VERDICT" | "DEPTH_AND_FEES";
export type StageOutcome = "PASSED" | "FAILED" | "NOT_REACHED";

export interface FeeSchedule {
  model: string;
  rate: Decimal;
  fill_fee_places: number | null;
  fill_fee_rounding: string;
  order_charge_step: Decimal | null;
  version: string;
  source: string | null;
  note: string | null;
}

export interface EvaluationConfig {
  method: string;
  sizing: "TARGET" | "PROFIT_MAX";
  target_qty: Decimal;
  payout_per_pair: Decimal;
  fee_schedules: Partial<Record<Venue, FeeSchedule>>;
  assumptions: string[];
}

export interface Run {
  id: string;
  mode: RunMode;
  status: RunStatus;
  as_of: string;
  data_origin: DataOrigin;
  input_revision: string;
  config: {
    evaluation?: EvaluationConfig;
    fixture?: { fixture_id: string; sha256: string; description: string };
    pricing_version?: string;
    input_snapshot_ids?: string[];
    theme?: string;
    scan_interval_seconds?: number;
    book_depth_levels?: number;
  };
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  evaluation_count: number;
}

export interface PriceLevel {
  price: Decimal;
  size: Decimal;
}

export interface OrderBookSnapshot {
  snapshot_id: string;
  venue: Venue;
  market_external_id: string;
  outcome: Outcome;
  source_ts: string | null;
  captured_at: string;
  bids: PriceLevel[];
  asks: PriceLevel[];
  tick_size: Decimal;
  min_size: Decimal;
  quote_currency: string;
  data_origin: DataOrigin;
}

export interface MarketRules {
  rule_hash: string;
  captured_at: string;
  raw_rules: string;
  resolution_source: string | null;
  source_links: string[];
  data_origin: DataOrigin;
}

export interface NormalizedMarket {
  venue: Venue;
  external_id: string;
  title: string;
  status: string;
  close_at: string;
  observation_at: string | null;
  expected_payout_at: string | null;
  outcome_tokens: Record<Outcome, string>;
  event_ref: string | null;
  event_title: string | null;
  outcome_label: string | null;
  quote_currency: string;
  payout_per_contract: Decimal;
  fee_schedule: FeeSchedule | null;
  data_origin: DataOrigin;
  rules: MarketRules;
}

export interface Citation {
  venue: Venue;
  rule_hash: string;
  locator: string;
  quote: string;
}

export interface MatchVerdict {
  kalshi_external_id: string;
  polymarket_external_id: string;
  kalshi_rule_hash: string;
  polymarket_rule_hash: string;
  verdict: Verdict;
  reason_codes: string[];
  evidence: Citation[];
  counterexample: string | null;
  unresolved_fields: string[];
  source: VerdictSource;
  decided_by: string;
  model: string | null;
  policy_version: string;
  decided_at: string;
  notes: string | null;
}

export interface LevelFill {
  level: number;
  price: Decimal;
  available: Decimal;
  qty: Decimal;
  cost: Decimal;
  fee: Decimal;
}

export interface LegDetail {
  venue: Venue;
  outcome: Outcome;
  book_snapshot_id: string | null;
  best_ask: Decimal | null;
  ask_depth: Decimal | null;
  min_size: Decimal | null;
  fee_schedule: FeeSchedule | null;
  fills: LevelFill[];
  qty: Decimal | null;
  cost: Decimal | null;
  fee_rounding: Decimal | null;
  fee: Decimal | null;
}

export interface StageResult {
  stage: Stage;
  outcome: StageOutcome;
  note: string | null;
}

export interface EvaluationResult {
  direction: Direction;
  method: string;
  status: EvaluationStatus;
  reason_codes: string[];
  kalshi_book_snapshot_id: string | null;
  polymarket_book_snapshot_id: string | null;
  gross_spread: Decimal | null;
  target_qty: Decimal;
  position_qty: Decimal | null;
  kalshi_cost: Decimal | null;
  polymarket_cost: Decimal | null;
  kalshi_fee: Decimal | null;
  polymarket_fee: Decimal | null;
  total_fees: Decimal | null;
  net_profit: Decimal | null;
  details: {
    payout_per_pair: Decimal;
    sizing: "TARGET" | "PROFIT_MAX";
    target_qty: Decimal;
    max_feasible_qty: Decimal | null;
    position_qty: Decimal | null;
    kalshi_leg: LegDetail;
    polymarket_leg: LegDetail;
    gross_payout: Decimal | null;
    total_cost: Decimal | null;
    total_fees: Decimal | null;
    net_profit: Decimal | null;
    stages: StageResult[];
    assumptions: string[];
  };
}

export interface MarketDetail {
  id: string;
  rule_version_id: string;
  market: NormalizedMarket;
}

export interface EvaluationDetail {
  run: Run;
  evaluation: {
    id: string;
    run_id: string;
    pair_id: string;
    verdict_id: string | null;
    created_at: string;
    result: EvaluationResult;
  };
  kalshi_market: MarketDetail;
  polymarket_market: MarketDetail;
  kalshi_book: OrderBookSnapshot | null;
  polymarket_book: OrderBookSnapshot | null;
  verdict: { id: string; verdict: MatchVerdict } | null;
}

// ---- live collection: watchlist and review ---------------------------------------------------------

export type ReviewStatus = "PENDING" | "APPROVED" | "REJECTED";
export type ReviewDecision = "APPROVE" | "REJECT" | "RESET";

export interface PairMarket {
  id: string;
  venue: Venue;
  external_id: string;
  title: string;
  event_title: string | null;
  outcome_label: string | null;
  status: string;
  close_at: string;
  data_origin: DataOrigin;
}

export interface DirectionQuote {
  evaluation_id: string;
  run_id: string;
  as_of: string;
  direction: Direction;
  status: EvaluationStatus;
  reason_codes: string[];
  kalshi_best_ask: Decimal | null;
  polymarket_best_ask: Decimal | null;
  gross_spread: Decimal | null;
  position_qty: Decimal | null;
  total_fees: Decimal | null;
  net_profit: Decimal | null;
}

export interface Pair {
  id: string;
  source: string;
  note: string | null;
  suggestion: {
    matcher?: string;
    meeting?: string;
    bucket?: string;
    checks?: string[];
    /** Set for a pair the Seeker found in a recorded data folder: the folder, its window, the day it was read as of. */
    found_in?: { what?: string | null; window?: string | null; as_of?: string | null };
  } | null;
  review_status: ReviewStatus;
  reviewed_by: string | null;
  reviewed_at: string | null;
  review_note: string | null;
  kalshi_market: PairMarket;
  polymarket_market: PairMarket;
  quotes: DirectionQuote[];
  open_episodes: number;
  history_episodes: number;
  history_confirmed: number;
  created_at: string;
}

export interface ReviewRecord {
  id: string;
  status: ReviewStatus;
  verdict: Verdict;
  source: VerdictSource;
  decided_by: string;
  decided_at: string;
  notes: string | null;
  applies_to_current_rules: boolean;
}

export interface PairDetail {
  pair: Pair;
  kalshi_market: MarketDetail;
  polymarket_market: MarketDetail;
  history: ReviewRecord[];
}

// ---- estimates of past arbitrages, from the venues' price history ----------------------------------

export interface HistoryTotals {
  count: number;
  open: number;
  total_duration_seconds: number;
  median_duration_seconds: number | null;
  longest_duration_seconds: number | null;
  profit_at_first: Decimal;
  profit_at_peak: Decimal;
  best_peak: Decimal | null;
}

export interface HistoryEpisode {
  id: string;
  pair_id: string;
  pair_note: string | null;
  kalshi_label: string | null;
  polymarket_label: string | null;
  event_title: string | null;
  review_status: ReviewStatus;
  direction: Direction;
  started_at: string;
  seen_until: string;
  ended_at: string | null;
  end_reason: string | null;
  is_open: boolean;
  duration_seconds: number;
  intervals: number;
  resolution_seconds: number;
  notional_qty: Decimal;
  first_net_profit: Decimal;
  peak_net_profit: Decimal;
  peak_at: string;
  peak_kalshi_ask: Decimal;
  peak_polymarket_ask: Decimal;
  peak_qty: Decimal;
  quotes: HistoryQuotes;
  real_intervals: number;
  confirmed: boolean;
  fill_intervals: number;
  fill_size: Decimal;
}

/** What Polymarket's side of a past arbitrage rests on: real archived quotes throughout, in part, or its midpoint only. */
export type HistoryQuotes = "REAL" | "MIXED" | "ESTIMATED";

export interface HistoryCalibration {
  since: string;
  kalshi_compared: number;
  kalshi_same: number;
  kalshi_estimate_higher: number;
  polymarket_compared: number;
  polymarket_real_compared: number;
  polymarket_real_same: number;
  polymarket_real_higher: number;
  polymarket_real_lower: number;
  polymarket_real_within_half_cent: number;
  polymarket_same: number;
  polymarket_within_half_cent: number;
  polymarket_estimate_higher: number;
  polymarket_estimate_lower: number;
  polymarket_mean_difference: Decimal | null;
  spread_compared: number;
  spread_same_sign: number;
}

export interface HistoryCoverage {
  covered_from: string | null;
  covered_to: string | null;
  fine_from: string | null;
  points: number;
  real_points: number;
  real_from: string | null;
  real_to: string | null;
  fill_intervals: number;
  notional_qty: Decimal;
  spread_fallback: Decimal | null;
  spread_basis: string;
  version: string;
  computed_at: string;
  error: string | null;
}

export interface HistorySeriesPoint {
  at: string;
  seconds: number;
  net_yes_no: Decimal | null;
  net_no_yes: Decimal | null;
}

export interface PairHistory {
  pair_id: string;
  days: number;
  window_start: string;
  window_end: string;
  coverage: HistoryCoverage | null;
  calibration: HistoryCalibration | null;
  half_spread_min: Decimal | null;
  half_spread_max: Decimal | null;
  intervals: number;
  intervals_real: number;
  intervals_with_fills: number;
  archive_credit: string;
  all: HistoryTotals;
  real: HistoryTotals;
  confirmed: HistoryTotals;
  series: HistorySeriesPoint[];
  episodes: HistoryEpisode[];
}

// ---- The Live page (demo/backend/src/arbscan/api/ticker.py) ---------------------------------------

export interface LivePair {
  id: string;
  name: string;
  event_title: string | null;
  kalshi_label: string | null;
  polymarket_label: string | null;
  review_status: ReviewStatus;
  close_at: string;
  kalshi_ticker: string;
  kalshi_fee_model: string | null;
  kalshi_fee_rate: Decimal | null;
  polymarket_condition_id: string;
  polymarket_yes_token: string;
  polymarket_no_token: string;
  polymarket_fee_model: string | null;
  polymarket_fee_rate: Decimal | null;
}

/** Which pairs the Live page shows (GET /api/live/view, set by LIVE_PAIRS). */
export interface LiveView {
  /** all: every open pair nobody rejected. approved: only pairs a person approved on the Watchlist. */
  pairs: "all" | "approved";
  shown: number;
  /** Open pairs awaiting review that the page holds back until a person approves them; 0 while it shows every pair. */
  held_back: number;
  /** Approved pairs the page cannot show: one of their markets has closed or settled, so it has no live book. */
  closed: number;
}

/** One YES book, best price first on each side, as [price, size]. */
export interface LiveBook {
  bids: Array<[Decimal, Decimal]>;
  asks: Array<[Decimal, Decimal]>;
}

export interface KalshiBooks {
  read_at: string;
  took_ms: number;
  source: "websocket" | "rest"; // websocket: the API's own Kalshi stream; rest: a public snapshot read now
  note: string | null; // with rest: why the stream was not used
  books: Record<string, LiveBook>;
}

/** The "Ask the Seeker" box: the fixed sentence, the choices for its blank, and whether the agent can be asked now. */
export interface Desk {
  template: string;
  relations: Array<{ value: string; words: string; meaning: string }>;
  flow: string;
  ready: boolean;
  problem: string | null;
  /** Where the pairs come from: the contracts the Seeker's run worked on. */
  source: string | null;
  /** When that run started (ISO time). */
  run_at: string | null;
}

/** What the Watchlist lists under "Candidates awaiting review", and what feeds that list (GET /api/candidates). */
export interface Candidates {
  /** matcher: every pending pair. seeker: a pair only once the Seeker's live run read it as paying in the same cases, or the box added it. */
  mode: "matcher" | "seeker";
  /** all (matcher mode), or where the Seeker's newest run over the live markets stands. */
  state: "all" | "none" | "cleared" | "running" | "stopped" | "finished";
  /** The pending pairs the list shows. */
  pair_ids: string[];
  /** Pending pairs of two open markets it does not show: stored, and waiting for the Seeker's run or the box. */
  held_back: number;
  cleared_at: string | null;
  run: {
    id: string;
    started_at: string;
    finished_at: string | null;
    model: string | null;
    /** Kalshi contracts the run was given, how many the agent has answered, and how many of those the model did not answer. */
    contracts: number;
    read: number;
    failed: number;
    problem: string | null;
    /** One-to-one pairs read, from both rule texts, as paying in exactly the same cases; `unpaired` of them are not stored pairs. */
    found: number;
    unpaired: number;
  } | null;
}

/** Where a question to the agent stands, and its answer once the run has ended. */
export interface DeskJob {
  status: "queued" | "in_progress" | "completed" | "failed" | "cancelled" | "timed_out" | "suspended";
  text: string | null;
  error: string | null;
  steps: Array<{ tool: string; sent: unknown; seconds: number }>;
  tokens: number | null;
  model: string | null;
}

/** A watchlist contract whose rule text changed since the Verifier's previous run (GET /api/agents/daily). */
export interface RuleChange {
  pair_id: string;
  pair: string;
  venue: "KALSHI" | "POLYMARKET";
  external_id: string;
  title: string;
  captured_at: string;
  before: string | null;
  after: string;
  review_status: string;
  was_approved: boolean;
}

/** A contract of the topic whose rule text changed, as the Verifier's listing found it. */
export interface TopicRuleChange {
  venue: "KALSHI" | "POLYMARKET";
  external_id: string;
  title: string;
  event_title: string | null;
  url: string | null;
  paired: boolean;
  rules_before: string | null;
  rules_after: string | null;
}

/** What the Verifier's latest daily run found changed: the "Daily update" bar. */
export interface DailyUpdate {
  run: { id: string; status: string; started_at: string; finished_at: string | null; headline: string | null } | null;
  interval_hours: number;
  next_due?: string | null;
  baseline?: boolean;
  watchlist?: { since: string | null; pairs: number; markets: number; read: number; errors: string[]; changes: RuleChange[] } | null;
  topic_rules_changed?: number;
  topic_rule_changes?: TopicRuleChange[];
  new_contracts?: number;
  gone_contracts?: number;
  fee_sources_changed?: string[];
  review?: Array<{ severity: string; area: string; title: string; detail: string | null }>;
}
