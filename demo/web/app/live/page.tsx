import type { Metadata } from "next";
import Link from "next/link";

import { LiveBoard } from "@/components/live-board";
import { getLivePairs } from "@/lib/api";

// Rendered per request: the list of pairs is whatever is stored right now.
export const dynamic = "force-dynamic";

export const metadata: Metadata = { title: "Live" };

export default async function LivePage() {
  const pairs = await getLivePairs();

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
      </div>

      {pairs.length === 0 ? (
        <section className="card empty">
          <h2>No pairs to watch yet</h2>
          <p>
            Start the worker with <code>make live</code>. It reads the Fed-decision markets on both venues and proposes the pairs; they appear here as
            soon as they exist.
          </p>
        </section>
      ) : (
        <LiveBoard pairs={pairs} />
      )}
    </>
  );
}
