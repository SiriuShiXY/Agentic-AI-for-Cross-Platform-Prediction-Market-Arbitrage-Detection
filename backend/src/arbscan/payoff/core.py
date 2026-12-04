"""
arbscan.payoff.core: deterministic two-leg arbitrage analysis for binary prediction markets.

Owner: Bill Dai (IEOR E4011, Team 4).

What this module does
---------------------
Given two equivalent binary contracts on two venues (A and B), buy one side on each
venue so that exactly one leg pays $1 at settlement, then compute:
  * the net payoff after venue fees,
  * the price impact of walking the order book level by level,
  * the trade size that maximizes net profit (subject to depth, capital, max size,
    minimum order size).

Everything here is a pure function: same input, same output, no clock, no network,
no LLM. The reference time (`as_of`) is always passed in.

Hedge directions
----------------
  alignment="same"      (A.YES == B.YES):  buy YES@A + NO@B,  or  NO@A + YES@B
  alignment="inverted"  (A.YES == B.NO ):  buy YES@A + YES@B, or  NO@A + NO@B
Each unit pair pays exactly $1 at settlement, so
  net profit = q * 1 - (cost_A + fee_A + cost_B + fee_B).

Expected snapshot structure (one per market; the adapter also accepts the aliases
listed in ALIASES and Kalshi's flat fee_type / fee_multiplier fields)
----------------------------------------------------------------------------
  {
    "platform": "kalshi" | "polymarket",
    "market_id": "...",
    "end_time_utc": "ISO 8601",
    "fetched_at_utc": "ISO 8601",
    "asks_yes": [[price, size], ...],     # ascending price, price in dollars (0..1)
    "asks_no":  [[price, size], ...],
    "book_truncated": false,
    "fee": {"type": "quadratic", "params": {"multiplier": 1}},
    "min_order_size": null
  }

Assumptions (read before trusting a number)
-------------------------------------------
  1. We only TAKE existing asks, so tick size is irrelevant here.
  2. Fee formulas are UNVERIFIED placeholders. Check them against the current
     Kalshi and Polymarket fee documents before using any result:
       quadratic   : fee = ceil_to_cent( multiplier * rate * sum(q_i * p_i * (1 - p_i)) ), rate default 0.07
       polymarket  : fee = rate * sum(q_i * (p_i * (1 - p_i)) ** exponent)
  3. No settlement, withdrawal, gas, or FX costs. No early exit.
  4. Both legs are assumed to fill completely at the displayed prices (no latency);
     stress tests should perturb the inputs and call these functions again.
  5. Capital is locked until the LATER of the two end times.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from typing import Callable, Optional, Sequence

D = Decimal
ZERO, ONE, CENT, MICRO = D(0), D(1), D("0.01"), D("0.000001")
Level = tuple  # (price: Decimal, size: Decimal)


class DataError(ValueError):
    """Input is missing or malformed. Never silently defaulted."""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def to_dec(x, name: str = "value") -> Decimal:
    if x is None:
        raise DataError(f"{name} is missing")
    if isinstance(x, Decimal):
        return x
    try:
        return D(str(x))
    except Exception as exc:  # noqa: BLE001
        raise DataError(f"{name} is not a number: {x!r}") from exc


def parse_time(s) -> Optional[datetime]:
    if s is None or s == "":
        return None
    if isinstance(s, datetime):
        dt = s
    else:
        try:
            dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        except ValueError as exc:
            raise DataError(f"bad timestamp: {s!r}") from exc
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _ceil_cent(x: Decimal) -> Decimal:
    return (x / CENT).to_integral_value(rounding=ROUND_CEILING) * CENT


def _f(x):
    """Decimal -> float for JSON-friendly output."""
    if isinstance(x, Decimal):
        return float(round(x, 8))
    return x


# --------------------------------------------------------------------------- #
# Order book
# --------------------------------------------------------------------------- #
def clean_asks(levels, name: str = "asks"):
    """Validate and normalize ask levels. Returns (levels, warnings)."""
    warnings: list = []
    out = []
    dropped = 0
    for i, lv in enumerate(levels or []):
        try:
            p, s = lv[0], lv[1]
        except Exception as exc:  # noqa: BLE001
            raise DataError(f"{name}[{i}] must be [price, size]") from exc
        p = to_dec(p, f"{name}[{i}] price")
        s = to_dec(s, f"{name}[{i}] size")
        if not (ZERO <= p <= ONE):
            raise DataError(f"{name}[{i}] price {p} outside [0, 1]")
        if s < 0:
            raise DataError(f"{name}[{i}] negative size {s}")
        if s == 0:
            dropped += 1
            continue
        out.append((p, s))
    if dropped:
        warnings.append(f"{name}: {dropped} zero-size level(s) dropped")
    if any(out[i][0] > out[i + 1][0] for i in range(len(out) - 1)):
        out.sort(key=lambda t: t[0])
        warnings.append(f"{name}: levels were not sorted ascending, re-sorted")
    return out, warnings


@dataclass
class BookWalk:
    requested: Decimal
    filled: Decimal
    fills: list
    cost: Decimal
    exhausted: bool  # True if the book ran out before `requested` was filled

    @property
    def avg_price(self) -> Optional[Decimal]:
        return self.cost / self.filled if self.filled > 0 else None


def walk_book(asks: Sequence[Level], qty) -> BookWalk:
    """Buy `qty` by taking asks from the cheapest level upward."""
    qty = to_dec(qty, "qty")
    if qty < 0:
        raise DataError("qty must be non-negative")
    remaining, cost, fills = qty, ZERO, []
    for price, size in asks:
        if remaining <= 0:
            break
        take = min(size, remaining)
        fills.append((price, take))
        cost += price * take
        remaining -= take
    return BookWalk(qty, qty - remaining, fills, cost, remaining > 0)


# --------------------------------------------------------------------------- #
# Fees (parameters configurable; formulas UNVERIFIED, see module docstring)
# --------------------------------------------------------------------------- #
FEE_TYPE_ALIASES = {
    "none": "none",
    "quadratic": "quadratic",
    "quadratic_with_maker_fees": "quadratic",  # taker formula assumed identical
    "polymarket": "polymarket",
    "crypto_fees_v2": "polymarket",
    "politics_fees": "polymarket",
    "economics_fees": "polymarket",  # same price-dependent form assumed, rate comes from the data
}


def make_fee_fn(spec) -> Callable:
    """Return fee(fills) -> Decimal for one leg. fills = [(price, qty), ...].

    A missing or unknown fee spec raises DataError on purpose: unknown fees must
    never be treated as zero.
    """
    if not spec or spec.get("type") is None:
        raise DataError("fee info missing (pass {'type': 'none'} to assume zero fees)")
    kind = FEE_TYPE_ALIASES.get(spec["type"])
    if kind is None:
        raise DataError(f"unknown fee type {spec['type']!r}; add it to FEE_TYPE_ALIASES")
    p = spec.get("params") or {}

    if kind == "none":
        return lambda fills: ZERO

    if kind == "quadratic":
        mult = to_dec(p.get("multiplier", 1), "fee multiplier")
        rate = to_dec(p.get("rate", "0.07"), "fee rate")
        rounding = p.get("rounding", "ceil_cent")

        def fee(fills):
            raw = mult * rate * sum((q * pr * (ONE - pr) for pr, q in fills), ZERO)
            return _ceil_cent(raw) if rounding == "ceil_cent" else raw

        return fee

    # kind == "polymarket"
    if not p.get("enabled", True):
        return lambda fills: ZERO
    if p.get("rate") is None:
        raise DataError("polymarket fee spec needs params.rate")
    rate = to_dec(p["rate"], "fee rate")
    exponent = to_dec(p.get("exponent", 1), "fee exponent")

    def fee(fills):
        total = ZERO
        for pr, q in fills:
            base = pr * (ONE - pr)
            total += q if exponent == 0 else q * (base ** exponent)
        return rate * total

    return fee


# --------------------------------------------------------------------------- #
# Legs and the snapshot adapter
# --------------------------------------------------------------------------- #
ALIASES = {
    "platform": ("platform", "venue"),
    "end_time": ("end_time_utc", "close_time_utc", "end_time"),
    "fetched_at": ("fetched_at_utc", "fetched_at", "collected_at"),
}


def _first(snap: dict, names, default=None):
    for n in names:
        if snap.get(n) is not None:
            return snap[n]
    return default


@dataclass
class Leg:
    platform: str
    market_id: str
    side: str  # "YES" or "NO"
    asks: list
    fee_fn: Callable
    min_order_size: Optional[Decimal] = None
    end_time: Optional[datetime] = None
    fetched_at: Optional[datetime] = None
    book_truncated: bool = False
    warnings: list = field(default_factory=list)

    @property
    def depth(self) -> Decimal:
        return sum((s for _, s in self.asks), ZERO)


def leg_from_snapshot(snap: dict, side: str, depth_haircut=1) -> Leg:
    """Build a Leg (the ask side we would BUY) from a market snapshot dict."""
    side = side.upper()
    if side not in ("YES", "NO"):
        raise DataError(f"side must be YES or NO, got {side!r}")
    key = f"asks_{side.lower()}"
    if key not in snap or snap[key] is None:
        raise DataError(f"{key} missing")
    asks, warns = clean_asks(snap[key], key)

    haircut = to_dec(depth_haircut, "depth_haircut")
    if not (ZERO < haircut <= ONE):
        raise DataError("depth_haircut must be in (0, 1]")
    if haircut != ONE:
        asks = [(p, s * haircut) for p, s in asks]

    fee_spec = snap.get("fee")
    if fee_spec is None and snap.get("fee_type") is not None:  # Kalshi flat style
        fee_spec = {"type": snap["fee_type"],
                    "params": {"multiplier": snap.get("fee_multiplier", 1)}}
    min_size = snap.get("min_order_size")
    # per-side truncation flag wins over the shared one; adapter notes travel with the leg
    trunc = snap.get(f"book_truncated_{side.lower()}")
    if trunc is None:
        trunc = snap.get("book_truncated", False)
    warns = list(warns) + [str(w) for w in (snap.get("adapter_warnings") or [])]
    warns += [f"quality_flag: {flag}" for flag in (snap.get("quality_flags") or [])]
    return Leg(
        platform=str(_first(snap, ALIASES["platform"], "?")),
        market_id=str(snap.get("market_id", "?")),
        side=side,
        asks=asks,
        fee_fn=make_fee_fn(fee_spec),
        min_order_size=None if min_size is None else to_dec(min_size, "min_order_size"),
        end_time=parse_time(_first(snap, ALIASES["end_time"])),
        fetched_at=parse_time(_first(snap, ALIASES["fetched_at"])),
        book_truncated=bool(trunc),
        warnings=warns,
    )


# --------------------------------------------------------------------------- #
# Two-leg evaluation
# --------------------------------------------------------------------------- #
@dataclass
class DirectionResult:
    direction: str
    status: str  # arbitrage | no_arbitrage | empty_book | below_min_order_size | no_capacity
    quantity: Decimal = ZERO
    avg_price_a: Optional[Decimal] = None
    avg_price_b: Optional[Decimal] = None
    cost_a: Decimal = ZERO
    cost_b: Decimal = ZERO
    fee_a: Decimal = ZERO
    fee_b: Decimal = ZERO
    outlay: Decimal = ZERO
    gross_profit: Decimal = ZERO  # before fees
    net_profit: Decimal = ZERO
    net_return: Optional[Decimal] = None
    annualized_return: Optional[Decimal] = None
    lockup_days: Optional[Decimal] = None
    limiting_factor: Optional[str] = None
    # funnel (how the opportunity shrinks stage by stage)
    stage0_edge_per_unit: Optional[Decimal] = None   # 1 - (best ask A + best ask B)
    stage1_qty_top: Optional[Decimal] = None         # size available at the best levels
    stage1_net_profit_top: Optional[Decimal] = None  # after fees, best levels only
    book_age_seconds: Optional[dict] = None
    warnings: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {k: (_f(v) if not isinstance(v, (list, dict)) else v)
                for k, v in self.__dict__.items()}


def _eval_at(q: Decimal, a: Leg, b: Leg):
    wa, wb = walk_book(a.asks, q), walk_book(b.asks, q)
    fa, fb = a.fee_fn(wa.fills), b.fee_fn(wb.fills)
    outlay = wa.cost + wb.cost + fa + fb
    return wa, wb, fa, fb, outlay, q - outlay


def _max_q_under_capital(a: Leg, b: Leg, q_hi: Decimal, cap: Decimal) -> Decimal:
    if _eval_at(q_hi, a, b)[4] <= cap:
        return q_hi
    lo, hi = ZERO, q_hi
    for _ in range(80):
        mid = (lo + hi) / 2
        if _eval_at(mid, a, b)[4] <= cap:
            lo = mid
        else:
            hi = mid
    q = lo.quantize(MICRO, rounding=ROUND_HALF_UP)
    while q > 0 and _eval_at(q, a, b)[4] > cap:
        q -= MICRO
    return max(q, ZERO)


def _breakpoints(asks) -> list:
    out, acc = [], ZERO
    for _, s in asks:
        acc += s
        out.append(acc)
    return out


def evaluate_direction(a: Leg, b: Leg, *, as_of=None, max_qty=None, max_capital=None,
                       objective: str = "net_profit",
                       max_book_age_seconds=None) -> DirectionResult:
    """Evaluate buying leg `a` and leg `b` together (each unit pair pays $1)."""
    if objective not in ("net_profit", "net_return"):
        raise DataError("objective must be 'net_profit' or 'net_return'")
    as_of = parse_time(as_of)
    direction = f"{a.side}@A+{b.side}@B"
    res = DirectionResult(direction=direction, status="no_arbitrage")
    res.warnings += [f"A: {w}" for w in a.warnings] + [f"B: {w}" for w in b.warnings]

    # data age (flag only; the decision to reject stale quotes belongs to risk validation)
    if as_of is not None:
        ages = {}
        for tag, leg in (("a", a), ("b", b)):
            if leg.fetched_at is not None:
                ages[tag] = (as_of - leg.fetched_at).total_seconds()
        res.book_age_seconds = ages or None
        if max_book_age_seconds is not None:
            for tag, age in ages.items():
                if age > max_book_age_seconds:
                    res.warnings.append(f"stale_book_{tag}: {age:.0f}s old")

    depth_a, depth_b = a.depth, b.depth
    if depth_a == 0 or depth_b == 0:
        res.status = "empty_book"
        res.warnings.append("one side of the order book is empty, cannot buy")
        return res

    res.stage0_edge_per_unit = ONE - (a.asks[0][0] + b.asks[0][0])
    q_top = min(a.asks[0][1], b.asks[0][1])
    res.stage1_qty_top = q_top
    res.stage1_net_profit_top = _eval_at(q_top, a, b)[5]

    # capacity limits
    comps = {"depth_a": depth_a, "depth_b": depth_b}
    if max_qty is not None:
        comps["max_qty"] = to_dec(max_qty, "max_qty")
    q_max = min(comps.values())
    if max_capital is not None:
        q_cap = _max_q_under_capital(a, b, q_max, to_dec(max_capital, "max_capital"))
        comps["capital"] = q_cap
        q_max = min(q_max, q_cap)
    if q_max <= 0:
        res.status = "no_capacity"
        return res

    min_size = max(a.min_order_size or ZERO, b.min_order_size or ZERO)
    if q_max < min_size:
        res.status = "below_min_order_size"
        res.warnings.append(f"max feasible quantity {q_max} < minimum order size {min_size}")
        return res

    # Profit is piecewise linear in q between book breakpoints (before fee rounding),
    # so the optimum is at a breakpoint, at q_max, or at the minimum order size.
    cands = {q for q in _breakpoints(a.asks) + _breakpoints(b.asks) if q <= q_max}
    cands.add(q_max)
    if min_size > 0:
        cands.add(min_size)
    cands = sorted(q for q in cands if q >= min_size and q > 0)

    best = None  # (score, q, evaluation)
    for q in cands:
        ev = _eval_at(q, a, b)
        profit, outlay = ev[5], ev[4]
        if profit <= 0:
            continue
        score = profit if objective == "net_profit" else profit / outlay
        if best is None or score > best[0]:  # ties keep the smaller q
            best = (score, q, ev)
    if best is None:
        res.status = "no_arbitrage"
        return res

    _, q, (wa, wb, fa, fb, outlay, profit) = best
    res.status = "arbitrage"
    res.quantity = q
    res.avg_price_a, res.avg_price_b = wa.avg_price, wb.avg_price
    res.cost_a, res.cost_b, res.fee_a, res.fee_b = wa.cost, wb.cost, fa, fb
    res.outlay, res.net_profit = outlay, profit
    res.gross_profit = q - wa.cost - wb.cost
    res.net_return = profit / outlay

    if q == q_max:
        names = [n for n, v in comps.items() if v == q_max]
        res.limiting_factor = "+".join(names)
    else:
        res.limiting_factor = "edge_exhausted"
    for tag, leg, depth in (("a", a, depth_a), ("b", b, depth_b)):
        if leg.book_truncated and q >= depth:
            res.warnings.append(
                f"book_truncated_{tag}: all displayed depth used, more liquidity may exist")

    # capital lock-up and annualized return
    ends = [t for t in (a.end_time, b.end_time) if t is not None]
    if as_of is not None and ends:
        days = D(str((max(ends) - as_of).total_seconds())) / D(86400)
        if days > 0:
            res.lockup_days = days
            res.annualized_return = res.net_return * D(365) / days
        else:
            res.warnings.append("market already past its end time")
    if a.end_time and b.end_time:
        gap = abs((a.end_time - b.end_time).total_seconds()) / 86400
        if gap > 1:
            res.warnings.append(f"end_time_gap_days={gap:.2f}: settlement timing differs")
    return res


@dataclass
class PairResult:
    pair_id: Optional[str]
    alignment: str
    status: str  # arbitrage | no_arbitrage | insufficient_data
    best: Optional[DirectionResult] = None
    directions: list = field(default_factory=list)
    reason: Optional[str] = None
    warnings: list = field(default_factory=list)

    @property
    def is_arbitrage(self) -> bool:
        return self.status == "arbitrage"

    def to_dict(self) -> dict:
        return {
            "pair_id": self.pair_id,
            "alignment": self.alignment,
            "status": self.status,
            "is_arbitrage": self.is_arbitrage,
            "best_direction": self.best.direction if self.best else None,
            "best": self.best.to_dict() if self.best else None,
            "directions": [d.to_dict() for d in self.directions],
            "reason": self.reason,
            "warnings": self.warnings,
        }


def evaluate_pair(snap_a: dict, snap_b: dict, alignment: str = "same", *,
                  pair_id: Optional[str] = None, depth_haircut=1, **kw) -> PairResult:
    """Evaluate both hedge directions for an equivalent pair; return the better one.

    alignment: "same"      -> A.YES == B.YES
               "inverted"  -> A.YES == B.NO
    kw is passed to evaluate_direction (as_of, max_qty, max_capital, objective, ...).
    Missing or malformed data never raises here: the result has
    status="insufficient_data" and a reason.
    """
    if alignment not in ("same", "inverted"):
        raise ValueError("alignment must be 'same' or 'inverted'")
    combos = ([("YES", "NO"), ("NO", "YES")] if alignment == "same"
              else [("YES", "YES"), ("NO", "NO")])
    results, errors = [], []
    for sa, sb in combos:
        try:
            la = leg_from_snapshot(snap_a, sa, depth_haircut)
            lb = leg_from_snapshot(snap_b, sb, depth_haircut)
            results.append(evaluate_direction(la, lb, **kw))
        except DataError as exc:
            errors.append(f"{sa}@A+{sb}@B: {exc}")
    if not results:
        return PairResult(pair_id, alignment, "insufficient_data", reason="; ".join(errors))

    profitable = [r for r in results if r.status == "arbitrage"]
    key = (lambda r: r.net_return) if kw.get("objective") == "net_return" else (lambda r: r.net_profit)
    best = max(profitable, key=key) if profitable else None
    return PairResult(pair_id, alignment, "arbitrage" if best else "no_arbitrage",
                      best=best, directions=results,
                      warnings=[f"data issue: {e}" for e in errors])
