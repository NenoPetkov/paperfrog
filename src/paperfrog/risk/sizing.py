from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

from paperfrog.domain.types import Filters, Quote, SafeError
from paperfrog.settings import Settings

MINIMUM_EQUITY_MARGIN = 0.10
MAXIMUM_EQUITY_MARGIN = 0.50


@dataclass(frozen=True)
class EquityMarginBounds:
    minimum_notional: float
    maximum_notional: float
    available_notional: float
    remaining_balance: bool


def equity_margin_bounds(s: Settings, equity: float, available_margin: float) -> EquityMarginBounds:
    if (
        s.simple_sizing_mode != "equity_range"
        or not all(math.isfinite(v) for v in (equity, available_margin))
        or equity <= 0
        or available_margin < 0
        or not MINIMUM_EQUITY_MARGIN <= s.simple_position_margin_cap <= MAXIMUM_EQUITY_MARGIN
    ):
        raise SafeError("invalid equity margin sizing inputs")
    leverage = s.exchange_leverage
    minimum = equity * MINIMUM_EQUITY_MARGIN * leverage
    maximum = equity * s.simple_position_margin_cap * leverage
    available = available_margin / (1 / leverage + s.fee_rate)
    return EquityMarginBounds(minimum, maximum, available, available < minimum - 1e-9)


def require_equity_margin_allocation(
    s: Settings,
    equity: float,
    notional: float,
    available_margin: float,
    quantity_step_notional: float,
    allocation_scale: float = 1.0,
) -> EquityMarginBounds:
    if not math.isfinite(allocation_scale) or not 0 < allocation_scale <= 1:
        raise SafeError("allocation scale must reduce or preserve position size")
    # Validate reduced orders against the same unscaled allocation, including
    # the available-balance rule. Never round a small probe up to the normal floor.
    notional /= allocation_scale
    quantity_step_notional /= allocation_scale
    bounds = equity_margin_bounds(s, equity, available_margin)
    if (
        not all(math.isfinite(v) for v in (notional, quantity_step_notional))
        or notional <= 0
        or quantity_step_notional < 0
        or quantity_step_notional > notional
    ):
        raise SafeError("invalid equity margin allocation")
    if notional > bounds.maximum_notional + 1e-9:
        raise SafeError("equity margin allocation exceeds 50% ceiling")
    if notional > bounds.available_notional + 1e-9:
        raise SafeError("equity margin allocation exceeds available funds after entry fee")
    if bounds.remaining_balance:
        if bounds.available_notional - notional > quantity_step_notional + 1e-9:
            raise SafeError("remaining margin must be fully allocated within quantity rounding")
    elif notional < bounds.minimum_notional - 1e-9:
        raise SafeError("equity margin allocation below 10% minimum")
    return bounds


def staged_quantity(
    equity: Decimal, stage: object, leverage: int, quote: Quote, limit: Decimal, filters: Filters
) -> Decimal:
    """Choose one exchange lot quantity for the requested stage using current quote bounds."""
    if type(stage) is not int or stage not in range(1, 5) or equity <= 0 or leverage != 2:
        raise SafeError("invalid staged margin allocation")
    low = min(quote.bid, quote.mark, limit)
    high = max(quote.ask, quote.mark, limit)
    floor = equity * Decimal("0.05") * leverage
    if stage == 1:
        lots = (floor / (low * filters.step)).to_integral_value(rounding=ROUND_CEILING)
        quantity = lots * filters.step
    else:
        quantity = filters.round_quantity(floor * stage / high)
    if quantity * low < floor or quantity * high > floor * 4:
        raise SafeError("exchange lot cannot satisfy the 5% to 20% margin bounds")
    if stage < 4 and quantity * high >= floor * (stage + 1):
        raise SafeError("exchange lot too coarse for margin stage")
    return quantity


def require_staged_fill(equity: Decimal, quantity: Decimal, price: Decimal, leverage: int) -> None:
    margin = quantity * price / leverage
    if not equity * Decimal("0.05") <= margin <= equity * Decimal("0.20"):
        raise SafeError("executed margin outside the 5% to 20% bounds")
