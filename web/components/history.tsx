// Past arbitrages, from the venues' price history and an archive of Polymarket's order books.
// Shown on the pair page.
//
// These are not scanner results. Kalshi's leg is its real best quote; Polymarket's is its real
// quote where the archive covers the interval and an estimate from its midpoint elsewhere; and
// Kalshi's size is assumed. Everything here says which wherever a number is shown.

import { Amount, Badge, DirectionText } from "@/components/ui";
import {
  DIRECTION_LEGS,
  endReasonLabel,
  formatCount,
  formatDuration,
  formatMinute,
  formatPrice,
  formatShare,
  formatWhole,
} from "@/lib/format";
import type { HistoryCalibration, HistoryEpisode, HistoryQuotes } from "@/lib/types";

export const HISTORY_WINDOWS = [
  { days: 1, label: "24 hours" },
  { days: 7, label: "7 days" },
  { days: 30, label: "30 days" },
];

export function windowLabel(days: number): string {
  return HISTORY_WINDOWS.find((window) => window.days === days)?.label ?? `${days} days`;
}

const QUOTES: Record<HistoryQuotes, { tone: "good" | "warn" | "neutral"; label: string; title: string }> = {
  REAL: {
    tone: "good",
    label: "Real quotes",
    title: "Both venues' real best prices throughout: Kalshi's from its candlesticks, Polymarket's replayed from the order-book archive",
  },
  MIXED: {
    tone: "warn",
    label: "Partly estimated",
    title: "Polymarket's real quotes for part of it; the rest - hours the archive has not published yet - from its midpoint plus the measured half spread",
  },
  ESTIMATED: {
    tone: "neutral",
    label: "Estimated",
    title: "Polymarket's side from its midpoint plus the measured half spread: the order-book archive does not cover these hours yet",
  },
};

export function QuotesBadge({ quotes }: { quotes: HistoryQuotes }) {
  const entry = QUOTES[quotes];
  return (
    <Badge tone={entry.tone} title={entry.title}>
      {entry.label}
    </Badge>
  );
}

/** One row per past arbitrage of a pair. */
export function HistoryEpisodesTable({ episodes }: { episodes: HistoryEpisode[] }) {
  return (
    <div className="table-wrap">
      <table className="table table--results">
        <thead>
          <tr>
            <th>Direction</th>
            <th>First seen (UTC)</th>
            <th>Lasted</th>
            <th className="right">Best net profit</th>
            <th className="right">Prices then</th>
            <th>Polymarket side</th>
            <th>Ended because</th>
          </tr>
        </thead>
        <tbody>
          {episodes.map((episode) => {
            const legs = DIRECTION_LEGS[episode.direction];
            return (
              <tr key={episode.id}>
                <td>
                  <span className="direction-letter">Direction {legs.letter}</span>
                  <DirectionText direction={episode.direction} stacked />
                </td>
                <td className="nowrap">{formatMinute(episode.started_at)}</td>
                <td className="nowrap">
                  {formatDuration(episode.duration_seconds)}
                  {episode.is_open && (
                    <>
                      {" "}
                      <Badge tone="good">still there</Badge>
                    </>
                  )}
                  <span className="direction-letter">{episode.resolution_seconds === 60 ? "1-minute data" : "5-minute data"}</span>
                </td>
                <td className="right nowrap">
                  <Amount value={episode.peak_net_profit} signed round={2} className="num--strong" />
                  <span className="direction-letter">
                    on {formatWhole(episode.peak_qty)} contracts · first <Amount value={episode.first_net_profit} signed round={2} />
                  </span>
                </td>
                <td className="right nowrap num">
                  <span className="stack">
                    <span>
                      <span className="muted">Kalshi {legs.kalshi}</span> {formatPrice(episode.peak_kalshi_ask)}
                    </span>
                    <span>
                      <span className="muted">Polymarket {legs.polymarket}</span> {formatPrice(episode.peak_polymarket_ask)}
                    </span>
                  </span>
                </td>
                <td>
                  <QuotesBadge quotes={episode.quotes} />
                  {episode.confirmed && (
                    <span className="direction-letter" title="Intervals in which a real Polymarket fill was itself at an arbitrage price against Kalshi's quote">
                      fills at an arbitrage price in {episode.fill_intervals} of {episode.intervals} intervals · {formatWhole(episode.fill_size)} shares
                    </span>
                  )}
                </td>
                <td>{episode.is_open ? <span className="muted">still there at the last reading</span> : endReasonLabel(episode.end_reason)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/** How the history compared with the scanner's own order books. */
export function CalibrationNote({ calibration }: { calibration: HistoryCalibration | null }) {
  if (calibration === null) {
    return <>Not checked against live order books yet: that needs the scanner to have run during a stretch the history also covers.</>;
  }
  const real = calibration.polymarket_real_compared;
  const estimated = calibration.polymarket_compared - real;
  return (
    <>
      Checked against the scanner&apos;s own order books over the last 24 hours of overlap: Kalshi&apos;s price was the same in{" "}
      {formatShare(calibration.kalshi_same, calibration.kalshi_compared)} of {formatCount(calibration.kalshi_compared)} comparisons and never lower.{" "}
      {real > 0 ? (
        <>
          Polymarket&apos;s archived real quote was the same as the scanner&apos;s own read in {formatShare(calibration.polymarket_real_same, real)} of{" "}
          {formatCount(real)} comparisons, higher — the cautious side, expected from keeping each minute&apos;s worst quote — in{" "}
          {formatShare(calibration.polymarket_real_higher, real)}, and lower in {formatShare(calibration.polymarket_real_lower, real)}.{" "}
        </>
      ) : (
        <>No hour of archived real quotes overlaps the scanner&apos;s own collection yet; the archive publishes two to three hours behind. </>
      )}
      {estimated > 0 && (
        <>
          Where the history still rests on Polymarket&apos;s midpoint ({formatCount(estimated)} comparisons), the estimated price was the same in{" "}
          {formatShare(calibration.polymarket_same - calibration.polymarket_real_same, estimated)}, within half a cent in{" "}
          {formatShare(calibration.polymarket_within_half_cent - calibration.polymarket_real_within_half_cent, estimated)}, and lower — the optimistic
          side — in {formatShare(calibration.polymarket_estimate_lower - calibration.polymarket_real_lower, estimated)}.{" "}
        </>
      )}
      Overall both agreed on whether the two best prices added up to less than the payout in{" "}
      {formatShare(calibration.spread_same_sign, calibration.spread_compared)}.
    </>
  );
}
