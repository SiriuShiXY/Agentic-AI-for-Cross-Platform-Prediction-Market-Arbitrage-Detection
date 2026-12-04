// Pieces shared by the Watchlist and the pair review page.

import Link from "next/link";

import { Amount, Badge, DirectionText, StatusBadge } from "@/components/ui";
import { DIRECTION_LEGS, REVIEW_LABEL, REVIEW_TONE, formatPrice, formatTime, pairName, reasonLabel } from "@/lib/format";
import type { DirectionQuote, Pair, ReviewStatus } from "@/lib/types";

export function ReviewBadge({ status }: { status: ReviewStatus }) {
  return <Badge tone={REVIEW_TONE[status]}>{REVIEW_LABEL[status]}</Badge>;
}

/** Both markets of a pair, one line per venue. */
export function PairMarkets({ pair }: { pair: Pair }) {
  return (
    <>
      <span className="pair__line">
        <span className="venue venue--kalshi">Kalshi</span>
        <span className="pair__title">{pairName(pair.kalshi_market.event_title, pair.kalshi_market.outcome_label, pair.kalshi_market.title)}</span>
        <span className="pair__id mono">{pair.kalshi_market.external_id}</span>
      </span>
      <span className="pair__line">
        <span className="venue venue--polymarket">Polymarket</span>
        <span className="pair__title">
          {pairName(pair.polymarket_market.event_title, pair.polymarket_market.outcome_label, pair.polymarket_market.title)}
        </span>
        <span className="pair__id mono" title={pair.polymarket_market.external_id}>
          {pair.polymarket_market.external_id.slice(0, 14)}…
        </span>
      </span>
    </>
  );
}

/** One direction of a pair as last priced: what both legs cost and whether anything is left. */
export function QuoteRow({ quote }: { quote: DirectionQuote }) {
  const legs = DIRECTION_LEGS[quote.direction];
  const href = `/runs/${quote.run_id}/evaluations/${quote.evaluation_id}`;
  return (
    <tr>
      <td>
        <Link href={href} className="direction-link">
          <span className="direction-letter">Direction {legs.letter}</span>
          <DirectionText direction={quote.direction} stacked />
        </Link>
      </td>
      <td className="right nowrap num">
        <span className="stack">
          <span>
            <span className="muted">Kalshi {legs.kalshi}</span> {formatPrice(quote.kalshi_best_ask)}
          </span>
          <span>
            <span className="muted">Polymarket {legs.polymarket}</span> {formatPrice(quote.polymarket_best_ask)}
          </span>
        </span>
      </td>
      <td className="right">
        <Amount value={quote.gross_spread} decimals={3} signed />
      </td>
      <td className="right">
        <Amount value={quote.position_qty} decimals={0} />
      </td>
      <td className="right">
        <Amount value={quote.total_fees} />
      </td>
      <td className="right">
        <Amount value={quote.net_profit} signed className="num--strong" />
      </td>
      <td>
        <StatusBadge status={quote.status} />
        {quote.reason_codes.length > 0 && (
          <ul className="reasons">
            {quote.reason_codes.map((code) => (
              <li key={code} title={code}>
                {reasonLabel(code)}
              </li>
            ))}
          </ul>
        )}
      </td>
      <td className="right nowrap">
        <Link href={href} className="detail-link">
          Detail →
        </Link>
      </td>
    </tr>
  );
}

export const QUOTE_COLUMNS = 8;

export function QuoteHead() {
  return (
    <thead>
      <tr>
        <th>Direction</th>
        <th className="right">Best asks</th>
        <th className="right">Gross spread</th>
        <th className="right">Size</th>
        <th className="right">Fees</th>
        <th className="right">Net profit</th>
        <th>Status and reason</th>
        <th aria-label="Detail" />
      </tr>
    </thead>
  );
}

/** A pair's block in a quotes table: the pair on top, its two directions below. */
/** Why a pair has no quotes: one of its contracts is no longer open, so no round prices it. */
function notScanned(pair: Pair): string {
  const ended = [
    ["Kalshi", pair.kalshi_market.status],
    ["Polymarket", pair.polymarket_market.status],
  ].filter(([, status]) => status !== "OPEN");
  if (ended.length === 0) return "Not in the latest scan round.";
  const folder = pair.suggestion?.found_in;
  return (
    `Not scanned: ${ended.map(([venue, status]) => `the ${venue} contract is ${status.toLowerCase()}`).join(" and ")}.` +
    (folder ? ` Found in ${folder.what ?? "a data folder"}; its order books are the recorded ones.` : "")
  );
}

export function PairQuotes({ pair, action }: { pair: Pair; action: string }) {
  return (
    <tbody>
      <tr className="pair-row">
        <th colSpan={QUOTE_COLUMNS} scope="rowgroup">
          <PairMarkets pair={pair} />
          <span className="pair__meta">
            <ReviewBadge status={pair.review_status} />
            {pair.open_episodes > 0 && <Badge tone="good">Arbitrage open now</Badge>}
            {pair.reviewed_by && pair.review_status !== "PENDING" && (
              <span className="muted">
                by {pair.reviewed_by}, {formatTime(pair.reviewed_at)}
              </span>
            )}
            {pair.history_episodes > 0 && (
              <Link href={`/pairs/${pair.id}#history`} className="pair__history" title="From the venues' price history and archived order books; open the pair to see them">
                Past 7 days: {pair.history_episodes} past {pair.history_episodes === 1 ? "arbitrage" : "arbitrages"}, {pair.history_confirmed} with a fill at an
                arbitrage price
              </Link>
            )}
            <Link href={`/pairs/${pair.id}`} className="detail-link">
              {action} →
            </Link>
          </span>
        </th>
      </tr>
      {pair.quotes.length === 0 ? (
        <tr>
          <td colSpan={QUOTE_COLUMNS} className="muted">
            {notScanned(pair)}
          </td>
        </tr>
      ) : (
        pair.quotes.map((quote) => <QuoteRow key={quote.evaluation_id} quote={quote} />)
      )}
    </tbody>
  );
}
