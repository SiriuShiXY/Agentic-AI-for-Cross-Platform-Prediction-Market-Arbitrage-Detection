import type { Metadata } from "next";

import { AutoRefresh } from "@/components/auto-refresh";
import { PairQuotes, QuoteHead } from "@/components/pairs";
import { SeekerDesk } from "@/components/seeker-desk";
import { getCandidates, getDesk, getLiveView, listPairs } from "@/lib/api";
import { formatMinute, formatTime } from "@/lib/format";
import type { Candidates, Pair } from "@/lib/types";

// Rendered per request: the page shows whatever is stored right now.
export const dynamic = "force-dynamic";

export const metadata: Metadata = { title: "Watchlist" };

export default async function WatchlistPage() {
  const [pairs, desk, feed, live] = await Promise.all([listPairs(), getDesk(), getCandidates(), getLiveView()]);
  // WATCHLIST_CANDIDATES=seeker: a pair is a candidate only once the Seeker's live run read it as paying in the same cases, or the box below added it.
  const bySeeker = feed?.mode === "seeker";
  // LIVE_PAIRS=approved: the Live page shows a pair only once it is approved here.
  const liveNeedsApproval = live?.pairs === "approved";
  const listed = new Set(feed?.pair_ids ?? []);
  const tracked = pairs.filter((pair) => pair.review_status === "APPROVED");
  const pending = pairs.filter((pair) => pair.review_status === "PENDING" && (!bySeeker || listed.has(pair.id)));
  const rejected = pairs.filter((pair) => pair.review_status === "REJECTED");
  const lastScan = pairs.flatMap((pair) => pair.quotes.map((quote) => quote.as_of)).sort().at(-1);

  return (
    <>
      <AutoRefresh seconds={bySeeker ? 5 : 30} />
      <div className="page-head">
        <h1>Watchlist</h1>
        <p>
          Pairs a person has approved are tracked: every scan round prices both directions, and only they can count as an arbitrage
          {liveNeedsApproval ? " or appear on the Live page" : ""}.{" "}
          {bySeeker
            ? "Candidates are the pairs the Seeker read as paying in the same cases from both rule texts, and the ones added through the box below. Each one waits here until someone compares the two rule texts and approves or rejects it."
            : "Candidates are proposed by matching market names, so each one waits here until someone compares the two rule texts and approves or rejects it."}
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
            <p className="muted">
              Nothing is tracked yet. Approve a candidate below to start following it{liveNeedsApproval ? "; it then also appears on the Live page" : ""}.
            </p>
          ) : (
            <QuotesTable pairs={tracked} action="Review" />
          )}
        </section>
      )}

      {feed && bySeeker && pairs.length > 0 && (
        <section className="card">
          <div className="card__head">
            <h2>Candidates awaiting review</h2>
            <span className="muted">
              {pending.length} read as the same by the Seeker, or added through the box above · open ones are scanned every round, but not counted until
              approved
            </span>
          </div>
          <SeekerFeed feed={feed} onLive={!liveNeedsApproval} />
          {pending.length > 0 && <QuotesTable pairs={pending} action="Compare rules and decide" />}
        </section>
      )}

      {!bySeeker && pending.length > 0 && (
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

const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** Seeker mode: where the Seeker's reading of the live contracts stands, above the candidates it has found so far. `onLive`: the Live page shows pairs nobody has approved yet. */
function SeekerFeed({ feed, onLive }: { feed: Candidates; onLive: boolean }) {
  const { run, held_back: held } = feed;
  const howToFill = (
    <>
      Run <code>make seeker-live</code>: it reads each Kalshi contract with its Polymarket candidates and both rule texts, and a pair appears here as soon as it
      is read as paying in the same cases. A pair the box above adds appears here too.
      {held > 0 && ` ${count(held, "stored pair")} ${held === 1 ? "waits" : "wait"} for one or the other${onLive ? ", shown on the Live page in the meantime" : ""}.`}
    </>
  );
  if (!run || feed.state === "none") {
    return <p className="muted">Nothing yet: the Seeker has not read the live contracts. {howToFill}</p>;
  }
  if (feed.state === "cleared") {
    return (
      <p className="muted">
        Emptied at {formatMinute(feed.cleared_at)} UTC. {howToFill}
      </p>
    );
  }
  const started = `${formatMinute(run.started_at)} UTC`;
  const model = run.model?.startsWith("langflow:") ? ` by the Langflow agent on ${run.model.slice("langflow:".length)}` : "";
  const notListed = [
    run.unpaired > 0 && `${count(run.unpaired, "pair")} it read as the same ${run.unpaired === 1 ? "is" : "are"} not stored as a pair, so the list cannot show ${run.unpaired === 1 ? "it" : "them"}.`,
    held > 0 &&
      `${count(held, "stored pair")} ${held === 1 ? "is" : "are"} not listed: the Seeker has not read ${held === 1 ? "it" : "them"} as the same${feed.state === "running" ? " so far" : ""}, and the box above was not asked for ${held === 1 ? "it" : "them"}.`,
  ].filter(Boolean);
  return (
    <>
      {feed.state === "running" && (
        <div className="notice notice--info notice--progress" role="status">
          <strong>Seeker reading</strong>
          <span>
            {run.read} of {count(run.contracts, "Kalshi contract")} read so far{model}, {run.found} read as paying in the same cases as a Polymarket contract.
            Started {started}; this page follows it.
          </span>
          <progress value={run.read} max={Math.max(run.contracts, 1)} aria-label="Contracts read" />
        </div>
      )}
      {feed.state === "stopped" && (
        <div className="notice notice--warn" role="status">
          <strong>Seeker stopped</strong>
          <span>
            The run of {started} stopped after {run.read} of {count(run.contracts, "Kalshi contract")}. What it read is listed; run <code>make seeker-live</code>{" "}
            again for the rest.
          </span>
        </div>
      )}
      {run.failed > 0 && (
        <div className="notice notice--warn" role="alert">
          <strong>Not read</strong>
          <span>
            The model did not answer for {run.failed} of the {count(run.read, "contract")} asked{run.problem ? ` (${run.problem})` : ""}.
            {run.failed === run.read && (
              <>
                {" "}
                Check the model&apos;s key in Langflow under Settings, Model Providers, then run <code>make seeker-live</code> again.
              </>
            )}
          </span>
        </div>
      )}
      {(feed.state === "finished" || notListed.length > 0) && (
        <p className="muted">
          {feed.state === "finished" &&
            `The Seeker's run of ${started} read ${run.failed > 0 ? `${run.read - run.failed} of ` : ""}${count(run.contracts, "Kalshi contract")} with the Polymarket candidates and both rule texts${model}: ${run.found} read as paying in the same cases as a Polymarket contract. `}
          {notListed.join(" ")}
        </p>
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
