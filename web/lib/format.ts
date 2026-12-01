// Display helpers. Nothing here computes a result: decimals are reformatted as text, never
// parsed into floating point, and never rounded.

import type {
  DataOrigin,
  Direction,
  EvaluationStatus,
  Outcome,
  RunMode,
  RunStatus,
  Stage,
  StageOutcome,
  Venue,
  Verdict,
  VerdictSource,
} from "./types";

export const EMPTY = "—";

/**
 * Show a decimal string with at least `minDecimals` places. Trailing zeros beyond that are
 * dropped; significant digits are never cut, so "2.200" -> "2.20" and "0.013" stays "0.013".
 */
export function formatDecimal(value: string | null | undefined, minDecimals = 2): string {
  if (value === null || value === undefined) return EMPTY;
  const match = /^(-?)(\d+)(?:\.(\d+))?$/.exec(value);
  if (!match) return value;
  const [, sign, whole, fraction = ""] = match;
  const kept = fraction.replace(/0+$/, "").padEnd(minDecimals, "0");
  return `${sign}${whole}${kept ? `.${kept}` : ""}`;
}

export const formatMoney = (value: string | null | undefined) => formatDecimal(value, 2);
export const formatPrice = (value: string | null | undefined) => formatDecimal(value, 2);
export const formatQty = (value: string | null | undefined) => formatDecimal(value, 0);

/** "2026-12-01T14:00:01.650000Z" -> "2026-12-01 14:00:01.650 UTC". Always UTC, never the viewer's zone. */
export function formatTime(iso: string | null | undefined): string {
  if (!iso) return EMPTY;
  const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z$/.exec(iso);
  if (!match) return iso;
  const [, date, time, fraction = ""] = match;
  const millis = fraction.slice(0, 3).replace(/0+$/, "");
  return `${date} ${time}${millis ? `.${millis.padEnd(3, "0")}` : ""} UTC`;
}

/** Time of day only ("14:00:01"), for columns whose header already says UTC. */
export function formatClock(iso: string | null | undefined): string {
  const full = formatTime(iso);
  return full === EMPTY ? full : full.slice(11).replace(" UTC", "");
}

export const shortId = (id: string) => id.slice(0, 8);

export const VENUE_LABEL: Record<Venue, string> = { KALSHI: "Kalshi", POLYMARKET: "Polymarket" };

export const ORIGIN_LABEL: Record<DataOrigin, string> = { SYNTHETIC: "Synthetic", LIVE: "Live data" };

export const MODE_LABEL: Record<RunMode, string> = { REPLAY: "Replay", LIVE: "Live run" };

export const RUN_STATUS_LABEL: Record<RunStatus, string> = {
  PENDING: "Pending",
  RUNNING: "Running",
  COMPLETED: "Completed",
  FAILED: "Failed",
};

export const VERDICT_LABEL: Record<Verdict, string> = {
  EQUIVALENT: "Equivalent",
  NON_EQUIVALENT: "Not equivalent",
  NEEDS_REVIEW: "Needs review",
};

export const VERDICT_SOURCE_LABEL: Record<VerdictSource, string> = { MANUAL: "Manual", AGENT: "Agent" };

/** The outcome bought on each venue for a direction. */
export const DIRECTION_LEGS: Record<Direction, { kalshi: Outcome; polymarket: Outcome; letter: string }> = {
  KALSHI_YES_POLYMARKET_NO: { kalshi: "YES", polymarket: "NO", letter: "A" },
  KALSHI_NO_POLYMARKET_YES: { kalshi: "NO", polymarket: "YES", letter: "B" },
};

export const STATUS_LABEL: Record<EvaluationStatus, string> = {
  PASS: "Pass",
  NO_POSITIVE_GROSS_SPREAD: "No positive gross spread",
  INSUFFICIENT_DATA: "Insufficient data",
  NOT_EQUIVALENT: "Rules not equivalent",
  NEEDS_REVIEW: "Needs review",
  INSUFFICIENT_DEPTH: "Insufficient depth",
  NO_NET_PROFIT_AFTER_FEES: "No profit after fees",
};

export type Tone = "good" | "bad" | "warn" | "neutral" | "info";

export const STATUS_TONE: Record<EvaluationStatus, Tone> = {
  PASS: "good",
  NO_POSITIVE_GROSS_SPREAD: "bad",
  INSUFFICIENT_DATA: "warn",
  NOT_EQUIVALENT: "bad",
  NEEDS_REVIEW: "warn",
  INSUFFICIENT_DEPTH: "bad",
  NO_NET_PROFIT_AFTER_FEES: "bad",
};

const REASON_LABEL: Record<string, string> = {
  MISSING_BOOK_KALSHI: "The Kalshi book is missing",
  MISSING_BOOK_POLYMARKET: "The Polymarket book is missing",
  NO_ASKS_KALSHI: "The Kalshi book has no asks",
  NO_ASKS_POLYMARKET: "The Polymarket book has no asks",
  GROSS_SPREAD_NOT_POSITIVE: "The two best asks add up to at least the payout",
  NO_VERDICT_FOR_RULE_VERSIONS: "No verdict for the current rule versions",
  VERDICT_NON_EQUIVALENT: "The verdict is not equivalent",
  VERDICT_NEEDS_REVIEW: "The verdict needs review",
  FEE_SCHEDULE_UNKNOWN_KALSHI: "The Kalshi fee schedule is unknown",
  FEE_SCHEDULE_UNKNOWN_POLYMARKET: "The Polymarket fee schedule is unknown",
  BELOW_MIN_ORDER_SIZE: "The fillable size is below the minimum order",
  DEPTH_BELOW_TARGET: "Depth is below the target; sized to what can fill",
  NET_PROFIT_NOT_POSITIVE: "Net profit after cost and fees is not positive",
};

export const reasonLabel = (code: string) => REASON_LABEL[code] ?? code;

export const STAGE_LABEL: Record<Stage, string> = {
  BOOKS: "Books valid",
  GROSS_SPREAD: "Gross-spread pre-screen",
  MATCH_VERDICT: "Match verdict",
  DEPTH_AND_FEES: "Depth walk and fees",
};

export const STAGE_OUTCOME_LABEL: Record<StageOutcome, string> = {
  PASSED: "Passed",
  FAILED: "Failed",
  NOT_REACHED: "Not reached",
};

export const STAGE_OUTCOME_TONE: Record<StageOutcome, Tone> = {
  PASSED: "good",
  FAILED: "bad",
  NOT_REACHED: "neutral",
};

/** "fomc_synthetic_v1@sha256:6647…" for a full input revision. */
export function shortRevision(inputRevision: string): string {
  const [name, digest] = inputRevision.split("@sha256:");
  return digest ? `${name}@sha256:${digest.slice(0, 8)}…` : inputRevision;
}
