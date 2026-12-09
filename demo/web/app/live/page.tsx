import type { Metadata } from "next";
import Link from "next/link";

import { AutoRefresh } from "@/components/auto-refresh";
import { LiveBoard } from "@/components/live-board";
import { getLivePairs, getLiveView } from "@/lib/api";

// Rendered per request: the list of pairs is whatever is stored right now.
export const dynamic = "force-dynamic";

export const metadata: Metadata = { title: "Live" };

const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export default async function LivePage() {
  const [pairs, view] = await Promise.all([getLivePairs(), getLiveView()]);
  // LIVE_PAIRS=approved: a pair is shown only once a person approved it on the Watchlist.
  const approvedOnly = view?.pairs === "approved";
  const waiting = approvedOnly ? (view?.held_back ?? 0) : 0;
  // Approved pairs with a market that closed or settled: tracked on the Watchlist, but nothing streams for them.
  const closed = approvedOnly ? (view?.closed ?? 0) : 0;
  const closedLine = `${count(closed, "approved pair")} ${closed === 1 ? "has" : "have"} a market that closed or settled, so there are no live books for ${closed === 1 ? "it" : "them"}.`;

  return (
    <>
      <div className="page-head">
        <h1>Live</h1>
        <p>
          Both venues&apos; order books as they move, straight from their public feeds into this page. Polymarket streams every change. Kalshi&apos;s
          stream needs an API key, so the API holds it and this page reads its books four times a second; without a key the API reads
          Kalshi&apos;s public books once a second instead, and the Kalshi badge says which. Nothing here is stored, and fees are only estimated per contract at
          the best prices: what the scanner prices and keeps is on the <Link href="/watchlist">Watchlist</Link>.
        </p>
        {approvedOnly && pairs.length > 0 && (
          <p className="muted">
            Shown: the {count(pairs.length, "pair")} a person approved on the Watchlist.
            {closed > 0 && ` Not shown: ${closedLine}`}
            {waiting > 0 && ` ${count(waiting, "more pair")} ${waiting === 1 ? "is" : "are"} stored and priced, and ${waiting === 1 ? "it appears" : "each appears"} here once it is approved.`}
          </p>
        )}
      </div>

      {pairs.length > 0 ? (
        <LiveBoard pairs={pairs} />
      ) : approvedOnly ? (
        <section className="card empty">
          {/* Nothing is streaming yet, so the page can simply ask again: the first approval then shows up by itself. */}
          <AutoRefresh seconds={5} />
          <h2>{closed > 0 ? "No approved pair is trading" : "No approved pair yet"}</h2>
          <p>
            This page shows a pair once a person has approved it{closed > 0 ? ", while both its markets are open" : ""}.{closed > 0 && ` ${closedLine}`} Open a
            candidate on the <Link href="/watchlist">Watchlist</Link>, compare the two rule
            texts and choose <strong>Approve and track</strong>: the pair appears here with both venues&apos; books.
            {waiting > 0 && ` ${count(waiting, "pair")} ${waiting === 1 ? "is" : "are"} stored and priced in the meantime.`}
          </p>
        </section>
      ) : (
        <section className="card empty">
          <h2>No pairs to watch yet</h2>
          <p>
            Start the worker with <code>make live</code>. It reads the Fed-decision markets on both venues and proposes the pairs; they appear here as
            soon as they exist.
          </p>
        </section>
      )}
    </>
  );
}
