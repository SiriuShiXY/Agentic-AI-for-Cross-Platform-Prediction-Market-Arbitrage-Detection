// Shapes returned by the read API (backend/src/arbscan/api/schemas.py and contracts.py).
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
  version: string;
  note: string | null;
}

export interface EvaluationConfig {
  method: string;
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
  };
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  evaluation_count: number;
}

export interface MarketBrief {
  id: string;
  venue: Venue;
  external_id: string;
  title: string;
  data_origin: DataOrigin;
}

export interface BookBrief {
  id: string;
  outcome: Outcome;
  captured_at: string;
  source_ts: string | null;
  data_origin: DataOrigin;
}

export interface EvaluationSummary {
  id: string;
  run_id: string;
  pair_id: string;
  direction: Direction;
  method: string;
  status: EvaluationStatus;
  reason_codes: string[];
  gross_spread: Decimal | null;
  target_qty: Decimal;
  position_qty: Decimal | null;
  kalshi_cost: Decimal | null;
  polymarket_cost: Decimal | null;
  total_fees: Decimal | null;
  net_profit: Decimal | null;
  kalshi_market: MarketBrief;
  polymarket_market: MarketBrief;
  kalshi_book: BookBrief | null;
  polymarket_book: BookBrief | null;
  verdict: { id: string; verdict: Verdict; source: VerdictSource } | null;
  created_at: string;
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
  quote_currency: string;
  payout_per_contract: Decimal;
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
