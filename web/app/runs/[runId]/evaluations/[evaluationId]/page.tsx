import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { Amount, Badge, DirectionText, Linkified, Meta, ModeBadge, OriginBadge, StatusBadge, SyntheticNotice, VerdictBadge } from "@/components/ui";
import { ApiError, getEvaluation } from "@/lib/api";
import {
  DIRECTION_LEGS,
  EMPTY,
  STAGE_LABEL,
  STAGE_OUTCOME_LABEL,
  STAGE_OUTCOME_TONE,
  STATUS_LABEL,
  VENUE_LABEL,
  VERDICT_SOURCE_LABEL,
  formatMoney,
  formatPrice,
  formatQty,
  formatTime,
  reasonLabel,
  shortId,
} from "@/lib/format";
import type { EvaluationDetail, LegDetail, MarketDetail, OrderBookSnapshot, StageResult } from "@/lib/types";

// Rendered per request: the page shows whatever is stored right now.
export const dynamic = "force-dynamic";

export const metadata: Metadata = { title: "Pair Detail" };

type Params = { runId: string; evaluationId: string };

export default async function PairDetailPage({ params }: { params: Promise<Params> }) {
  const { runId, evaluationId } = await params;

  let data: EvaluationDetail;
  try {
    data = await getEvaluation(runId, evaluationId);
  } catch (error) {
    // Unknown or malformed ids are a missing page, not a server error.
    if (error instanceof ApiError && (error.status === 404 || error.status === 422)) notFound();
    throw error;
  }

  const { run, evaluation, kalshi_market, polymarket_market, kalshi_book, polymarket_book, verdict } = data;
  const result = evaluation.result;
  const details = result.details;
  const legs = DIRECTION_LEGS[result.direction];
  const sized = result.position_qty !== null;
  const stoppedAt = details.stages.find((stage) => stage.outcome === "FAILED");
  const stoppedText = stoppedAt ? `stopped at “${STAGE_LABEL[stoppedAt.stage]}”` : "stopped early";
  const synthetic = run.data_origin === "SYNTHETIC";

  return (
    <div data-evaluation-id={evaluation.id}>
      <nav className="crumbs">
        <Link href={`/?run=${run.id}`}>← Scanner</Link>
        <span className="muted">
          Run <code>{shortId(run.id)}</code> · evaluation <code>{shortId(evaluation.id)}</code>
        </span>
      </nav>

      <div className="page-head">
        <h1>Pair Detail</h1>
        <div className="pair-title">
          <span className="pair__line">
            <span className="venue venue--kalshi">Kalshi</span>
            {kalshi_market.market.title}
          </span>
          <span className="pair__line">
            <span className="venue venue--polymarket">Polymarket</span>
            {polymarket_market.market.title}
          </span>
        </div>
        <div className="badge-row">
          <StatusBadge status={result.status} />
          <OriginBadge origin={run.data_origin} />
          <ModeBadge mode={run.mode} />
          {verdict && <VerdictBadge verdict={verdict.verdict.verdict} source={verdict.verdict.source} />}
        </div>
      </div>

      {synthetic && (
        <SyntheticNotice>
          The contracts, rule texts and order books on this page are a hand-built sample, not real data from either venue, and the verdict was written
          by a person, not produced by the agent. The numbers show only that the calculation works.
        </SyntheticNotice>
      )}

      {/* ---- summary ------------------------------------------------------------------- */}
      <section className="tiles" aria-label="Evaluation summary">
        <div className="tile">
          <span className="tile__label">Direction {legs.letter}</span>
          <span className="tile__value tile__value--text">
            <DirectionText direction={result.direction} />
          </span>
          <span className="tile__note">The two legs together pay {formatQty(details.payout_per_pair)} per pair at expiry</span>
        </div>
        <div className="tile">
          <span className="tile__label">Gross spread (top of book)</span>
          <span className="tile__value">
            <Amount field="gross_spread" value={result.gross_spread} signed />
          </span>
          <span className="tile__note">
            {result.gross_spread !== null
              ? `${formatQty(details.payout_per_pair)} − ${formatPrice(details.kalshi_leg.best_ask)} − ${formatPrice(details.polymarket_leg.best_ask)}, per pair`
              : "No valid ask on one side; not computed"}
          </span>
        </div>
        <div className="tile">
          <span className="tile__label">Position / target</span>
          <span className="tile__value">
            <Amount field="position_qty" value={result.position_qty} decimals={0} />
            <span className="tile__unit"> / {formatQty(result.target_qty)}</span>
          </span>
          <span className="tile__note">
            {details.max_feasible_qty !== null
              ? `Ask depth on both sides can fill up to ${formatQty(details.max_feasible_qty)}`
              : "Position sizing was not reached"}
          </span>
        </div>
        <div className="tile">
          <span className="tile__label">Cost of both legs</span>
          <span className="tile__value">
            <Amount field="kalshi_cost" value={result.kalshi_cost} />
            <span className="tile__unit"> + </span>
            <Amount field="polymarket_cost" value={result.polymarket_cost} />
          </span>
          <span className="tile__note">Kalshi + Polymarket{sized ? `, ${formatMoney(details.total_cost)} in total` : ""}</span>
        </div>
        <div className="tile">
          <span className="tile__label">Fees</span>
          <span className="tile__value">
            <Amount field="total_fees" value={result.total_fees} />
          </span>
          <span className="tile__note">
            {sized ? `Kalshi ${formatMoney(result.kalshi_fee)} + Polymarket ${formatMoney(result.polymarket_fee)}` : "Fees were not reached"}
          </span>
        </div>
        <div className="tile tile--result">
          <span className="tile__label">Net profit</span>
          <span className="tile__value">
            <Amount field="net_profit" value={result.net_profit} signed />
          </span>
          <span className="tile__note">{sized ? "Both legs filled in full, under the listed assumptions" : "Net profit was not reached"}</span>
        </div>
      </section>

      {result.status === "PASS" ? (
        <p className="status-line">
          <strong>{STATUS_LABEL[result.status]}</strong>: on the stored snapshots and under the assumptions listed below, net profit is positive
          after both legs&apos; cost and fees.
        </p>
      ) : (
        <p className="status-line">
          <strong>{STATUS_LABEL[result.status]}</strong>
          {stoppedAt ? `: the evaluation ${stoppedText}` : ""}
          {result.reason_codes.length > 0 ? `. Reason: ${result.reason_codes.map(reasonLabel).join("; ")}` : ""}.
        </p>
      )}

      <nav className="jump" aria-label="On this page">
        <a href="#calc">Calculation</a>
        <a href="#books">Order books</a>
        <a href="#rules">Rule sources</a>
        <a href="#verdict">Match verdict</a>
        <a href="#stages">Stages</a>
        <a href="#trace">Assumptions and traceability</a>
      </nav>

      {/* ---- calculation --------------------------------------------------------------- */}
      <section className="card" id="calc">
        <div className="card__head">
          <h2>Calculation</h2>
          <span className="muted">Asks are bought cheapest first until the position is filled</span>
        </div>
        {sized ? (
          <>
            <div className="grid-2">
              <LegFills leg={details.kalshi_leg} />
              <LegFills leg={details.polymarket_leg} />
            </div>
            <div className="equation" aria-label="Net profit equation">
              <div>
                <span className="equation__lhs">Net profit</span>= position × payout per pair − Kalshi cost − Polymarket cost − fees
              </div>
              <div>
                <span className="equation__lhs" />= {formatQty(details.position_qty)} × {formatQty(details.payout_per_pair)} −{" "}
                {formatMoney(result.kalshi_cost)} − {formatMoney(result.polymarket_cost)} − {formatMoney(result.total_fees)}
              </div>
              <div>
                <span className="equation__lhs" />= <Amount field="net_profit" value={result.net_profit} signed className="num--strong" />
              </div>
            </div>
          </>
        ) : (
          <p className="muted">This evaluation {stoppedText}, before the depth walk and fees, so there are no fills to show.</p>
        )}
      </section>

      {/* ---- order books --------------------------------------------------------------- */}
      <section className="card" id="books">
        <div className="card__head">
          <h2>Order books</h2>
          <span className="muted">The two snapshots this evaluation priced. Highlighted levels are the asks it buys.</span>
        </div>
        <div className="grid-2">
          <BookPanel book={kalshi_book} leg={details.kalshi_leg} idField="kalshi_book_snapshot_id" />
          <BookPanel book={polymarket_book} leg={details.polymarket_leg} idField="polymarket_book_snapshot_id" />
        </div>
      </section>

      {/* ---- rules --------------------------------------------------------------------- */}
      <section className="card" id="rules">
        <div className="card__head">
          <h2>Rule sources</h2>
          <span className="muted">Rule versions in force at the run&apos;s book time, {formatTime(run.as_of)}</span>
        </div>
        <div className="grid-2">
          <RulesPanel detail={kalshi_market} />
          <RulesPanel detail={polymarket_market} />
        </div>
      </section>

      {/* ---- verdict ------------------------------------------------------------------- */}
      <section className="card" id="verdict">
        <div className="card__head">
          <h2>Match verdict</h2>
          <span className="muted">Whether the two rule texts settle the same way in every case</span>
        </div>
        {verdict ? (
          <>
            <Meta
              items={[
                { label: "Conclusion", value: <VerdictBadge verdict={verdict.verdict.verdict} source={verdict.verdict.source} /> },
                { label: "Source", value: `${VERDICT_SOURCE_LABEL[verdict.verdict.source]} (${verdict.verdict.source})` },
                { label: "Decided by", value: verdict.verdict.decided_by },
                { label: "Model", value: verdict.verdict.model ?? "None (manual verdict)" },
                { label: "Decided at", value: formatTime(verdict.verdict.decided_at) },
                { label: "Review policy", value: <code>{verdict.verdict.policy_version}</code> },
                {
                  label: "Rule versions judged",
                  value: (
                    <span className="mono">
                      Kalshi {verdict.verdict.kalshi_rule_hash.slice(0, 12)}… · Polymarket {verdict.verdict.polymarket_rule_hash.slice(0, 12)}…
                    </span>
                  ),
                },
                {
                  label: "Reason codes",
                  value: (
                    <span className="chips">
                      {verdict.verdict.reason_codes.map((code) => (
                        <code key={code}>{code}</code>
                      ))}
                    </span>
                  ),
                },
                { label: "Counterexample", value: verdict.verdict.counterexample ?? "None" },
                {
                  label: "Unresolved fields",
                  value: verdict.verdict.unresolved_fields.length > 0 ? verdict.verdict.unresolved_fields.join(", ") : "None",
                },
              ]}
            />
            {verdict.verdict.notes && <p className="note-text">{verdict.verdict.notes}</p>}

            <h3>Citations</h3>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>Venue</th>
                    <th>Location</th>
                    <th>Rule text</th>
                  </tr>
                </thead>
                <tbody>
                  {verdict.verdict.evidence.map((citation, index) => (
                    <tr key={index}>
                      <td className="nowrap">{VENUE_LABEL[citation.venue]}</td>
                      <td className="nowrap">{citation.locator}</td>
                      <td className="quote">“{citation.quote}”</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : (
          <p className="muted">
            This evaluation did not read a verdict: only a direction with a positive gross spread looks one up, and this evaluation {stoppedText}.
          </p>
        )}
      </section>

      {/* ---- stages -------------------------------------------------------------------- */}
      <section className="card" id="stages">
        <div className="card__head">
          <h2>Evaluation stages</h2>
          <span className="muted">Gates run in order; the first one that fails stops the evaluation</span>
        </div>
        <ol className="stages">
          {details.stages.map((stage, index) => (
            <StageItem key={stage.stage} stage={stage} index={index + 1} />
          ))}
        </ol>
      </section>

      {/* ---- assumptions and traceability ---------------------------------------------- */}
      <section className="card" id="trace">
        <div className="card__head">
          <h2>Assumptions and traceability</h2>
          <span className="muted">The result holds only under these assumptions and for these inputs</span>
        </div>
        <div className="grid-2">
          <div>
            <h3>Calculation assumptions</h3>
            {details.assumptions.length > 0 ? (
              <ul className="plain-list">
                {details.assumptions.map((assumption) => (
                  <li key={assumption}>{assumption}</li>
                ))}
              </ul>
            ) : (
              <p className="muted">This run records no further assumptions.</p>
            )}
            <h3>Fee model</h3>
            <ul className="plain-list">
              {[details.kalshi_leg, details.polymarket_leg].map((leg) => (
                <li key={leg.venue}>
                  <strong>{VENUE_LABEL[leg.venue]}</strong>:{" "}
                  {leg.fee_schedule ? (
                    <>
                      <code>{leg.fee_schedule.model}</code>, {formatPrice(leg.fee_schedule.rate)} per contract (version{" "}
                      <code>{leg.fee_schedule.version}</code>).{leg.fee_schedule.note ? ` ${leg.fee_schedule.note}` : ""}
                    </>
                  ) : (
                    "fee schedule unknown"
                  )}
                </li>
              ))}
            </ul>
          </div>
          <div>
            <h3>Identifiers</h3>
            <Meta
              items={[
                { label: "Run (run_id)", value: <code>{run.id}</code> },
                { label: "Evaluation (id)", value: <code>{evaluation.id}</code> },
                { label: "Pair (pair_id)", value: <code>{evaluation.pair_id}</code> },
                { label: "Verdict (verdict_id)", value: evaluation.verdict_id ? <code>{evaluation.verdict_id}</code> : "Not read" },
                { label: "Method", value: <code>{result.method}</code> },
                { label: "Pricing version", value: <code>{run.config.pricing_version ?? EMPTY}</code> },
                { label: "Input revision", value: <code className="wrap">{run.input_revision}</code> },
                { label: "Evaluation written at", value: formatTime(evaluation.created_at) },
              ]}
            />
          </div>
        </div>
      </section>
    </div>
  );
}

function LegFills({ leg }: { leg: LegDetail }) {
  return (
    <div className="panel">
      <div className="panel__head">
        <h3>
          {VENUE_LABEL[leg.venue]} · buy {leg.outcome}
        </h3>
        {leg.fee_schedule && (
          <span className="muted">
            Fee: {formatPrice(leg.fee_schedule.rate)} per contract ({leg.fee_schedule.version})
          </span>
        )}
      </div>
      <div className="table-wrap">
        <table className="table table--tight">
          <thead>
            <tr>
              <th>Level</th>
              <th className="right">Ask</th>
              <th className="right">Size at level</th>
              <th className="right">Bought</th>
              <th className="right">Cost</th>
              <th className="right">Fee</th>
            </tr>
          </thead>
          <tbody>
            {leg.fills.map((fill) => (
              <tr key={fill.level}>
                <td>Level {fill.level}</td>
                <td className="right num">{formatPrice(fill.price)}</td>
                <td className="right num">{formatQty(fill.available)}</td>
                <td className="right num">{formatQty(fill.qty)}</td>
                <td className="right num">{formatMoney(fill.cost)}</td>
                <td className="right num">{formatMoney(fill.fee)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <td colSpan={3}>Total</td>
              <td className="right num">{formatQty(leg.qty)}</td>
              <td className="right num">{formatMoney(leg.cost)}</td>
              <td className="right num">{formatMoney(leg.fee)}</td>
            </tr>
          </tfoot>
        </table>
      </div>
    </div>
  );
}

function BookPanel({ book, leg, idField }: { book: OrderBookSnapshot | null; leg: LegDetail; idField: string }) {
  if (book === null) {
    return (
      <div className="panel">
        <div className="panel__head">
          <h3>
            {VENUE_LABEL[leg.venue]} · {leg.outcome} book
          </h3>
        </div>
        <p className="muted">
          This run has no snapshot of this book (<span data-field={idField}>{EMPTY}</span>); the direction is recorded as insufficient data.
        </p>
      </div>
    );
  }

  const taken = new Map(leg.fills.map((fill) => [fill.level, fill.qty]));
  return (
    <div className="panel">
      <div className="panel__head">
        <h3>
          {VENUE_LABEL[book.venue]} · {book.outcome} book
        </h3>
        <OriginBadge origin={book.data_origin} />
      </div>
      <Meta
        items={[
          {
            label: "Snapshot ID",
            value: (
              <code className="wrap" data-field={idField}>
                {book.snapshot_id}
              </code>
            ),
          },
          { label: "Captured at", value: formatTime(book.captured_at) },
          { label: "Venue timestamp", value: book.source_ts ? formatTime(book.source_ts) : "Not provided by the venue" },
          { label: "Tick size / min order", value: `${formatPrice(book.tick_size)} / ${formatQty(book.min_size)}` },
          { label: "Quote currency", value: book.quote_currency },
        ]}
      />
      <div className="ladders">
        <div>
          <h4>Asks (prices to buy {book.outcome})</h4>
          <table className="table table--tight">
            <thead>
              <tr>
                <th>Level</th>
                <th className="right">Price</th>
                <th className="right">Size</th>
                <th className="right">Bought</th>
              </tr>
            </thead>
            <tbody>
              {book.asks.length === 0 && (
                <tr>
                  <td colSpan={4} className="muted">
                    No asks
                  </td>
                </tr>
              )}
              {book.asks.map((level, index) => {
                const qty = taken.get(index + 1);
                return (
                  <tr key={level.price} className={qty !== undefined ? "is-taken" : undefined}>
                    <td>Level {index + 1}</td>
                    <td className="right num">{formatPrice(level.price)}</td>
                    <td className="right num">{formatQty(level.size)}</td>
                    <td className="right num">{qty !== undefined ? formatQty(qty) : ""}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <div>
          <h4>Bids</h4>
          <table className="table table--tight">
            <thead>
              <tr>
                <th>Level</th>
                <th className="right">Price</th>
                <th className="right">Size</th>
              </tr>
            </thead>
            <tbody>
              {book.bids.length === 0 && (
                <tr>
                  <td colSpan={3} className="muted">
                    No bids
                  </td>
                </tr>
              )}
              {book.bids.map((level, index) => (
                <tr key={level.price}>
                  <td>Level {index + 1}</td>
                  <td className="right num">{formatPrice(level.price)}</td>
                  <td className="right num">{formatQty(level.size)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}

function RulesPanel({ detail }: { detail: MarketDetail }) {
  const market = detail.market;
  const rules = market.rules;
  return (
    <div className="panel">
      <div className="panel__head">
        <h3>{VENUE_LABEL[market.venue]}</h3>
        <OriginBadge origin={rules.data_origin} />
      </div>
      <p className="market-title">{market.title}</p>
      <Meta
        items={[
          { label: "Venue contract ID", value: <code className="wrap">{market.external_id}</code> },
          { label: "Event / series", value: market.event_ref ? <code className="wrap">{market.event_ref}</code> : EMPTY },
          { label: "Status · quote", value: `${market.status} · ${market.quote_currency}, pays ${formatQty(market.payout_per_contract)} per contract` },
          { label: "Trading closes", value: formatTime(market.close_at) },
          { label: "Observed at", value: formatTime(market.observation_at) },
          { label: "Expected payout", value: formatTime(market.expected_payout_at) },
          {
            label: "Outcome mapping",
            value: (
              <span className="mono">
                YES → {market.outcome_tokens.YES} · NO → {market.outcome_tokens.NO}
              </span>
            ),
          },
        ]}
      />
      <h4>Rule text</h4>
      <div className="rules-text">{rules.raw_rules}</div>
      <Meta
        items={[
          { label: "Resolution source", value: rules.resolution_source ? <Linkified text={rules.resolution_source} /> : EMPTY },
          {
            label: "Rule text from",
            value:
              rules.source_links.length > 0 ? (
                <span className="mono">
                  {rules.source_links.join(", ")}
                  {rules.data_origin === "SYNTHETIC" ? " (sample file, not a venue page)" : ""}
                </span>
              ) : (
                EMPTY
              ),
          },
          { label: "Rule version (SHA-256)", value: <code className="wrap">{rules.rule_hash}</code> },
          { label: "Rules captured at", value: formatTime(rules.captured_at) },
        ]}
      />
    </div>
  );
}

function StageItem({ stage, index }: { stage: StageResult; index: number }) {
  return (
    <li className={`stage stage--${stage.outcome.toLowerCase()}`}>
      <span className="stage__index">{index}</span>
      <span className="stage__body">
        <span className="stage__name">{STAGE_LABEL[stage.stage]}</span>
        <Badge tone={STAGE_OUTCOME_TONE[stage.outcome]}>{STAGE_OUTCOME_LABEL[stage.outcome]}</Badge>
        {stage.note && <span className="stage__note mono">{stage.note}</span>}
      </span>
    </li>
  );
}
