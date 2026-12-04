"use client";

// What the notional would have earned at the two best prices, both directions over time, against the zero line.
//
// Numbers are parsed here only to place marks on the plot. Every value shown as text is the
// stored decimal string, and the same values are listed in the table under the chart.

import { useId, useMemo, useState, type KeyboardEvent, type PointerEvent } from "react";

import { DIRECTION_LEGS, EMPTY, formatDecimal, roundDecimal } from "@/lib/format";
import type { Direction, HistorySeriesPoint } from "@/lib/types";

const WIDTH = 960;
const HEIGHT = 300;
const MARGIN = { top: 26, right: 44, bottom: 30, left: 52 };
const PLOT_W = WIDTH - MARGIN.left - MARGIN.right;
const PLOT_H = HEIGHT - MARGIN.top - MARGIN.bottom;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

const SERIES: Array<{ direction: Direction; field: "net_yes_no" | "net_no_yes"; color: string }> = [
  { direction: "KALSHI_YES_POLYMARKET_NO", field: "net_yes_no", color: "var(--series-1)" },
  { direction: "KALSHI_NO_POLYMARKET_YES", field: "net_no_yes", color: "var(--series-2)" },
];

const pad = (value: number) => String(value).padStart(2, "0");
const dayLabel = (ms: number) => {
  const date = new Date(ms);
  return `${MONTHS[date.getUTCMonth()]} ${date.getUTCDate()}`;
};
const clockLabel = (ms: number) => {
  const date = new Date(ms);
  return `${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())}`;
};
/** An estimate, so two places: "+1.84", "-6.20", "0.00". */
const signed = (value: string | null) => {
  if (value === null) return EMPTY;
  const rounded = roundDecimal(value, 2);
  return `${rounded.startsWith("-") || !/[1-9]/.test(rounded) ? "" : "+"}${formatDecimal(rounded, 2)}`;
};

/** A step of 1, 2 or 5 times a power of ten that gives about `count` ticks over `span`. */
function niceStep(span: number, count: number): number {
  const raw = span / count;
  const magnitude = 10 ** Math.floor(Math.log10(raw));
  const unit = raw / magnitude;
  return (unit <= 1 ? 1 : unit <= 2 ? 2 : unit <= 5 ? 5 : 10) * magnitude;
}

function timeTicks(start: number, end: number): Array<{ at: number; label: string }> {
  const hours = (end - start) / 3_600_000;
  const stepHours = hours <= 30 ? 4 : hours <= 24 * 4 ? 24 : hours <= 24 * 12 ? 48 : 24 * 5;
  const step = stepHours * 3_600_000;
  const ticks = [];
  for (let at = Math.ceil(start / step) * step; at <= end; at += step) {
    const midnight = new Date(at).getUTCHours() === 0;
    ticks.push({ at, label: stepHours < 24 && !midnight ? clockLabel(at) : dayLabel(at) });
  }
  return ticks;
}

export function HistoryChart({
  series,
  windowStart,
  windowEnd,
  notional,
}: {
  series: HistorySeriesPoint[];
  windowStart: string;
  windowEnd: string;
  notional: string;
}) {
  const clipId = useId();
  const [active, setActive] = useState<number | null>(null);

  const model = useMemo(() => {
    const start = Date.parse(windowStart);
    const end = Date.parse(windowEnd);
    const points = series.map((point) => ({
      at: Date.parse(point.at),
      until: Date.parse(point.at) + point.seconds * 1000,
      values: SERIES.map((entry) => (point[entry.field] === null ? null : Number(point[entry.field]))),
      texts: SERIES.map((entry) => point[entry.field]),
    }));
    const numbers = points.flatMap((point) => point.values.filter((value): value is number => value !== null));
    const highest = Math.max(0.5, ...numbers);
    const lowest = Math.min(0, ...numbers);
    // Far-negative stretches would flatten everything near zero, where the story is: the plot stops at a floor.
    const floor = Math.max(lowest, -Math.max(4 * highest, 3));
    const step = niceStep(highest - floor, 5);
    const top = Math.ceil(highest / step) * step;
    const bottom = Math.floor(floor / step) * step;
    const x = (ms: number) => MARGIN.left + ((ms - start) / (end - start)) * PLOT_W;
    const y = (value: number) => MARGIN.top + ((top - Math.max(value, bottom)) / (top - bottom)) * PLOT_H;
    const ticks = [];
    for (let value = bottom; value <= top + step / 2; value += step) ticks.push(Math.round(value / step) * step);

    const binMs = points.length > 0 ? points[0].until - points[0].at : 0;
    const paths = SERIES.map((_, index) => {
      let line = "";
      let area = "";
      let run: Array<[number, number]> = [];
      const flush = () => {
        if (run.length === 0) return;
        line += run.map(([px, py], i) => `${i === 0 ? "M" : "L"}${px.toFixed(1)},${py.toFixed(1)}`).join("");
        area += `M${run[0][0].toFixed(1)},${y(0).toFixed(1)}${run.map(([px, py]) => `L${px.toFixed(1)},${py.toFixed(1)}`).join("")}L${run[run.length - 1][0].toFixed(1)},${y(0).toFixed(1)}Z`;
        run = [];
      };
      let previous: number | null = null;
      for (const point of points) {
        const value = point.values[index];
        // A missing value or a hole in the data breaks the line instead of being bridged.
        if (value === null || (previous !== null && point.at - previous > 1.5 * binMs)) flush();
        if (value !== null) {
          run.push([x((point.at + point.until) / 2), y(value)]);
          previous = point.at;
        }
      }
      flush();
      const last = [...points].reverse().find((point) => point.values[index] !== null);
      return { line, area, end: last ? { x: x((last.at + last.until) / 2), y: y(last.values[index] as number) } : null };
    });
    const ends = paths.map((path) => path.end);
    const labelEnds = ends.every((entry) => entry !== null) && Math.abs((ends[0]?.y ?? 0) - (ends[1]?.y ?? 0)) >= 14;
    return { start, end, points, x, y, ticks, top, bottom, paths, labelEnds, clipped: lowest < bottom, binMs };
  }, [series, windowStart, windowEnd]);

  if (model.points.length === 0) {
    return <p className="muted">No price history is stored for this window yet.</p>;
  }

  const current = active === null ? null : model.points[active];
  const currentX = current ? model.x((current.at + current.until) / 2) : 0;

  function nearest(event: PointerEvent<SVGRectElement>) {
    const box = event.currentTarget.getBoundingClientRect();
    const ms = model.start + ((event.clientX - box.left) / box.width) * (model.end - model.start);
    let best = 0;
    for (let index = 1; index < model.points.length; index += 1) {
      const candidate = model.points[index];
      const chosen = model.points[best];
      if (Math.abs((candidate.at + candidate.until) / 2 - ms) < Math.abs((chosen.at + chosen.until) / 2 - ms)) best = index;
    }
    setActive(best);
  }

  function onKey(event: KeyboardEvent<SVGSVGElement>) {
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      event.preventDefault();
      const from = active ?? model.points.length - 1;
      setActive(Math.min(model.points.length - 1, Math.max(0, from + (event.key === "ArrowRight" ? 1 : -1))));
    } else if (event.key === "Escape") {
      setActive(null);
    }
  }

  return (
    <figure className="chart">
      <ul className="chart__legend" aria-label="Series">
        {SERIES.map((entry) => (
          <li key={entry.direction}>
            <span className="chart__key" style={{ background: entry.color }} aria-hidden="true" />
            <strong>Direction {DIRECTION_LEGS[entry.direction].letter}</strong>
            <span className="muted">
              buy Kalshi {DIRECTION_LEGS[entry.direction].kalshi} + Polymarket {DIRECTION_LEGS[entry.direction].polymarket}
            </span>
          </li>
        ))}
      </ul>

      <div className="chart__plot">
        <svg
          viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
          role="img"
          tabIndex={0}
          aria-label={`Net profit of ${notional} contracts at the best prices over time, both directions. Use the left and right arrow keys to read values; the same values are in the table below.`}
          onKeyDown={onKey}
          onFocus={() => setActive((value) => value ?? model.points.length - 1)}
          onBlur={() => setActive(null)}
        >
          <defs>
            <clipPath id={clipId}>
              <rect x={MARGIN.left} y={MARGIN.top} width={PLOT_W} height={Math.max(0, model.y(0) - MARGIN.top)} />
            </clipPath>
          </defs>

          <text className="chart__tick" x={MARGIN.left - 44} y={12}>
            Net profit, $ per {notional} contracts
          </text>
          {model.ticks.map((tick) => (
            <g key={tick}>
              <line className={tick === 0 ? "chart__zero" : "chart__grid"} x1={MARGIN.left} x2={MARGIN.left + PLOT_W} y1={model.y(tick)} y2={model.y(tick)} />
              <text className="chart__tick" x={MARGIN.left - 8} y={model.y(tick)} dy="0.32em" textAnchor="end">
                {tick.toFixed(Math.abs(tick) < 1 && tick !== 0 ? 2 : Number.isInteger(tick) ? 0 : 1)}
              </text>
            </g>
          ))}
          {timeTicks(model.start, model.end).map((tick) => (
            <text key={tick.at} className="chart__tick" x={model.x(tick.at)} y={HEIGHT - 10} textAnchor="middle">
              {tick.label}
            </text>
          ))}

          {SERIES.map((entry, index) => (
            <g key={entry.direction}>
              {/* A wash where the estimate was above zero: that is where an arbitrage is claimed. */}
              <path d={model.paths[index].area} fill={entry.color} opacity={0.14} clipPath={`url(#${clipId})`} />
              <path d={model.paths[index].line} className="chart__line" stroke={entry.color} />
            </g>
          ))}
          {SERIES.map((entry, index) => {
            const end = model.paths[index].end;
            return end === null ? null : (
              <g key={entry.direction}>
                <circle className="chart__dot" cx={end.x} cy={end.y} r={4} fill={entry.color} />
                {model.labelEnds && (
                  <text className="chart__label" x={end.x + 9} y={end.y} dy="0.32em">
                    {DIRECTION_LEGS[entry.direction].letter}
                  </text>
                )}
              </g>
            );
          })}

          {current && (
            <g aria-hidden="true">
              <line className="chart__crosshair" x1={currentX} x2={currentX} y1={MARGIN.top} y2={MARGIN.top + PLOT_H} />
              {SERIES.map((entry, index) =>
                current.values[index] === null ? null : (
                  <circle key={entry.direction} className="chart__dot" cx={currentX} cy={model.y(current.values[index] as number)} r={4} fill={entry.color} />
                ),
              )}
            </g>
          )}
          <rect
            x={MARGIN.left}
            y={MARGIN.top}
            width={PLOT_W}
            height={PLOT_H}
            fill="transparent"
            onPointerMove={nearest}
            onPointerDown={nearest}
            onPointerLeave={() => setActive(null)}
          />
        </svg>

        {current && (
          <div className={`chart__tooltip${currentX > WIDTH / 2 ? " chart__tooltip--left" : ""}`} style={{ left: `${(currentX / WIDTH) * 100}%` }} role="status">
            <span className="chart__when">
              {dayLabel(current.at)} {clockLabel(current.at)}–{clockLabel(current.until)} UTC
            </span>
            {SERIES.map((entry, index) => (
              <span key={entry.direction} className="chart__row">
                <span className="chart__key" style={{ background: entry.color }} aria-hidden="true" />
                <strong>{signed(current.texts[index])}</strong>
                <span className="muted">Direction {DIRECTION_LEGS[entry.direction].letter}</span>
              </span>
            ))}
          </div>
        )}
      </div>

      <figcaption className="footnote">
        What {notional} contracts would have earned at the two best prices after both venues&apos; taker fees, in dollars: the best value in each stretch of{" "}
        {Math.round(model.binMs / 60000)} minutes. Above the zero line the two best prices added up to less than the payout by more than the fees; how
        much of that could really be bought is in the table below.
        {model.clipped ? ` Values below ${model.bottom} are cut off at the bottom edge.` : ""} Times are UTC.
      </figcaption>

      <details className="chart__table">
        <summary>Show these values as a table</summary>
        <div className="table-wrap">
          <table className="table table--tight">
            <thead>
              <tr>
                <th>From (UTC)</th>
                <th>To</th>
                {SERIES.map((entry) => (
                  <th key={entry.direction} className="right">
                    Direction {DIRECTION_LEGS[entry.direction].letter}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {model.points.map((point) => (
                <tr key={point.at}>
                  <td className="nowrap">
                    {dayLabel(point.at)} {clockLabel(point.at)}
                  </td>
                  <td className="nowrap">{clockLabel(point.until)}</td>
                  {point.texts.map((text, index) => (
                    <td key={SERIES[index].direction} className="right num">
                      {signed(text)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  );
}
