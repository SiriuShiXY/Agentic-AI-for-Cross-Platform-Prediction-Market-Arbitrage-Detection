import type { Metadata } from "next";

import { AutoRefresh } from "@/components/auto-refresh";
import { PairQuotes, QuoteHead } from "@/components/pairs";
import { SeekerDesk } from "@/components/seeker-desk";
import { getDesk, listPairs } from "@/lib/api";
import { formatTime } from "@/lib/format";
import type { Pair } from "@/lib/types";

// Rendered per request: the page shows whatever is stored right now.
export const dynamic = "force-dynamic";

export const metadata: Metadata = { title: "Watchlist" };

export default async function WatchlistPage() {
  const [pairs, desk] = await Promise.all([listPairs(), getDesk()]);
  const tracked = pairs.filter((pair) => pair.review_status === "APPROVED");
  const pending = pairs.filter((pair) => pair.review_status === "PENDING");
  const rejected = pairs.filter((pair) => pair.review_status === "REJECTED");
  const lastScan = pairs.flatMap((pair) => pair.quotes.map((quote) => quote.as_of)).sort().at(-1);

  return (
    <>
      <AutoRefresh seconds={30} />
      <div className="page-head">
        <h1>Watchlist</h1>
        <p>
          Pairs a person has approved are tracked: every scan round prices both directions, and only they can count as an arbitrage. Candidates are
          proposed by matching market names, so each one waits here until someone compares the two rule texts and approves or rejects it.
        </p>
        <p className="muted">{lastScan ? `Quotes from the scan round of ${formatTime(lastScan)}; the page refreshes itself.` : "No scan round yet."}</p>
      </div>

      {desk && <SeekerDesk desk={desk} />}

      {pairs.length === 0 && (
        <section className="card empty">
          <h2>No pairs yet</h2>
          <p>
            Start the worker with <code>make live</code>. It reads the Fed-decision markets on both venues and proposes the pairs that share a meeting
            and an outcome.
          </p>
        </section>
      )}

      {pairs.length > 0 && (
        <section className="card">
          <div className="card__head">
            <h2>Tracked pairs</h2>
            <span className="muted">
              {tracked.length} approved · best ask on each venue, and what is left after depth and fees at the largest size worth buying
            </span>
          </div>
          {tracked.length === 0 ? (
            <p className="muted">Nothing is tracked yet. Approve a candidate below to start following it.</p>
          ) : (
            <QuotesTable pairs={tracked} action="Review" />
          )}
        </section>
      )}

      {pending.length > 0 && (
        <section className="card">
          <div className="card__head">
            <h2>Candidates awaiting review</h2>
            <span className="muted">{pending.length} proposed by the matcher or through the box above · open ones are scanned every round, but not counted until approved</span>
          </div>
          <QuotesTable pairs={pending} action="Compare rules and decide" />
        </section>
      )}

      {rejected.length > 0 && (
        <section className="card">
          <details>
            <summary>
              <h2>Rejected pairs</h2>
              <span className="muted">{rejected.length} · no longer scanned</span>
            </summary>
            <QuotesTable pairs={rejected} action="Review again" />
          </details>
        </section>
      )}
    </>
  );
}

function QuotesTable({ pairs, action }: { pairs: Pair[]; action: string }) {
  return (
    <div className="table-wrap">
      <table className="table table--results">
        <QuoteHead />
        {pairs.map((pair) => (
          <PairQuotes key={pair.id} pair={pair} action={action} />
        ))}
      </table>
    </div>
  );
}
