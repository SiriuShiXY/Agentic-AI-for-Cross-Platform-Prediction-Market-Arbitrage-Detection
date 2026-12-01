import Link from "next/link";

import { Amount, DirectionText, ModeBadge, OriginBadge, StatusBadge, SyntheticNotice, VerdictBadge } from "@/components/ui";
import { listEvaluations, listRuns } from "@/lib/api";
import { DIRECTION_LEGS, RUN_STATUS_LABEL, formatClock, formatTime, reasonLabel, shortId, shortRevision } from "@/lib/format";
import type { EvaluationSummary, Run } from "@/lib/types";

// Rendered per request: the page shows whatever is stored right now.
export const dynamic = "force-dynamic";

export default async function ScannerPage({ searchParams }: { searchParams: Promise<{ run?: string }> }) {
  const { run: requestedRun } = await searchParams;
  const runs = await listRuns();

  if (runs.length === 0) {
    return (
      <>
        <PageHead />
        <section className="card empty">
          <h2>No scan runs yet</h2>
          <p>
            The database is empty. Run <code>make demo</code> in the repository root: it migrates the database, imports the synthetic sample and
            evaluates one round.
          </p>
        </section>
      </>
    );
  }

  const run = runs.find((candidate) => candidate.id === requestedRun) ?? runs[0];
  const evaluations = await listEvaluations(run.id);

  // One block per pair, in the order the API returned them (best net profit first).
  const byPair = new Map<string, EvaluationSummary[]>();
  for (const evaluation of evaluations) {
    byPair.set(evaluation.pair_id, [...(byPair.get(evaluation.pair_id) ?? []), evaluation]);
  }

  return (
    <>
      <PageHead />

      <section className="card">
        <div className="card__head">
          <h2>Scan runs</h2>
          <span className="muted">
            {runs.length} {runs.length === 1 ? "run" : "runs"}, newest book time first
          </span>
        </div>
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>Run</th>
                <th>Mode</th>
                <th>Data origin</th>
                <th>Book time (as of)</th>
                <th>Status</th>
                <th>Input revision</th>
                <th className="right">Evaluations</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((candidate) => (
                <RunRow key={candidate.id} run={candidate} selected={candidate.id === run.id} />
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="card">
        <div className="card__head">
          <h2>Evaluations</h2>
          <span className="muted">
            Run <code>{shortId(run.id)}</code> · as of {formatTime(run.as_of)} · each pair is evaluated once per buy direction
          </span>
        </div>

        {run.data_origin === "SYNTHETIC" && (
          <SyntheticNotice>
            The contracts, rules and order books in this run are hand-built to exercise the pipeline. They are not real quotes or real listings from
            either venue.
          </SyntheticNotice>
        )}

        {evaluations.length === 0 ? (
          <p className="muted">This run has no evaluations yet (status: {RUN_STATUS_LABEL[run.status]}).</p>
        ) : (
          <div className="table-wrap">
            <table className="table table--results">
              <thead>
                <tr>
                  <th>Direction</th>
                  <th>Book time (UTC)</th>
                  <th className="right">Gross spread</th>
                  <th className="right">Position / target</th>
                  <th className="right">Fees</th>
                  <th className="right">Net profit</th>
                  <th>Status and reason</th>
                  <th>Verdict</th>
                  <th aria-label="Detail" />
                </tr>
              </thead>
              {[...byPair.entries()].map(([pairId, rows]) => (
                <tbody key={pairId}>
                  <PairHeaderRow evaluation={rows[0]} />
                  {rows.map((evaluation) => (
                    <EvaluationRow key={evaluation.id} evaluation={evaluation} />
                  ))}
                </tbody>
              ))}
            </table>
          </div>
        )}

        <p className="footnote">
          Gross spread = payout per pair − the best ask on each venue, top of book only. Net profit buys the target position level by level and
          subtracts both legs&apos; cost and fees. &ldquo;Pass&rdquo; means net profit is still positive after depth and fees, on the stored
          snapshots and under the assumptions listed on the detail page.
        </p>
      </section>
    </>
  );
}

function PageHead() {
  return (
    <div className="page-head">
      <h1>Scanner</h1>
      <p>
        Stored scan runs and the evaluation of each candidate direction. Open any direction for its Pair Detail: both order books, the rule sources
        and the level-by-level calculation.
      </p>
    </div>
  );
}

function RunRow({ run, selected }: { run: Run; selected: boolean }) {
  return (
    <tr className={selected ? "is-selected" : undefined}>
      <td className="nowrap">
        <Link href={`/?run=${run.id}`} className="mono" title={run.id}>
          {shortId(run.id)}
        </Link>
        {selected && <span className="muted"> · shown below</span>}
      </td>
      <td>
        <ModeBadge mode={run.mode} />
      </td>
      <td>
        <OriginBadge origin={run.data_origin} />
      </td>
      <td className="nowrap">{formatTime(run.as_of)}</td>
      <td className="nowrap">{RUN_STATUS_LABEL[run.status]}</td>
      <td className="mono" title={run.input_revision}>
        {shortRevision(run.input_revision)}
      </td>
      <td className="right num">{run.evaluation_count}</td>
    </tr>
  );
}

/** The pair a block of direction rows belongs to. */
function PairHeaderRow({ evaluation }: { evaluation: EvaluationSummary }) {
  const { kalshi_market: kalshi, polymarket_market: polymarket } = evaluation;
  return (
    <tr className="pair-row">
      <th colSpan={9} scope="rowgroup">
        <span className="pair__line">
          <span className="venue venue--kalshi">Kalshi</span>
          <span className="pair__title">{kalshi.title}</span>
          <span className="pair__id mono">{kalshi.external_id}</span>
        </span>
        <span className="pair__line">
          <span className="venue venue--polymarket">Polymarket</span>
          <span className="pair__title">{polymarket.title}</span>
          <span className="pair__id mono">{polymarket.external_id}</span>
        </span>
      </th>
    </tr>
  );
}

function EvaluationRow({ evaluation }: { evaluation: EvaluationSummary }) {
  const href = `/runs/${evaluation.run_id}/evaluations/${evaluation.id}`;
  const legs = DIRECTION_LEGS[evaluation.direction];
  return (
    <tr data-evaluation-id={evaluation.id}>
      <td>
        <Link href={href} className="direction-link">
          <span className="direction-letter">Direction {legs.letter}</span>
          <DirectionText direction={evaluation.direction} stacked />
        </Link>
      </td>
      <td className="nowrap">
        <span className="stack">
          <span>
            <span className="muted">Kalshi</span> {formatClock(evaluation.kalshi_book?.captured_at)}
          </span>
          <span>
            <span className="muted">Polymarket</span> {formatClock(evaluation.polymarket_book?.captured_at)}
          </span>
        </span>
      </td>
      <td className="right">
        <Amount field="gross_spread" value={evaluation.gross_spread} signed />
      </td>
      <td className="right nowrap">
        <Amount field="position_qty" value={evaluation.position_qty} decimals={0} />
        <span className="muted"> / </span>
        <Amount value={evaluation.target_qty} decimals={0} />
      </td>
      <td className="right">
        <Amount field="total_fees" value={evaluation.total_fees} />
      </td>
      <td className="right">
        <Amount field="net_profit" value={evaluation.net_profit} signed className="num--strong" />
      </td>
      <td>
        <StatusBadge status={evaluation.status} />
        {evaluation.reason_codes.length > 0 && (
          <ul className="reasons">
            {evaluation.reason_codes.map((code) => (
              <li key={code} title={code}>
                {reasonLabel(code)}
              </li>
            ))}
          </ul>
        )}
      </td>
      <td>
        {evaluation.verdict ? (
          <VerdictBadge verdict={evaluation.verdict.verdict} source={evaluation.verdict.source} />
        ) : (
          <span className="muted" title="The evaluation stopped before the verdict was read">
            Not read
          </span>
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
