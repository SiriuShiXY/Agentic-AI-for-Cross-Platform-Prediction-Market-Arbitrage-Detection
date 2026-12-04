// Display helpers. Nothing here computes a result: decimals are reformatted as text, never
// parsed into floating point, and never rounded.

import type {
  DataOrigin,
  Direction,
  EvaluationStatus,
  Outcome,
  ReviewStatus,
  RunMode,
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

export const shortId = (id: string) => id.slice(0, 8);

export const VENUE_LABEL: Record<Venue, string> = { KALSHI: "Kalshi", POLYMARKET: "Polymarket" };

export const ORIGIN_LABEL: Record<DataOrigin, string> = { SYNTHETIC: "Synthetic", LIVE: "Live data" };

export const MODE_LABEL: Record<RunMode, string> = { REPLAY: "Replay", LIVE: "Live run" };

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
  STALE_BOOK_KALSHI: "The Kalshi book was too old",
  STALE_BOOK_POLYMARKET: "The Polymarket book was too old",
  VENUE_TIME_SKEW: "The two books were read too far apart",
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

export const REVIEW_LABEL: Record<ReviewStatus, string> = {
  APPROVED: "Tracked",
  PENDING: "Awaiting review",
  REJECTED: "Rejected",
};

export const REVIEW_TONE: Record<ReviewStatus, Tone> = {
  APPROVED: "good",
  PENDING: "warn",
  REJECTED: "neutral",
};

const END_REASON_LABEL: Record<string, string> = {
  SCAN_GAP: "Lost sight of it (no scan for a while)",
  GONE: "The prices moved back",
  DATA_GAP: "The price history has a hole here",
};

/** Why an episode ended: the status of the round that found it gone. */
export function endReasonLabel(reason: string | null): string {
  if (!reason) return EMPTY;
  return END_REASON_LABEL[reason] ?? STATUS_LABEL[reason as EvaluationStatus] ?? reason;
}

/** 95 -> "1m 35s", 3725 -> "1h 02m", 200000 -> "2d 07h". Whole seconds in, text out. */
export function formatDuration(totalSeconds: number | null | undefined): string {
  if (totalSeconds === null || totalSeconds === undefined) return EMPTY;
  const seconds = Math.max(0, Math.floor(totalSeconds));
  const pad = (value: number) => String(value).padStart(2, "0");
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${pad(seconds % 60)}s`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ${pad(Math.floor((seconds % 3600) / 60))}m`;
  return `${Math.floor(seconds / 86400)}d ${pad(Math.floor((seconds % 86400) / 3600))}h`;
}

/** "Fed decision in Dec 2026?" + "Hike 25bps" -> a short name for a pair. */
export function pairName(eventTitle: string | null, label: string | null, fallback: string | null): string {
  if (eventTitle && label) return `${eventTitle.replace(/\?$/, "")} · ${label}`;
  return fallback ?? eventTitle ?? label ?? EMPTY;
}

/** "2026-11-25T17:56:00Z" -> "2026-11-25 17:56": minute precision, for history rows whose header says UTC. */
export function formatMinute(iso: string | null | undefined): string {
  if (!iso) return EMPTY;
  const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/.exec(iso);
  return match ? `${match[1]} ${match[2]}` : iso;
}

/** 3438 of 3478 -> "98.8%". A share of two counts, for display only. */
export function formatShare(part: number, whole: number): string {
  if (whole <= 0) return EMPTY;
  return `${((100 * part) / whole).toFixed(1)}%`;
}

/** 1234567 -> "1,234,567". */
export function formatCount(value: number): string {
  return String(Math.trunc(value)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** "581489.868603" -> "581,489": the whole part of a decimal, for sizes where the fraction is noise. */
export function formatWhole(value: string | null | undefined): string {
  if (value === null || value === undefined) return EMPTY;
  const match = /^(-?)(\d+)/.exec(value);
  return match ? `${match[1]}${match[2].replace(/\B(?=(\d{3})+(?!\d))/g, ",")}` : value;
}

/**
 * Round a decimal string to `places` (half away from zero), working on the digits themselves so
 * that no floating point is involved. Used only where a figure is an estimate and extra digits
 * would suggest a precision it does not have; exact results are never rounded.
 */
export function roundDecimal(value: string, places: number): string {
  const match = /^(-?)(\d+)(?:\.(\d+))?$/.exec(value);
  if (!match) return value;
  const [, sign, whole, fraction = ""] = match;
  if (fraction.length <= places) return value;
  const digits = (whole + fraction.slice(0, places)).split("").map(Number);
  if (Number(fraction[places]) >= 5) {
    let index = digits.length - 1;
    while (index >= 0 && digits[index] === 9) {
      digits[index] = 0;
      index -= 1;
    }
    if (index >= 0) digits[index] += 1;
    else digits.unshift(1);
  }
  const text = digits.join("");
  const cut = text.length - places;
  const rounded = places > 0 ? `${text.slice(0, cut)}.${text.slice(cut)}` : text;
  return `${/[1-9]/.test(rounded) ? sign : ""}${rounded}`;
}
