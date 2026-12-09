import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { submitReview } from "@/app/actions";
import { CalibrationNote, HISTORY_WINDOWS, HistoryEpisodesTable, windowLabel } from "@/components/history";
import { HistoryChart } from "@/components/history-chart";
import { PairMarkets, QuoteHead, QuoteRow, ReviewBadge } from "@/components/pairs";
import { RulesPanel } from "@/components/rules";
import { Amount, Badge, Meta } from "@/components/ui";
import { ApiError, getLiveView, getPair, getPairHistory } from "@/lib/api";
import { REVIEW_LABEL, VERDICT_SOURCE_LABEL, formatDecimal, formatDuration, formatMinute, formatQty, formatShare, formatTime } from "@/lib/format";
import type { PairDetail, PairHistory } from "@/lib/types";

// Rendered per request: the page shows whatever is stored right now.
export const dynamic = "force-dynamic";

export const metadata: Metadata = { title: "Review pair" };

const SAVED: Record<string, string> = {
  APPROVE: "Approved. The pair is now tracked.",
  REJECT: "Rejected. The pair is no longer scanned.",
  RESET: "Decision taken back. The pair is waiting for review again.",
};
const ERRORS: Record<string, string> = {
  reviewer: "Enter your name: a decision is recorded with the person who made it.",
  decision: "Choose approve, reject or reset.",
  rejected: "The decision could not be recorded. Check that both markets still have a rule text.",
};

const HISTORY_SHOWN = 40; // rows of the history table; the window's CSV has them all

export default async function PairPage({
  params,
  searchParams,
}: {
  params: Promise<{ pairId: string }>;
  searchParams: Promise<{ saved?: string; error?: string; days?: string }>;
}) {
  const { pairId } = await params;
  const { saved, error, days: requested } = await searchParams;
  const days = HISTORY_WINDOWS.find((window) => String(window.days) === requested)?.days ?? 7;

  let data: PairDetail;
  let past: PairHistory;
  try {
    [data, past] = await Promise.all([getPair(pairId), getPairHistory(pairId, days)]);
  } catch (caught) {
    if (caught instanceof ApiError && (caught.status === 404 || caught.status === 422)) notFound();
    throw caught;
  }
  const { pair, kalshi_market, polymarket_market, history } = data;
  const checks = pair.suggestion?.checks ?? [];
  // LIVE_PAIRS=approved: an approval is also what puts the pair on the Live page (the rule of /api/live/pairs), so the notice leads there.
  const approvedNow = saved === "APPROVE" && pair.review_status === "APPROVED" && (await getLiveView())?.pairs === "approved";
  const trading = [pair.kalshi_market, pair.polymarket_market].every((market) => market.status === "OPEN" && market.data_origin === "LIVE");
  const nowOnLive = approvedNow && trading;
  // An approved pair of a closed or settled market is tracked, and the Live page has nothing to stream for it.
  const notOnLive = approvedNow && !trading && [pair.kalshi_market, pair.polymarket_market].every((market) => market.data_origin === "LIVE");

  return (
    <>
      <nav className="crumbs">
        <Link href="/watchlist">← Watchlist</Link>
      </nav>

      <div className="page-head">
        <h1>Review pair</h1>
        <div className="pair-title">
          <PairMarkets pair={pair} />
        </div>
        <div className="badge-row">
          <ReviewBadge status={pair.review_status} />
          {pair.open_episodes > 0 && <Badge tone="good">Arbitrage open now</Badge>}
          <Badge tone="neutral">{pair.source === "RULE_BASED" ? "Proposed by name matching" : "Proposed by hand"}</Badge>
        </div>
      </div>

      {saved && SAVED[saved] && (
        <div className="notice notice--info" role="status">
          <strong>Saved</strong>
          <span>
            {SAVED[saved]}
            {nowOnLive && (
              <>
                {" "}
                It is on the <Link href="/live">Live page</Link> now, with both venues&apos; books.
              </>
            )}
            {notOnLive && " It is not on the Live page: a market of this pair has closed or settled, so there are no live books for it."}
          </span>
        </div>
      )}
      {error && ERRORS[error] && (
        <div className="notice notice--warn" role="alert">
          <strong>Not saved</strong>
          <span>{ERRORS[error]}</span>
        </div>
      )}

      {/* ---- what to check, and the decision ------------------------------------------- */}
      <section className="card">
        <div className="card__head">
          <h2>Decision</h2>
          <span className="muted">Do the two markets below settle the same way in every case?</span>
        </div>
        <div className="grid-2">
          <div>
            <h3>Before you decide</h3>
            {pair.note && <p className="market-title">{pair.note}</p>}
            {checks.length > 0 ? (
              <ul className="plain-list">
                {checks.map((check) => (
                  <li key={check}>{check}</li>
                ))}
              </ul>
            ) : (
              <p className="muted">Compare the two rule texts below.</p>
            )}
            <p className="note-text">
              The decision is recorded as a manual verdict for exactly the two rule versions shown below. If either venue changes its rule text, the
              pair goes back to awaiting review.
            </p>
          </div>
          <form action={submitReview} className="review-form">
            <input type="hidden" name="pairId" value={pair.id} />
            <label>
              <span>Your name</span>
              <input type="text" name="reviewer" required autoComplete="name" placeholder="Who is making this decision" />
            </label>
            <label>
              <span>Note (optional)</span>
              <textarea name="note" rows={3} placeholder="What you checked, or why the pair is not equivalent" />
            </label>
            <div className="review-form__actions">
              <button type="submit" name="decision" value="APPROVE" className="button button--good">
                Approve and track
              </button>
              <button type="submit" name="decision" value="REJECT" className="button button--bad">
                Reject
              </button>
              <button type="submit" name="decision" value="RESET" className="button">
                Back to awaiting review
              </button>
            </div>
          </form>
        </div>
      </section>

      {/* ---- rules --------------------------------------------------------------------- */}
      <section className="card" id="rules">
        <div className="card__head">
          <h2>Rule texts</h2>
          <span className="muted">The versions in force now, as last read from each venue</span>
        </div>
        <div className="grid-2">
          <RulesPanel detail={kalshi_market} />
          <RulesPanel detail={polymarket_market} />
        </div>
      </section>

      {/* ---- latest quotes ------------------------------------------------------------- */}
      <section className="card">
        <div className="card__head">
          <h2>Latest quotes</h2>
          <span className="muted">{pair.quotes[0] ? `Scan round of ${formatTime(pair.quotes[0].as_of)}` : "Not in the latest scan round"}</span>
        </div>
        {pair.quotes.length > 0 && (
          <div className="table-wrap">
            <table className="table table--results">
              <QuoteHead />
              <tbody>
                {pair.quotes.map((quote) => (
                  <QuoteRow key={quote.evaluation_id} quote={quote} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* ---- the past, from the venues' price history ------------------------------------ */}
      <section className="card" id="history">
        <div className="card__head">
          <h2>Price history</h2>
          <span className="muted">Both venues&apos; best prices of the past: Kalshi from its own history, Polymarket from an order-book archive</span>
        </div>
        <nav className="segmented" aria-label="Time window of the price history">
          {HISTORY_WINDOWS.map((window) => (
            <Link
              key={window.days}
              href={`/pairs/${pair.id}?days=${window.days}#history`}
              className={window.days === days ? "is-active" : undefined}
              aria-current={window.days === days ? "page" : undefined}
            >
              Last {window.label}
            </Link>
          ))}
        </nav>
        {past.coverage === null ? (
          <p className="muted">
            The history of this pair has not been read yet. The worker reads it shortly after it starts and keeps it current; <code>make backfill</code>{" "}
            reads it once by hand.
          </p>
        ) : (
          <>
            {past.coverage.error && (
              <div className="notice notice--warn" role="note">
                <strong>Not refreshed</strong>
                <span>The last attempt to read this pair&apos;s history failed ({past.coverage.error}). What follows is the previous reading.</span>
              </div>
            )}
            <p className="status-line">
              Last {windowLabel(days)}: <strong>{past.all.count}</strong> past {past.all.count === 1 ? "arbitrage" : "arbitrages"},{" "}
              <strong>{past.real.count}</strong> of them on real quotes of both venues throughout and <strong>{past.confirmed.count}</strong> with a real
              Polymarket fill at an arbitrage price
              {past.all.count > 0 && (
                <>
                  ; together they lasted <strong>{formatDuration(past.all.total_duration_seconds)}</strong>, and the best one would have earned{" "}
                  <strong>
                    <Amount value={past.all.best_peak} signed round={2} />
                  </strong>
                </>
              )}
              .
            </p>
            <HistoryChart series={past.series} windowStart={past.window_start} windowEnd={past.window_end} notional={formatQty(past.coverage.notional_qty)} />

            {past.episodes.length > 0 && (
              <>
                <h3>Past arbitrages in this window</h3>
                <HistoryEpisodesTable episodes={past.episodes.slice(0, HISTORY_SHOWN)} />
                {past.episodes.length > HISTORY_SHOWN && (
                  <p className="footnote">
                    The {HISTORY_SHOWN} most recent of {past.episodes.length}. <a href={`/export/history.csv?days=${days}`}>This window as CSV</a> lists
                    them all, together with those of every other pair.
                  </p>
                )}
              </>
            )}

            <h3>What this rests on</h3>
            <Meta
              items={[
                {
                  label: "Covered",
                  value: `${formatMinute(past.coverage.covered_from)} to ${formatMinute(past.coverage.covered_to)} UTC, in ${
                    past.coverage.fine_from && past.coverage.covered_from && past.coverage.fine_from > past.coverage.covered_from
                      ? `one-minute steps since ${formatMinute(past.coverage.fine_from)} and five-minute steps before`
                      : "one-minute steps"
                  }`,
                },
                { label: "Kalshi leg", value: "The worst best bid and ask Kalshi showed during each interval: a real quote, from its one-minute candlesticks" },
                {
                  label: "Polymarket leg",
                  value: `Real quotes in ${past.intervals_real} of the ${past.intervals} intervals of this window (${formatShare(
                    past.intervals_real,
                    past.intervals,
                  )}): the worst best bid and ask of each minute, replayed from the order-book archive. In the others — hours the archive has not published yet — its midpoint plus half the spread${
                    past.half_spread_min !== null && past.half_spread_max !== null
                      ? past.half_spread_min === past.half_spread_max
                        ? ` (${formatDecimal(past.half_spread_min, 4)})`
                        : ` (${formatDecimal(past.half_spread_min, 4)} to ${formatDecimal(past.half_spread_max, 4)})`
                      : ""
                  }. ${past.coverage.spread_basis}`,
                },
                {
                  label: "Size",
                  value: `Up to ${formatQty(past.coverage.notional_qty)} contracts: less where Polymarket's best price held less when the minute ended, and nothing where it held under its minimum order of 5. Kalshi's past depth is not available anywhere, so its size is assumed`,
                },
                {
                  label: "Real fills",
                  value: `${past.intervals_with_fills} of the ${past.intervals} intervals had Polymarket fills. They are independent of any quote: an arbitrage is marked when one of them was itself at an arbitrage price`,
                },
                { label: "Against live books", value: <CalibrationNote calibration={past.calibration} /> },
                { label: "Order-book archive", value: past.archive_credit },
                { label: "Last read", value: `${formatMinute(past.coverage.computed_at)} UTC` },
              ]}
            />
          </>
        )}
      </section>

      {/* ---- history ------------------------------------------------------------------- */}
      <section className="card">
        <div className="card__head">
          <h2>Review history</h2>
          <span className="muted">Decisions are never edited; the newest one for the current rule versions is in force</span>
        </div>
        {history.length === 0 ? (
          <p className="muted">Nobody has reviewed this pair yet.</p>
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>When (UTC)</th>
                  <th>Decision</th>
                  <th>By</th>
                  <th>Note</th>
                  <th>Rule versions</th>
                </tr>
              </thead>
              <tbody>
                {history.map((record) => (
                  <tr key={record.id}>
                    <td className="nowrap">{formatTime(record.decided_at)}</td>
                    <td className="nowrap">{REVIEW_LABEL[record.status]}</td>
                    <td>
                      {record.decided_by} <span className="muted">({VERDICT_SOURCE_LABEL[record.source]})</span>
                    </td>
                    <td>{record.notes ?? <span className="muted">—</span>}</td>
                    <td>{record.applies_to_current_rules ? "current" : <span className="muted">an earlier rule text</span>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}
