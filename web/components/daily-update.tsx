// The "Daily update" bar under the top bar, on every page: what the Verifier's latest daily run
// found changed. Rules first: every watchlist contract is read again from its venue once a day, and
// a rule text that changed is shown with the words removed and added. A changed text puts an
// approved pair back to awaiting review, so the bar turns red when that happened.
//
// A server component: it reads GET /api/agents/daily when the page is rendered and shows nothing
// when the API cannot be reached.

import Link from "next/link";

import { getDailyUpdate } from "@/lib/api";
import type { DailyUpdate as Daily, RuleChange, TopicRuleChange } from "@/lib/types";

const WORDS_FOR_DIFF = 700; // longer texts are shown before/after without marking words

type Piece = { kind: "same" | "gone" | "new"; text: string };

/** Word-level difference of two texts by longest common subsequence. */
function wordDiff(before: string, after: string): Piece[] | null {
  const a = before.split(/(\s+)/).filter((word) => word.length > 0);
  const b = after.split(/(\s+)/).filter((word) => word.length > 0);
  if (a.length > WORDS_FOR_DIFF || b.length > WORDS_FOR_DIFF) return null;
  const table: number[][] = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0));
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      table[i][j] = a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
    }
  }
  const out: Piece[] = [];
  const push = (kind: Piece["kind"], text: string) => {
    const last = out[out.length - 1];
    if (last && last.kind === kind) last.text += text;
    else out.push({ kind, text });
  };
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) {
      push("same", a[i]);
      i++;
      j++;
    } else if (table[i + 1][j] >= table[i][j + 1]) {
      push("gone", a[i++]);
    } else {
      push("new", b[j++]);
    }
  }
  while (i < a.length) push("gone", a[i++]);
  while (j < b.length) push("new", b[j++]);
  return out;
}

function Diff({ before, after }: { before: string | null; after: string | null }) {
  const pieces = before !== null && after !== null ? wordDiff(before, after) : null;
  if (pieces === null) {
    return (
      <div className="daily__texts">
        <div>
          <span className="daily__label">Before</span>
          <p className="daily__text">{before ?? "—"}</p>
        </div>
        <div>
          <span className="daily__label">Now</span>
          <p className="daily__text">{after ?? "—"}</p>
        </div>
      </div>
    );
  }
  return (
    <p className="daily__text">
      {pieces.map((piece, index) =>
        piece.kind === "same" ? (
          <span key={index}>{piece.text}</span>
        ) : piece.kind === "gone" ? (
          <del key={index} className="daily__gone">
            {piece.text}
          </del>
        ) : (
          <ins key={index} className="daily__new">
            {piece.text}
          </ins>
        ),
      )}
    </p>
  );
}

const stamp = (at: string | null | undefined) => (at ? `${at.slice(0, 10)} ${at.slice(11, 16)} UTC` : "—");
const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? "" : "s"}`;

function WatchlistChange({ change }: { change: RuleChange }) {
  return (
    <li className="daily__change">
      <div className="daily__change-head">
        <span className={`daily__venue daily__venue--${change.venue.toLowerCase()}`}>{change.venue === "KALSHI" ? "Kalshi" : "Polymarket"}</span>
        <span className="mono">{change.external_id}</span>
        <span className="daily__muted">changed {stamp(change.captured_at)}</span>
        {change.was_approved && <span className="daily__flag">was approved · now {change.review_status.toLowerCase()}</span>}
        <Link href={`/pairs/${change.pair_id}`} className="daily__link">
          review pair →
        </Link>
      </div>
      <div className="daily__pair">{change.pair}</div>
      <Diff before={change.before} after={change.after} />
    </li>
  );
}

function TopicChange({ change }: { change: TopicRuleChange }) {
  return (
    <li className="daily__change">
      <div className="daily__change-head">
        <span className={`daily__venue daily__venue--${change.venue.toLowerCase()}`}>{change.venue === "KALSHI" ? "Kalshi" : "Polymarket"}</span>
        <span className="mono">{change.external_id}</span>
        {change.paired && <span className="daily__flag">on the watchlist</span>}
        {change.url && (
          <a href={change.url} className="daily__link" target="_blank" rel="noreferrer">
            venue →
          </a>
        )}
      </div>
      <div className="daily__pair">{change.title}</div>
      <Diff before={change.rules_before} after={change.rules_after} />
    </li>
  );
}

function Summary({ daily }: { daily: Daily }) {
  const watch = daily.watchlist;
  const watchChanges = watch?.changes.length ?? 0;
  const approvedHit = watch?.changes.filter((change) => change.was_approved).length ?? 0;
  const topic = daily.topic_rules_changed ?? 0;
  const fees = daily.fee_sources_changed?.length ?? 0;
  return (
    <>
      <span className="daily__tag">Daily update</span>
      <span className="daily__muted">Verifier · {stamp(daily.run?.started_at)}</span>
      <span className={watchChanges ? "daily__item daily__item--bad" : "daily__item daily__item--good"}>
        {watchChanges ? `${plural(watchChanges, "watchlist rule change")}${approvedHit ? ` · ${approvedHit} approved pair${approvedHit === 1 ? "" : "s"} back to review` : ""}` : `Watchlist rules unchanged${watch ? ` (${watch.read} read)` : ""}`}
      </span>
      <span className={topic ? "daily__item daily__item--warn" : "daily__item"}>{topic ? plural(topic, "Fed contract") + " changed rules" : "no topic rule changes"}</span>
      <span className="daily__item">{daily.baseline ? "baseline run" : plural(daily.new_contracts ?? 0, "new contract")}</span>
      <span className={fees ? "daily__item daily__item--warn" : "daily__item"}>{fees ? plural(fees, "fee source") + " changed" : "fees unchanged"}</span>
      <span className="daily__more">details</span>
    </>
  );
}

export async function DailyUpdate() {
  const daily = await getDailyUpdate();
  if (daily === null) return null;
  if (daily.run === null) {
    return (
      <section className="daily" aria-label="Daily update">
        <div className="container daily__bar">
          <span className="daily__tag">Daily update</span>
          <span className="daily__muted">The Verifier has not run yet: `make verifier` reads both venues&apos; rules and fees now.</span>
        </div>
      </section>
    );
  }
  const watch = daily.watchlist;
  const alert = (watch?.changes.length ?? 0) > 0;
  return (
    <section className={`daily${alert ? " daily--alert" : ""}`} aria-label="Daily update">
      <details className="container">
        <summary className="daily__bar">
          <Summary daily={daily} />
        </summary>
        <div className="daily__body">
          <p className="daily__muted">
            Once every {daily.interval_hours} h the Verifier reads every watchlist contract&apos;s rules again from its venue and compares them with the
            text stored before{watch?.since ? ` (changes since ${stamp(watch.since)})` : ""}. A changed text puts an approved pair back to awaiting review.
            Next run due {stamp(daily.next_due)}.
          </p>
          {daily.run.headline && <p className="daily__headline">{daily.run.headline}</p>}
          <h3 className="daily__h">Watchlist rules</h3>
          {watch && watch.changes.length > 0 ? (
            <ul className="daily__list">
              {watch.changes.map((change) => (
                <WatchlistChange key={`${change.pair_id}-${change.external_id}-${change.captured_at}`} change={change} />
              ))}
            </ul>
          ) : (
            <p className="daily__muted">
              {watch ? `No change: ${watch.read} of ${watch.markets} contracts in ${watch.pairs} pairs read again from their venues.` : "This run did not check the watchlist's rules."}
            </p>
          )}
          {watch && watch.errors.length > 0 && <p className="daily__muted">Not read: {watch.errors.slice(0, 5).join("; ")}</p>}
          <h3 className="daily__h">Fed topic contracts with changed rules</h3>
          {(daily.topic_rule_changes ?? []).length > 0 ? (
            <ul className="daily__list">
              {(daily.topic_rule_changes ?? []).map((change) => (
                <TopicChange key={`${change.venue}-${change.external_id}`} change={change} />
              ))}
            </ul>
          ) : (
            <p className="daily__muted">None.</p>
          )}
          {(daily.review ?? []).length > 0 && (
            <>
              <h3 className="daily__h">To look at</h3>
              <ul className="daily__findings">
                {(daily.review ?? []).map((finding, index) => (
                  <li key={index}>
                    <strong>{finding.title}</strong>
                    {finding.detail ? ` — ${finding.detail}` : ""}
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      </details>
    </section>
  );
}
