"""What a basket costs at the prices and sizes resting in the order books.

A basket (``arbscan.relations.derive.Basket``) is a set of positions that pays at least ``floor``
dollars per unit whenever its relation holds. It is worth buying when a unit costs less than that
after both venues' taker fees. This module prices it the way ``arbscan.pricing`` prices a pair,
for any number of legs:

    walk every leg's asks together, cheapest first, and keep buying while one more unit of the
    whole basket - its prices plus its unrounded fees - still costs less than ``floor``;
    then charge each leg as its venue would (fill by fill, with the venue's rounding).

Everything is ``Decimal`` in the exact context of ``arbscan.pricing``. The result is what the
books allowed at one instant: no latency, no queue, no price impact, every leg filled in full.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Context, Decimal

from arbscan.contracts import FeeSchedule, PriceLevel
from arbscan.pricing import exact_arithmetic, walk_asks

_ROUNDING = Context(prec=60)
QTY_STEP = Decimal("0.01")  # Kalshi counts contracts to two decimals


@dataclass(frozen=True)
class LegBook:
    """One leg's side of the book: the asks at which its outcome can be bought, best first."""

    asks: Sequence[PriceLevel]
    fees: FeeSchedule
    min_order: Decimal


@dataclass(frozen=True)
class LegFill:
    best_ask: Decimal
    size_at_best: Decimal
    cost: Decimal
    fee: Decimal  # every fill's fee plus what the venue adds to land the order on its balance grid


@dataclass(frozen=True)
class BasketQuote:
    qty: Decimal
    payout: Decimal  # floor x qty: what the basket pays in the worst case
    cost: Decimal
    fees: Decimal
    net: Decimal
    first_unit_cost: Decimal  # the sum of the best asks: what one unit costs before fees
    legs: tuple[LegFill, ...]

    @property
    def net_per_unit(self) -> Decimal:
        return self.net / self.qty


def profit_max_qty(legs: Sequence[LegBook], floor: Decimal, cap: Decimal | None = None) -> Decimal:
    """The largest size at which every unit of the basket still costs less than it pays."""
    if any(not leg.asks for leg in legs):
        return Decimal(0)
    index = [0] * len(legs)
    left = [leg.asks[0].size for leg in legs]
    total = Decimal(0)
    while cap is None or total < cap:
        unit = sum((leg.asks[at].price + leg.fees.unit_fee(leg.asks[at].price) for leg, at in zip(legs, index)), Decimal(0))
        if unit >= floor:
            break
        step = min(left) if cap is None else min(*left, cap - total)
        total += step
        exhausted = False
        for position, leg in enumerate(legs):
            left[position] -= step
            if left[position] == 0:
                index[position] += 1
                if index[position] >= len(leg.asks):
                    exhausted = True
                else:
                    left[position] = leg.asks[index[position]].size
        if exhausted:
            break
    return total


def price(legs: Sequence[LegBook], floor: Decimal, qty: Decimal) -> BasketQuote:
    """The basket bought at one size. The caller guarantees every leg holds that much."""
    with exact_arithmetic():
        fills = []
        for leg in legs:
            taken = walk_asks(leg.asks, qty, leg.fees)
            cost = sum((fill.cost for fill in taken), Decimal(0))
            fee = sum((fill.fee for fill in taken), Decimal(0))
            fills.append(LegFill(best_ask=leg.asks[0].price, size_at_best=leg.asks[0].size, cost=cost, fee=fee + leg.fees.order_adjustment(cost=cost, fees=fee)))
        cost = sum((fill.cost for fill in fills), Decimal(0))
        fees = sum((fill.fee for fill in fills), Decimal(0))
        payout = floor * qty
        return BasketQuote(
            qty=qty,
            payout=payout,
            cost=cost,
            fees=fees,
            net=payout - cost - fees,
            first_unit_cost=sum((leg.asks[0].price for leg in legs), Decimal(0)),
            legs=tuple(fills),
        )


def quote(legs: Sequence[LegBook], floor: Decimal, *, cap: Decimal | None = None) -> BasketQuote | None:
    """The basket at its profit-maximising size, or None when no size earns anything.

    The size is rounded down to ``QTY_STEP`` and has to reach every leg's minimum order.
    """
    if any(not leg.asks for leg in legs):
        return None
    with exact_arithmetic():
        qty = profit_max_qty(legs, floor, cap)
    qty = qty.quantize(QTY_STEP, rounding=ROUND_FLOOR, context=_ROUNDING)
    if qty <= 0 or qty < max(leg.min_order for leg in legs):
        return None
    result = price(legs, floor, qty)
    return result if result.net > 0 else None
