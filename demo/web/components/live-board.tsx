"use client";

// The Live page's moving parts.
//
// Polymarket's books come over its public WebSocket straight into the browser, every change as it
// happens. Kalshi's stream needs an API key, which stays on the server: the API holds that
// connection and this page reads its books through this app (app/live/books) four times a second.
// Without a key the API reads Kalshi's public REST books instead, and the page asks once a second.
// Nothing is stored and nothing here is the scanner's result: the page shows
// what the venues show, and the fees beside it are a per-contract estimate at the best prices.
//
// On both venues an offer of NO at q is a bid for YES at 1 - q, so a venue's YES book is its
// whole book. Buying Kalshi YES and Polymarket NO pays when Polymarket's YES bid is above
// Kalshi's YES ask; the other direction pays when Kalshi's YES bid is above Polymarket's YES ask.
//
// Prices are held as whole ten-thousandths ("pips"), so their sums and differences are exact.

import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";

import type { KalshiBooks, LivePair } from "@/lib/types";

const PIP = 10_000;
const POLYMARKET_STREAM = "wss://ws-subscriptions-clob.polymarket.com/ws/market";
const KALSHI_EVERY_MS = 1000; // while the API reads Kalshi over REST
const KALSHI_STREAM_EVERY_MS = 250; // while the API holds Kalshi's WebSocket
const KALSHI_DEPTH = 12; // levels per side the API sends; a full list may be cut off at its far end
const RENDER_EVERY_MS = 120;
const LADDER_DEPTH = 8;
const BOOK_KEPT = 14;
const TAPE_ROWS = 60;
const RATE_WINDOW_MS = 5000;

type Venue = "KALSHI" | "POLYMARKET";
type Side = "bid" | "ask";

interface Level {
  pip: number;
  size: number;
}

/** One venue's YES book, best price first on each side. */
interface Book {
  bids: Level[];
  asks: Level[];
  at: number;
}

interface TapeEvent {
  id: number;
  at: number;
  venue: Venue;
  pairId: string;
  side: Side;
  pip: number;
  size: number; // what rests at the price now
  delta: number; // how much that changed
}

interface Feeds {
  polymarket: "connecting" | "streaming" | "reconnecting";
  kalshi: "waiting" | "reading" | "failing";
  kalshiMs: number | null;
  kalshiSource: "websocket" | "rest" | null;
  kalshiNote: string | null;
  events: number;
}

interface Store {
  kalshi: Map<string, Book>; // by pair id
  polymarket: Map<string, Book>; // by pair id
  working: Map<string, { bids: Map<number, number>; asks: Map<number, number> }>; // Polymarket's book by token, while it is updated
  tape: TapeEvent[];
  stamps: number[];
  nextId: number;
  dirty: boolean;
  feeds: Feeds;
}

const toPip = (text: string) => Math.round(Number(text) * PIP);
const price = (pip: number) => (pip / PIP).toFixed(3);
const signed = (value: number, places: number) => `${value > 0 ? "+" : value < 0 ? "−" : ""}${Math.abs(value).toFixed(places)}`;

function compact(size: number): string {
  if (size >= 1e6) return `${(size / 1e6).toFixed(size >= 1e7 ? 1 : 2)}M`;
  if (size >= 1e4) return `${(size / 1e3).toFixed(1)}K`;
  if (size >= 1e3) return `${(size / 1e3).toFixed(2)}K`;
  return size >= 100 || Number.isInteger(size) ? size.toFixed(0) : size.toFixed(1);
}

function clock(at: number): string {
  return new Date(at).toISOString().slice(11, 23);
}

/** "KXFEDDECISION-26DEC-H25" -> "26DEC-H25": the short name a row and the tape use. */
const symbol = (pair: LivePair) => pair.kalshi_ticker.split("-").slice(1).join("-") || pair.kalshi_ticker;

/** Taker fee per contract at a price, from the rate the scanner stores for the market; null when it stores none. */
function fee(model: string | null, rate: string | null, pip: number): number | null {
  if (rate === null) return null;
  const x = pip / PIP;
  return model === "PER_CONTRACT" ? Number(rate) : Number(rate) * x * (1 - x);
}


interface LiveProfit {
  direction: "A" | "B";
  qty: number;
  netProfit: number;
}

/** Estimate profit-maximising size from the available live book depth. */
function profitMax(
  pair: LivePair,
  kalshi: Book,
  polymarket: Book,
  direction: "A" | "B",
): LiveProfit {
  const complement = (levels: Level[]) =>
    levels.map((level) => ({
      pip: PIP - level.pip,
      size: level.size,
    }));

  const kAsks = direction === "A"
    ? kalshi.asks
    : complement(kalshi.bids);

  const pAsks = direction === "A"
    ? complement(polymarket.bids)
    : polymarket.asks;

  let kIndex = 0;
  let pIndex = 0;
  let kLeft = kAsks[0]?.size ?? 0;
  let pLeft = pAsks[0]?.size ?? 0;

  let qty = 0;
  let netProfit = 0;

  while (
    kIndex < kAsks.length &&
    pIndex < pAsks.length
  ) {
    const kLevel = kAsks[kIndex];
    const pLevel = pAsks[pIndex];

    const kFee = fee(
      pair.kalshi_fee_model,
      pair.kalshi_fee_rate,
      kLevel.pip,
    );

    const pFee = fee(
      pair.polymarket_fee_model,
      pair.polymarket_fee_rate,
      pLevel.pip,
    );

    if (kFee === null || pFee === null) break;

    const unitNet =
      (PIP - kLevel.pip - pLevel.pip) / PIP
      - kFee - pFee;

    if (!Number.isFinite(unitNet) || unitNet <= 1e-12) break;

    const take = Math.min(kLeft, pLeft);

    if (!Number.isFinite(take) || take <= 0) break;

    qty += take;
    netProfit += take * unitNet;

    kLeft -= take;
    pLeft -= take;

    if (kLeft <= 1e-9) {
      kIndex += 1;
      kLeft = kAsks[kIndex]?.size ?? 0;
    }

    if (pLeft <= 1e-9) {
      pIndex += 1;
      pLeft = pAsks[pIndex]?.size ?? 0;
    }
  }

  return { direction, qty, netProfit };
}

/** Only calculate directions whose existing Cross is filled green. */
function liveProfitOf(
  pair: LivePair,
  quote: Quote,
  kalshi: Book | undefined,
  polymarket: Book | undefined,
): LiveProfit[] {
  if (!kalshi || !polymarket) return [];

  const results: LiveProfit[] = [];

  if (quote.netA !== null && quote.netA > 0) {
    results.push(profitMax(pair, kalshi, polymarket, "A"));
  }

  if (quote.netB !== null && quote.netB > 0) {
    results.push(profitMax(pair, kalshi, polymarket, "B"));
  }

  return results;
}

/** The levels that differ between two readings of one side, inside the price range both readings cover. */
function sideChanges(before: Level[], after: Level[], side: Side): Array<{ pip: number; size: number; delta: number }> {
  const far = side === "bid" ? -Infinity : Infinity;
  const edge = (levels: Level[]) => (levels.length >= KALSHI_DEPTH ? levels[levels.length - 1].pip : far);
  const limit = side === "bid" ? Math.max(edge(before), edge(after)) : Math.min(edge(before), edge(after));
  const inside = (pip: number) => (side === "bid" ? pip >= limit : pip <= limit);
  const was = new Map(before.map((level) => [level.pip, level.size]));
  const now = new Map(after.map((level) => [level.pip, level.size]));
  const changed: Array<{ pip: number; size: number; delta: number }> = [];
  for (const pip of new Set([...was.keys(), ...now.keys()])) {
    const size = now.get(pip) ?? 0;
    const delta = size - (was.get(pip) ?? 0);
    if (inside(pip) && Math.abs(delta) > 1e-9) changed.push({ pip, size, delta });
  }
  return changed;
}

interface Quote {
  kalshiBid: Level | null;
  kalshiAsk: Level | null;
  polymarketBid: Level | null;
  polymarketAsk: Level | null;
  a: number | null; // pips: Polymarket YES bid - Kalshi YES ask
  b: number | null; // pips: Kalshi YES bid - Polymarket YES ask
  feesA: number | null;
  feesB: number | null;
  netA: number | null;
  netB: number | null;
}

function quoteOf(pair: LivePair, kalshi: Book | undefined, polymarket: Book | undefined): Quote {
  const kalshiBid = kalshi?.bids[0] ?? null;
  const kalshiAsk = kalshi?.asks[0] ?? null;
  const polymarketBid = polymarket?.bids[0] ?? null;
  const polymarketAsk = polymarket?.asks[0] ?? null;
  const a = polymarketBid && kalshiAsk ? polymarketBid.pip - kalshiAsk.pip : null;
  const b = kalshiBid && polymarketAsk ? kalshiBid.pip - polymarketAsk.pip : null;
  const both = (kalshiLeg: Level | null, polymarketLeg: Level | null) => {
    if (!kalshiLeg || !polymarketLeg) return null;
    const kalshiFee = fee(pair.kalshi_fee_model, pair.kalshi_fee_rate, kalshiLeg.pip);
    const polymarketFee = fee(pair.polymarket_fee_model, pair.polymarket_fee_rate, polymarketLeg.pip);
    return kalshiFee === null || polymarketFee === null ? null : kalshiFee + polymarketFee;
  };
  const feesA = both(kalshiAsk, polymarketBid);
  const feesB = both(kalshiBid, polymarketAsk);
  return {
    kalshiBid,
    kalshiAsk,
    polymarketBid,
    polymarketAsk,
    a,
    b,
    feesA,
    feesB,
    netA: a !== null && feesA !== null ? a / PIP - feesA : null,
    netB: b !== null && feesB !== null ? b / PIP - feesB : null,
  };
}

// --------------------------------------------------------------------------------------------
// Pieces
// --------------------------------------------------------------------------------------------

/** A figure that lights up when it changes: green when it rose, red when it fell. */
function Tick({ value, children, className = "" }: { value: number | null; children: ReactNode; className?: string }) {
  const previous = useRef(value);
  const [flash, setFlash] = useState<{ count: number; direction: "up" | "down" } | null>(null);

  useEffect(() => {
    const before = previous.current;
    previous.current = value;
    if (before !== null && value !== null && value !== before) {
      setFlash((current) => ({ count: (current?.count ?? 0) + 1, direction: value > before ? "up" : "down" }));
    }
  }, [value]);

  // A new key restarts the animation even when two moves in a row go the same way.
  return (
    <span key={flash?.count ?? 0} className={`tick${flash ? ` tick--${flash.direction}` : ""} ${className}`.trim()}>
      {children}
    </span>
  );
}

function BestCell({ level, side }: { level: Level | null; side: Side }) {
  if (!level) return <span className="size">—</span>;
  return (
    <span className="best">
      <Tick value={level.pip} className={side}>
        {price(level.pip)}
      </Tick>
      <span className="size">{compact(level.size)}</span>
    </span>
  );
}

/** A cross before fees. Filled green only when it is still positive after the estimated fees of both legs. */
function Cross({ pips, net }: { pips: number | null; net: number | null }) {
  if (pips === null) return <span className="cross cross--neg">—</span>;
  const tone = net !== null && net > 0 ? "cross--pos" : pips > 0 ? "cross--thin" : "cross--neg";
  return (
    <Tick value={pips} className={`cross ${tone}`}>
      {signed(pips / PIP, 3)}
    </Tick>
  );
}

function LadderRow({ level, side, widest }: { level: Level; side: Side; widest: number }) {
  const previous = useRef(level.size);
  const [flashes, setFlashes] = useState(0);

  useEffect(() => {
    if (previous.current !== level.size) {
      previous.current = level.size;
      setFlashes((count) => count + 1);
    }
  }, [level.size]);

  // Sizes span several orders of magnitude, so the bar grows with the square root of the size.
  const width = widest > 0 ? Math.max(2, Math.round(100 * Math.sqrt(level.size / widest))) : 0;
  return (
    <div key={flashes} className={`ladder__row ladder__row--${side}${flashes ? " ladder__row--flash" : ""}`}>
      <span className="ladder__bar" style={{ width: `${width}%` }} />
      <span className="ladder__price">{price(level.pip)}</span>
      <span>{compact(level.size)}</span>
    </div>
  );
}

function Ladder({ title, venue, book, note }: { title: string; venue: Venue; book: Book | undefined; note: string }) {
  const asks = (book?.asks ?? []).slice(0, LADDER_DEPTH).reverse(); // the best ask sits next to the spread
  const bids = (book?.bids ?? []).slice(0, LADDER_DEPTH);
  const widest = Math.max(0, ...asks.map((level) => level.size), ...bids.map((level) => level.size));
  const bestBid = book?.bids[0];
  const bestAsk = book?.asks[0];
  return (
    <div className="ladder">
      <div className="ladder__head">
        <span className={`venue venue--${venue.toLowerCase()}`}>{title}</span>
        <span className="muted">{note}</span>
      </div>
      <div className="ladder__cols">
        <span>Price</span>
        <span>Size</span>
      </div>
      {!book && <div className="ladder__row ladder__row--empty">waiting for the first book</div>}
      {book && asks.length === 0 && <div className="ladder__row ladder__row--empty">no asks</div>}
      {asks.map((level) => (
        <LadderRow key={`a${level.pip}`} level={level} side="ask" widest={widest} />
      ))}
      <div className="ladder__mid">
        <span>
          spread <strong>{bestBid && bestAsk ? price(bestAsk.pip - bestBid.pip) : "—"}</strong>
        </span>
        <span>
          mid <strong>{bestBid && bestAsk ? ((bestAsk.pip + bestBid.pip) / 2 / PIP).toFixed(4) : "—"}</strong>
        </span>
      </div>
      {book && bids.length === 0 && <div className="ladder__row ladder__row--empty">no bids</div>}
      {bids.map((level) => (
        <LadderRow key={`b${level.pip}`} level={level} side="bid" widest={widest} />
      ))}
    </div>
  );
}

function CrossBox({ label, legs, pips, fees, net, profit }: { label: string; legs: string; pips: number | null; fees: number | null; net: number | null; profit?: LiveProfit }) {
  const pays = net !== null && net > 0;
  return (
    <div className={`crossbox${pays ? " crossbox--pos" : ""}`}>
      <div className="crossbox__label">{label}</div>
      <div className={`crossbox__value ${pips !== null && pips > 0 ? "bid" : ""}`}>
        <Tick value={pips}>{pips === null ? "—" : signed(pips / PIP, 3)}</Tick>
      </div>
      <div className="crossbox__note">{legs}</div>
      <div className="crossbox__note">
        fees ≈ {fees === null ? "unknown" : fees.toFixed(4)} · net ≈ <strong className={pays ? "bid" : ""}>{net === null ? "—" : signed(net, 4)}</strong> per contract
      </div>
      {pays && profit && (
        <div style={{
          borderTop: "1px solid rgba(0, 220, 150, 0.2)",
          marginTop: "10px",
          paddingTop: "10px",
          display: "grid",
          gridTemplateColumns: "1fr auto",
          gap: "6px 12px",
          fontSize: "12px",
        }}>
          <span className="muted">Max Executable Qty</span>
          <strong>
            <Tick value={profit.qty}>
              {profit.qty.toLocaleString("en-US", {
                maximumFractionDigits: 4,
              })}
            </Tick>
          </strong>
          <span className="muted">Theoretical Net Profit</span>
          <strong className="bid">
            <Tick value={profit.netProfit}>
              +${profit.netProfit.toFixed(4)}
            </Tick>
          </strong>
        </div>
      )}
    </div>
  );
}

// --------------------------------------------------------------------------------------------
// The board
// --------------------------------------------------------------------------------------------

export function LiveBoard({ pairs }: { pairs: LivePair[] }) {
  const store = useRef<Store>({
    kalshi: new Map(),
    polymarket: new Map(),
    working: new Map(),
    tape: [],
    stamps: [],
    nextId: 1,
    dirty: false,
    feeds: { polymarket: "connecting", kalshi: "waiting", kalshiMs: null, kalshiSource: null, kalshiNote: null, events: 0 },
  });
  const [, setVersion] = useState(0);
  const [selected, setSelected] = useState<string>(pairs[0].id);
  const chosen = useRef(false); // whether the reader, or the first pick below, has chosen a pair

  const byToken = useMemo(() => new Map(pairs.map((pair) => [pair.polymarket_yes_token, pair.id])), [pairs]);
  const byId = useMemo(() => new Map(pairs.map((pair) => [pair.id, pair])), [pairs]);

  // Changes arrive faster than a page should repaint: they are collected and painted in steps.
  useEffect(() => {
    const paint = setInterval(() => {
      if (store.current.dirty) {
        store.current.dirty = false;
        setVersion((version) => version + 1);
      }
    }, RENDER_EVERY_MS);
    const second = setInterval(() => {
      store.current.dirty = true; // the event rate falls by itself when nothing arrives
    }, 1000);
    return () => {
      clearInterval(paint);
      clearInterval(second);
    };
  }, []);

  // Polymarket: one socket for every pair's YES token.
  useEffect(() => {
    const state = store.current;
    let socket: WebSocket | null = null;
    let ping: ReturnType<typeof setInterval> | undefined;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let closed = false;
    let attempt = 0;

    const record = (event: Omit<TapeEvent, "id">) => {
      state.tape.unshift({ ...event, id: state.nextId++ });
      state.tape.length = Math.min(state.tape.length, TAPE_ROWS);
      state.stamps.push(Date.now());
      state.feeds.events += 1;
    };

    const rebuild = (token: string, at: number) => {
      const pairId = byToken.get(token);
      const working = state.working.get(token);
      if (!pairId || !working) return;
      const levels = (side: Map<number, number>, bestIsHighest: boolean) =>
        [...side]
          .map(([pip, size]) => ({ pip, size }))
          .sort((left, right) => (bestIsHighest ? right.pip - left.pip : left.pip - right.pip))
          .slice(0, BOOK_KEPT);
      state.polymarket.set(pairId, { bids: levels(working.bids, true), asks: levels(working.asks, false), at });
      state.dirty = true;
    };

    const handle = (text: string) => {
      if (text === "PONG") return;
      let data: unknown;
      try {
        data = JSON.parse(text);
      } catch {
        return;
      }
      for (const message of (Array.isArray(data) ? data : [data]) as Array<Record<string, unknown>>) {
        const at = Number(message.timestamp) || Date.now();
        if (message.event_type === "book" && typeof message.asset_id === "string" && byToken.has(message.asset_id)) {
          const side = (levels: unknown) => new Map(((levels as Array<{ price: string; size: string }>) ?? []).map((level) => [toPip(level.price), Number(level.size)]));
          state.working.set(message.asset_id, { bids: side(message.bids), asks: side(message.asks) });
          rebuild(message.asset_id, at);
        } else if (message.event_type === "price_change") {
          const touched = new Set<string>();
          for (const change of (message.price_changes as Array<{ asset_id: string; price: string; size: string; side: string }>) ?? []) {
            const pairId = byToken.get(change.asset_id);
            const working = state.working.get(change.asset_id);
            if (!pairId || !working) continue; // a change for a book whose first copy has not arrived
            const side: Side = change.side === "BUY" ? "bid" : "ask";
            const levels = side === "bid" ? working.bids : working.asks;
            const pip = toPip(change.price);
            const size = Number(change.size);
            const before = levels.get(pip) ?? 0;
            if (size === 0) levels.delete(pip);
            else levels.set(pip, size);
            if (size !== before) record({ at, venue: "POLYMARKET", pairId, side, pip, size, delta: size - before });
            touched.add(change.asset_id);
          }
          for (const token of touched) rebuild(token, at);
        }
      }
    };

    const connect = () => {
      state.feeds.polymarket = attempt ? "reconnecting" : "connecting";
      state.dirty = true;
      const current = new WebSocket(POLYMARKET_STREAM);
      socket = current;
      current.onopen = () => {
        attempt = 0;
        current.send(JSON.stringify({ assets_ids: pairs.map((pair) => pair.polymarket_yes_token), type: "market" }));
        ping = setInterval(() => current.readyState === WebSocket.OPEN && current.send("PING"), 10_000);
        state.feeds.polymarket = "streaming";
        state.dirty = true;
      };
      current.onmessage = (event) => handle(String(event.data));
      current.onerror = () => current.close();
      current.onclose = () => {
        clearInterval(ping);
        if (closed) return;
        attempt += 1;
        state.feeds.polymarket = "reconnecting";
        state.dirty = true;
        retry = setTimeout(connect, Math.min(1000 * 2 ** (attempt - 1), 10_000));
      };
    };

    connect();
    return () => {
      closed = true;
      clearInterval(ping);
      clearTimeout(retry);
      socket?.close();
    };
  }, [pairs, byToken]);

  // Kalshi: every pair's book in one read, while the page is in view: four times a second from the
  // API's WebSocket, once a second when the API has to read REST.
  useEffect(() => {
    const state = store.current;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const apply = (data: KalshiBooks) => {
      const at = Date.parse(data.read_at) || Date.now();
      for (const pair of pairs) {
        const raw = data.books[pair.kalshi_ticker];
        if (!raw) continue;
        const levels = (side: Array<[string, string]>) => side.map(([pip, size]) => ({ pip: toPip(pip), size: Number(size) }));
        const next: Book = { bids: levels(raw.bids), asks: levels(raw.asks), at };
        const before = state.kalshi.get(pair.id);
        if (before) {
          for (const side of ["bid", "ask"] as const) {
            const key = side === "bid" ? "bids" : "asks";
            for (const change of sideChanges(before[key], next[key], side)) {
              state.tape.unshift({ id: state.nextId++, at, venue: "KALSHI", pairId: pair.id, side, ...change });
              state.stamps.push(Date.now());
              state.feeds.events += 1;
            }
          }
          state.tape.length = Math.min(state.tape.length, TAPE_ROWS);
        }
        state.kalshi.set(pair.id, next);
      }
    };

    const read = async () => {
      if (document.visibilityState === "visible") {
        const began = performance.now();
        try {
          const response = await fetch("/live/books", { cache: "no-store" });
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const data = (await response.json()) as KalshiBooks;
          apply(data);
          state.feeds.kalshi = "reading";
          state.feeds.kalshiSource = data.source ?? "rest";
          state.feeds.kalshiNote = data.note ?? null;
          state.feeds.kalshiMs = Math.round(performance.now() - began);
        } catch {
          state.feeds.kalshi = "failing";
        }
        state.dirty = true;
      }
      const every = state.feeds.kalshiSource === "websocket" ? KALSHI_STREAM_EVERY_MS : KALSHI_EVERY_MS;
      if (!stopped) timer = setTimeout(read, state.feeds.kalshi === "failing" ? 3000 : every);
    };

    read();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [pairs]);

  const state = store.current;
  const now = Date.now();
  state.stamps = state.stamps.filter((stamp) => now - stamp <= RATE_WINDOW_MS);
  const rate = state.stamps.length / (RATE_WINDOW_MS / 1000);
  const quotes = new Map(pairs.map((pair) => [pair.id, quoteOf(pair, state.kalshi.get(pair.id), state.polymarket.get(pair.id))]));

  // Until the reader picks a pair, open on the most contested one: the YES price nearest one half.
  useEffect(() => {
    if (chosen.current || state.kalshi.size < pairs.length) return;
    chosen.current = true;
    let best: { id: string; distance: number } | null = null;
    for (const pair of pairs) {
      const book = state.kalshi.get(pair.id);
      if (!book?.bids[0] || !book.asks[0]) continue;
      const distance = Math.abs((book.bids[0].pip + book.asks[0].pip) / 2 - PIP / 2);
      if (best === null || distance < best.distance) best = { id: pair.id, distance };
    }
    if (best) setSelected(best.id);
  });

  const pair = byId.get(selected) ?? pairs[0];
  const quote = quotes.get(pair.id)!;
  const profits = liveProfitOf(
    pair,
    quote,
    state.kalshi.get(pair.id),
    state.polymarket.get(pair.id),
  );
  const pick = (id: string) => {
    chosen.current = true;
    setSelected(id);
  };

  return (
    <>
      <div className="feeds" role="status">
        <span className={`feed ${state.feeds.polymarket === "streaming" ? "feed--on" : "feed--off"}`}>
          <span className="feed__dot" />
          <strong>POLYMARKET</strong>
          {state.feeds.polymarket === "streaming" ? `streaming · ${state.polymarket.size}/${pairs.length} books` : state.feeds.polymarket}
        </span>
        <span
          className={`feed ${state.feeds.kalshi === "reading" ? "feed--on" : state.feeds.kalshi === "failing" ? "feed--off" : ""}`}
          title={state.feeds.kalshiNote ?? undefined}
        >
          <span className="feed__dot" />
          <strong>KALSHI</strong>
          {state.feeds.kalshi === "reading"
            ? state.feeds.kalshiSource === "websocket"
              ? `streaming · ${state.feeds.kalshiMs} ms · ${state.kalshi.size}/${pairs.length} books`
              : `REST every ${KALSHI_EVERY_MS / 1000} s · ${state.feeds.kalshiMs} ms · ${state.kalshi.size}/${pairs.length} books`
            : state.feeds.kalshi === "failing"
              ? "cannot be read, retrying"
              : "first read"}
        </span>
        <span className="feeds__spacer" />
        <span className="feed">
          <strong>{rate.toFixed(1)}</strong> changes/s
        </span>
        <span className="feed">
          <strong>{state.feeds.events.toLocaleString("en-US")}</strong> since the page opened
        </span>
      </div>

      <div className="live">
        <section className="card">
          <div className="card__head">
            <h2>Best prices, YES side</h2>
            <span className="muted">
              {pairs.length} {pairs.length === 1 ? "pair" : "pairs"} · price over size · a figure lights up when it moves · pick a row to see its books
            </span>
          </div>
          <div className="table-wrap">
            <table className="table table--tight quotes">
              <thead>
                <tr>
                  <th rowSpan={2}>Pair</th>
                  <th colSpan={2} className="quotes__group quotes__group--kalshi">
                    Kalshi
                  </th>
                  <th colSpan={2} className="quotes__group quotes__group--polymarket">
                    Polymarket
                  </th>
                  <th colSpan={2} className="quotes__group">
                    Cross, before fees
                  </th>
                </tr>
                <tr>
                  <th className="right">Bid</th>
                  <th className="right">Ask</th>
                  <th className="right">Bid</th>
                  <th className="right">Ask</th>
                  <th className="right" title="Buy Kalshi YES and Polymarket NO: Polymarket's YES bid minus Kalshi's YES ask">
                    A
                  </th>
                  <th className="right" title="Buy Kalshi NO and Polymarket YES: Kalshi's YES bid minus Polymarket's YES ask">
                    B
                  </th>
                </tr>
              </thead>
              <tbody>
                {pairs.map((item) => {
                  const row = quotes.get(item.id)!;
                  return (
                    <tr
                      key={item.id}
                      className={item.id === pair.id ? "is-selected" : undefined}
                      aria-selected={item.id === pair.id}
                      tabIndex={0}
                      onClick={() => pick(item.id)}
                      onKeyDown={(event) => (event.key === "Enter" || event.key === " ") && pick(item.id)}
                    >
                      <td className="sym">
                        {symbol(item)}
                        <small>{item.kalshi_label ?? item.name}</small>
                      </td>
                      <td className="right">
                        <BestCell level={row.kalshiBid} side="bid" />
                      </td>
                      <td className="right">
                        <BestCell level={row.kalshiAsk} side="ask" />
                      </td>
                      <td className="right">
                        <BestCell level={row.polymarketBid} side="bid" />
                      </td>
                      <td className="right">
                        <BestCell level={row.polymarketAsk} side="ask" />
                      </td>
                      <td className="right">
                        <Cross pips={row.a} net={row.netA} />
                      </td>
                      <td className="right">
                        <Cross pips={row.b} net={row.netB} />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className="footnote">
            A = buy Kalshi YES and Polymarket NO: Polymarket&apos;s YES bid minus Kalshi&apos;s YES ask. B = buy Kalshi NO and Polymarket YES:
            Kalshi&apos;s YES bid minus Polymarket&apos;s YES ask. Per contract, before fees. Green outline: the two best prices cross. Filled green:
            still positive after both venues&apos; taker fees, estimated at those prices.
            The selected pair's green detail box shows estimated maximum quantity and net profit across the available book depth.
            They exclude fee rounding and minimum order constraints and do not guarantee execution.
          </p>
        </section>

        <div>
          <section className="card">
            <div className="card__head">
              <h2>{symbol(pair)}</h2>
              <span className="muted">{pair.name} · Polymarket: {pair.polymarket_label ?? "—"}</span>
            </div>
            <div className="books">
              <Ladder title="Kalshi" venue="KALSHI" book={state.kalshi.get(pair.id)} note="YES · every second" />
              <Ladder title="Polymarket" venue="POLYMARKET" book={state.polymarket.get(pair.id)} note="YES · every change" />
            </div>
            <div className="crosses">
              <CrossBox
                label="A · Kalshi YES + Polymarket NO"
                legs={quote.polymarketBid && quote.kalshiAsk ? `P bid ${price(quote.polymarketBid.pip)} − K ask ${price(quote.kalshiAsk.pip)}` : "one side has no price"}
                pips={quote.a}
                fees={quote.feesA}
                net={quote.netA}
                profit={profits.find((result) => result.direction === "A")}
              />
              <CrossBox
                label="B · Kalshi NO + Polymarket YES"
                legs={quote.kalshiBid && quote.polymarketAsk ? `K bid ${price(quote.kalshiBid.pip)} − P ask ${price(quote.polymarketAsk.pip)}` : "one side has no price"}
                pips={quote.b}
                fees={quote.feesB}
                net={quote.netB}
                profit={profits.find((result) => result.direction === "B")}
              />
            </div>
            <p className="footnote">
              A NO offer at q is a YES bid at 1 − q on both venues, so each YES book is the venue&apos;s whole book. Fees are each venue&apos;s taker
              rate at the best price, per contract, without rounding or depth; the scanner&apos;s own rounds price those exactly.
            </p>
          </section>

          <section className="card">
            <div className="card__head">
              <h2>Tape</h2>
              <span className="muted">every level change, newest first · size change, then what rests there now</span>
            </div>
            <div className="tape" aria-live="off">
              {state.tape.length === 0 && <div className="tape__empty">waiting for the first change…</div>}
              {state.tape.map((event) => {
                const item = byId.get(event.pairId);
                return (
                  <div key={event.id} className="tape__row">
                    <span className="tape__time">{clock(event.at)}</span>
                    <span className={`tape__venue--${event.venue.toLowerCase()}`}>{event.venue === "KALSHI" ? "KAL" : "POLY"}</span>
                    <span>{item ? symbol(item) : "?"}</span>
                    <span className={event.side}>{event.side === "bid" ? "BID" : "ASK"}</span>
                    <span>{price(event.pip)}</span>
                    <span>
                      <span className={event.delta > 0 ? "bid" : "ask"}>
                        {event.delta > 0 ? "+" : "−"}
                        {compact(Math.abs(event.delta))}
                      </span>{" "}
                      <span className="size">→ {compact(event.size)}</span>
                    </span>
                  </div>
                );
              })}
            </div>
          </section>
        </div>
      </div>
    </>
  );
}
