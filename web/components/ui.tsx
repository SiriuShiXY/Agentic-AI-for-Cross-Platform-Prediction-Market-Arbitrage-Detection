// Small presentational pieces shared by the pages.
//
// Every displayed result carries a `data-field` attribute (plus `data-value` when the visible
// text is a label rather than the stored value). `python -m arbscan verify` reads those from the
// rendered HTML and compares them with the API and the database, so keep them on anything that
// shows a stored value.

import type { ReactNode } from "react";

import {
  DIRECTION_LEGS,
  MODE_LABEL,
  ORIGIN_LABEL,
  STATUS_LABEL,
  STATUS_TONE,
  VERDICT_LABEL,
  VERDICT_SOURCE_LABEL,
  formatDecimal,
  roundDecimal,
  type Tone,
} from "@/lib/format";
import type { DataOrigin, Direction, EvaluationStatus, RunMode, Verdict, VerdictSource } from "@/lib/types";

export function Badge({ tone = "neutral", children, title }: { tone?: Tone | "synthetic" | "manual"; children: ReactNode; title?: string }) {
  return (
    <span className={`badge badge--${tone}`} title={title}>
      {children}
    </span>
  );
}

export function OriginBadge({ origin }: { origin: DataOrigin }) {
  return origin === "SYNTHETIC" ? (
    <Badge tone="synthetic" title="Hand-built sample data; not real data from either venue">
      {ORIGIN_LABEL[origin]}
    </Badge>
  ) : (
    <Badge tone="info" title="Read from a venue API">
      {ORIGIN_LABEL[origin]}
    </Badge>
  );
}

export function ModeBadge({ mode }: { mode: RunMode }) {
  return <Badge tone="neutral">{MODE_LABEL[mode]}</Badge>;
}

export function StatusBadge({ status }: { status: EvaluationStatus }) {
  return (
    <span className={`badge badge--${STATUS_TONE[status]}`} data-field="status" data-value={status}>
      {STATUS_LABEL[status]}
    </span>
  );
}

export function VerdictBadge({ verdict, source }: { verdict: Verdict; source: VerdictSource }) {
  const tone = verdict === "EQUIVALENT" ? "good" : verdict === "NON_EQUIVALENT" ? "bad" : "warn";
  return (
    <span className="badge-row">
      <Badge tone={tone}>{VERDICT_LABEL[verdict]}</Badge>
      <Badge
        tone={source === "MANUAL" ? "manual" : "info"}
        title={source === "MANUAL" ? "Written by a person; not output of the agent" : "Produced by the Langflow agent"}
      >
        {VERDICT_SOURCE_LABEL[source]} verdict
      </Badge>
    </span>
  );
}

/** The two legs of a direction. `stacked` puts one leg per line (table cells). */
export function DirectionText({ direction, stacked = false }: { direction: Direction; stacked?: boolean }) {
  const legs = DIRECTION_LEGS[direction];
  return (
    <span className={stacked ? "direction direction--stacked" : "direction"} data-field="direction" data-value={direction}>
      <span>Buy Kalshi {legs.kalshi}</span>
      {stacked ? null : " + "}
      <span>Buy Polymarket {legs.polymarket}</span>
    </span>
  );
}

/** Text with any http(s) URL in it turned into a link. */
export function Linkified({ text }: { text: string }) {
  const parts = text.split(/(https?:\/\/[^\s)]+)/g);
  return (
    <>
      {parts.map((part, index) =>
        index % 2 === 1 ? (
          <a key={index} href={part} target="_blank" rel="noreferrer noopener">
            {part}
          </a>
        ) : (
          part
        ),
      )}
    </>
  );
}

/**
 * A stored decimal, shown as text. `signed` colours it by sign (used for spreads and profit).
 * `round` shortens it to that many places and is only for estimates; stored results stay exact.
 */
export function Amount({
  field,
  value,
  decimals = 2,
  signed = false,
  round,
  className = "",
}: {
  field?: string;
  value: string | null | undefined;
  decimals?: number;
  signed?: boolean;
  round?: number;
  className?: string;
}) {
  const shown = value == null || round === undefined ? value : roundDecimal(value, round);
  const sign = !signed || shown == null ? "" : shown.startsWith("-") ? " num--neg" : /[1-9]/.test(shown) ? " num--pos" : "";
  return (
    <span className={`num${sign} ${className}`.trim()} data-field={field}>
      {formatDecimal(shown, decimals)}
    </span>
  );
}

export function SyntheticNotice({ children }: { children: ReactNode }) {
  return (
    <div className="notice notice--synthetic" role="note">
      <strong>Synthetic sample</strong>
      <span>{children}</span>
    </div>
  );
}

export function Meta({ items }: { items: Array<{ label: string; value: ReactNode }> }) {
  return (
    <dl className="meta">
      {items.map((item) => (
        <div key={item.label} className="meta__row">
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}
