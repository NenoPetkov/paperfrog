from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

import numpy as np
import pandas as pd

from paperfrog.domain.types import SafeError
from paperfrog.settings import Settings, SimpleEntryMode

from .daily import daily_atr

BAR_MS = 900_000
WARMUP = 192
VERSION = "simple-trend-v1"


def require_paper(s: Settings) -> None:
    if s.trading_mode != "paper" or s.live_trading_enabled:
        raise SafeError("simple strategy has no live approval; use PAPER mode")


def require_execution(s: Settings) -> None:
    if s.trading_mode == "paper":
        require_paper(s)
        return
    if s.strategy_profile != "simple" or not s.simple_live_research_waiver:
        raise SafeError(
            "simple strategy has no live approval; explicit local research waiver missing"
        )
    if s.trading_mode == "live" and not (
        s.binance_env == "live" and s.live_trading_enabled and s.i_understand_live_risk == "YES"
    ):
        raise SafeError("local live environment authorization missing")
    if s.trading_mode == "testnet" and (s.binance_env != "testnet" or s.live_trading_enabled):
        raise SafeError("testnet environment mismatch")
    if not s.binance_api_key.get_secret_value() or not s.binance_api_secret.get_secret_value():
        raise SafeError("exchange credentials missing")


@dataclass(frozen=True)
class Rules:
    version: str = VERSION
    fast_ema: int = 16
    slow_ema: int = 48
    breakout_bars: int = 12
    atr_bars: int = 16
    min_atr_fraction: float = 0.001
    max_atr_fraction: float = 0.0125
    minimum_trend_atr: float = 0.5
    minimum_flow: float = 0.05
    stop_atr: float = 2.0
    trailing_atr: float = 2.0
    maximum_hold_bars: int = 16
    assumed_half_spread_bps: float = 5.0
    minimum_stop_fraction: float = 0.006
    maximum_stop_fraction: float = 0.02
    entry_style: Literal["breakout", "trend_follow"] = "breakout"
    allowed_side: Literal["both", "long", "short"] = "both"
    warmup_bars: int = WARMUP
    atr_timeframe_bars: Literal[1, 96] = 1
    momentum_entry_policy: Literal["baseline", "confirmed_short"] = "baseline"

    def __post_init__(self) -> None:
        if not (
            WARMUP <= self.warmup_bars <= 3072
            and 1 <= self.fast_ema < self.slow_ema <= self.warmup_bars
            and 1 <= self.breakout_bars < self.warmup_bars
            and 1 <= self.atr_bars < self.warmup_bars
            and 1 <= self.maximum_hold_bars <= 2688
            and self.atr_timeframe_bars in {1, 96}
            and self.atr_bars * self.atr_timeframe_bars <= self.warmup_bars
            and self.momentum_entry_policy in {"baseline", "confirmed_short"}
            and (self.momentum_entry_policy == "baseline" or self.version == "abc-momentum-v2")
        ):
            raise SafeError("invalid research rule windows")
        values = (
            self.min_atr_fraction,
            self.max_atr_fraction,
            self.minimum_trend_atr,
            self.minimum_flow,
            self.stop_atr,
            self.trailing_atr,
            self.assumed_half_spread_bps,
            self.minimum_stop_fraction,
            self.maximum_stop_fraction,
        )
        if not all(math.isfinite(v) for v in values) or not (
            0
            < self.min_atr_fraction
            <= self.max_atr_fraction
            <= (0.0125 if self.atr_timeframe_bars == 1 else 0.10)
            and self.minimum_trend_atr > 0
            and 0 <= self.minimum_flow <= 1
            and self.stop_atr > 0
            and self.trailing_atr > 0
            and self.assumed_half_spread_bps >= 5
            and 0.006 <= self.minimum_stop_fraction <= self.maximum_stop_fraction <= 0.10
            and self.entry_style in {"breakout", "trend_follow"}
            and self.allowed_side in {"both", "long", "short"}
        ):
            raise SafeError("invalid research rule thresholds")

    def public(self) -> dict[str, Any]:
        return asdict(self)


RULES = Rules()
ACTIVE_RULES = replace(
    RULES,
    version="simple-trend-active-v2",
    fast_ema=8,
    slow_ema=24,
    breakout_bars=4,
    minimum_trend_atr=0.3,
    minimum_flow=0.02,
)
EARLY_MOMENTUM_RULES = replace(
    RULES, version="abc-momentum-v2", entry_style="trend_follow", minimum_trend_atr=0.3
)


def execution_rules(s: Settings) -> Rules:
    rules = RULES
    if s.simple_entry_profile.startswith("momentum"):
        rules = replace(RULES, version=f"abc-{s.simple_entry_profile}-v1", entry_style="trend_follow")
        if s.simple_entry_profile == "momentum":
            rules = EARLY_MOMENTUM_RULES
    if s.simple_entry_profile == "active":
        if s.simple_entry_mode != "trend":
            raise SafeError("active entry profile requires trend mode")
        rules = ACTIVE_RULES
    if s.simple_exit_policy == "fixed_roe":
        from .fixed_roe import PRICE_FRACTION
        rules = replace(rules, minimum_stop_fraction=float(PRICE_FRACTION), maximum_stop_fraction=float(PRICE_FRACTION))
    rules = replace(rules, momentum_entry_policy=s.simple_momentum_entry_policy)
    return replace(rules, maximum_hold_bars=s.simple_max_hold_hours * 4)


def strategy_name(mode: SimpleEntryMode, rules: Rules = RULES) -> str:
    if mode == "trend":
        return rules.version
    if mode == "reverse":
        return "simple-breakout-reverse-v1"
    if mode == "failed_breakout":
        return "simple-failed-breakout-v1"
    raise SafeError("unknown simple strategy mode")


def indicators(raw: pd.DataFrame, rules: Rules = RULES) -> pd.DataFrame:
    """All information is available at the close timestamp, including breakout bounds."""
    required = {"timestamp_ms", "open", "high", "low", "close", "quote_volume", "taker_buy_quote"}
    if not required <= set(raw):
        raise SafeError("simple candle schema incomplete")
    x = raw.sort_values("timestamp_ms").reset_index(drop=True).copy()
    if x.timestamp_ms.duplicated().any() or (x.timestamp_ms.diff().dropna() != BAR_MS).any():
        raise SafeError("simple candles must be continuous and unique")
    values = x[["open", "high", "low", "close", "quote_volume", "taker_buy_quote"]].to_numpy(
        dtype=float
    )
    if not np.isfinite(values).all() or (values[:, :4] <= 0).any() or (values[:, 4:] < 0).any():
        raise SafeError("invalid simple candle observations")
    if (
        (x.high < x[["open", "close", "low"]].max(axis=1))
        | (x.low > x[["open", "close", "high"]].min(axis=1))
        | (x.taker_buy_quote > x.quote_volume)
    ).any():
        raise SafeError("invalid simple OHLC or flow bounds")
    previous = x.close.shift(1)
    tr = pd.concat(
        [x.high - x.low, (x.high - previous).abs(), (x.low - previous).abs()], axis=1
    ).max(axis=1)
    x["atr"] = (
        tr.rolling(rules.atr_bars).mean()
        if rules.atr_timeframe_bars == 1
        else daily_atr(x, rules.atr_bars)
    )
    x["atr_fraction"] = x.atr / x.close
    for name, span in (("fast", rules.fast_ema), ("slow", rules.slow_ema)):
        weights = (1 - 2 / (span + 1)) ** np.arange(rules.warmup_bars - 1, -1, -1)
        weights = weights / weights.sum()
        x[name] = x.close.rolling(rules.warmup_bars).apply(
            lambda prices, w=weights: float(np.dot(prices, w)), raw=True
        )
    x["trend_atr"] = (x.fast - x.slow) / x.atr.replace(0, np.nan)
    x["prior_high"] = x.high.shift(1).rolling(rules.breakout_bars).max()
    x["prior_low"] = x.low.shift(1).rolling(rules.breakout_bars).min()
    x["daily_volume"] = x.quote_volume.rolling(96).sum()
    x["flow"] = 2 * x.taker_buy_quote / x.quote_volume.replace(0, np.nan) - 1
    # Stable volatility and directional persistence rank opportunities; no future return is used.
    x["score"] = x.trend_atr.abs().clip(upper=5) * np.sqrt(x.daily_volume / 10_000_000)
    # A failed breakout needs an earlier completed breakout and a later rejection.
    previous_up = (
        (x.trend_atr.shift(1) >= rules.minimum_trend_atr)
        & (x.close.shift(1) > x.prior_high.shift(1))
        & (x.flow.shift(1) >= rules.minimum_flow)
        & x.atr_fraction.shift(1).between(rules.min_atr_fraction, rules.max_atr_fraction)
    )
    previous_down = (
        (x.trend_atr.shift(1) <= -rules.minimum_trend_atr)
        & (x.close.shift(1) < x.prior_low.shift(1))
        & (x.flow.shift(1) <= -rules.minimum_flow)
        & x.atr_fraction.shift(1).between(rules.min_atr_fraction, rules.max_atr_fraction)
    )
    x["failed_up_breakout"] = (
        previous_up
        & (x.close < x.prior_high.shift(1))
        & (x.close < x.open)
        & (x.flow <= -rules.minimum_flow)
    )
    x["failed_down_breakout"] = (
        previous_down
        & (x.close > x.prior_low.shift(1))
        & (x.close > x.open)
        & (x.flow >= rules.minimum_flow)
    )
    x["rejection_level"] = np.where(
        previous_up, x.prior_high.shift(1), np.where(previous_down, x.prior_low.shift(1), np.nan)
    )
    # Previous completed observations allow a later bar to confirm a reversal.
    # No future bar or intrabar high/low is used to authorize an entry.
    for key in ("trend_atr", "close", "fast", "flow", "atr_fraction", "prior_high", "prior_low"):
        x["previous_" + key] = x[key].shift(1)
    return path_features(x, 4)


def path_features(x: pd.DataFrame, bars: int) -> pd.DataFrame:
    """One-hour path efficiency and direction changes from completed candles."""
    delta = x.close.diff()
    travel = delta.abs().rolling(bars).sum()
    x["path_efficiency_1h"] = (x.close - x.close.shift(bars)).abs() / travel.replace(0, np.nan)
    x.loc[travel == 0, "path_efficiency_1h"] = 0.0
    x["direction_changes_1h"] = (delta * delta.shift(1) < 0).astype(float).rolling(bars - 1).sum()
    return x


def choose(rows: dict[str, dict[str, Any]], s: Settings, rules: Rules = RULES) -> list[str]:
    from .learning_replay import SYMBOLS as researched_symbols

    candidates = []
    for symbol, row in rows.items():
        if symbol == "BTCUSDT":
            continue
        if s.simple_entry_profile.startswith("momentum") and s.simple_exit_policy != "fixed_roe" and symbol not in researched_symbols:
            continue
        values = [row.get(k, math.nan) for k in ("score", "atr_fraction", "daily_volume")]
        if not all(math.isfinite(float(v)) for v in values):
            continue
        if symbol in s.denylist or row["daily_volume"] < s.min_daily_quote_volume:
            continue
        if not rules.min_atr_fraction <= row["atr_fraction"] <= rules.max_atr_fraction:
            continue
        if s.simple_btc_reference_enabled and row.get("btc_pair_valid") is not True:
            continue
        candidates.append(symbol)
    # First bound the pool using trailing liquidity, then rank tradeability.
    pool = sorted(candidates, key=lambda k: (-float(rows[k]["daily_volume"]), k))[
        : s.simple_scan_limit
    ]
    if s.simple_entry_profile.startswith("momentum"):
        from .momentum import classify

        cost = s.fee_rate + (s.slippage_bps + rules.assumed_half_spread_bps) / 10000
        ranked = [(classify(rows[symbol], cost, rules), symbol) for symbol in pool]
        return [symbol for (_, side, _), symbol in sorted(ranked, key=lambda v: (-v[0][2], v[1])) if side][:s.simple_selected_count]
    return sorted(
        pool,
        key=lambda k: (
            -float(rows[k]["score"])
            * (
                float(rows[k].get("btc_reference_score", 0))
                if s.simple_btc_reference_enabled
                else 1
            ),
            k,
        ),
    )[: s.simple_selected_count]


def entry(
    row: dict[str, Any],
    one_way_cost: float,
    mode: SimpleEntryMode = "trend",
    rules: Rules = RULES,
) -> tuple[int, str]:
    strategy_name(mode, rules)
    keys = ("trend_atr", "flow", "atr_fraction", "close", "prior_high", "prior_low")
    if not all(math.isfinite(float(row.get(k, math.nan))) for k in keys):
        return 0, "insufficient closed-candle history"
    if not rules.min_atr_fraction <= row["atr_fraction"] <= rules.max_atr_fraction:
        return 0, "volatility outside the permitted range"
    cost_stop = (rules.maximum_stop_fraction if rules.minimum_stop_fraction == rules.maximum_stop_fraction
                 else min(rules.maximum_stop_fraction, rules.stop_atr * row["atr_fraction"]))
    if (
        cost_stop
        <= 2 * one_way_cost + 0.0035
    ):
        return 0, "price range too small relative to assumed trading costs"
    if mode == "reverse":
        direction, reason = entry(row, one_way_cost, rules=rules)
        if not direction:
            return 0, reason
        side = "SHORT" if direction > 0 else "LONG"
        return (
            -direction,
            f"{side}: reversal experiment takes the opposite side of the original breakout; reversion is unproven",
        )
    if mode == "failed_breakout":
        if not math.isfinite(float(row.get("rejection_level", math.nan))):
            return 0, "waiting for a completed breakout followed by rejection"
        if row.get("failed_up_breakout") is True:
            return (
                -1,
                "SHORT: earlier upward breakout failed, price returned below its level and selling flow confirms rejection",
            )
        if row.get("failed_down_breakout") is True:
            return (
                1,
                "LONG: earlier downward breakout failed, price returned above its level and buying flow confirms rejection",
            )
        return 0, "waiting for a completed breakout followed by rejection"
    if rules.entry_style == "trend_follow":
        if not math.isfinite(float(row.get("fast", math.nan))):
            return 0, "insufficient trend-following history"
        up = row["close"] > row["fast"]
        down = row["close"] < row["fast"]
        trigger = "price on the trend side of its fast average"
    else:
        up = row["close"] > row["prior_high"]
        down = row["close"] < row["prior_low"]
        trigger = "breakout through the prior range"
    if (
        row["trend_atr"] >= rules.minimum_trend_atr
        and up
        and row["flow"] >= rules.minimum_flow
        and rules.allowed_side != "short"
    ):
        return 1, f"LONG: upward trend, {trigger}, buying flow confirms"
    if (
        row["trend_atr"] <= -rules.minimum_trend_atr
        and down
        and row["flow"] <= -rules.minimum_flow
        and rules.allowed_side != "long"
    ):
        return (
            -1,
            f"SHORT: downward trend, {trigger}, selling flow confirms",
        )
    return 0, "waiting for a trend breakout confirmed by trading flow"


def opposite_entry(
    row: dict[str, Any], one_way_cost: float, rules: Rules = RULES
) -> tuple[int, str, float | None]:
    """Fade a completed failed breakout or confirmed break of the old trend's structure."""
    waiting = "opposite waiting for a failed breakout or confirmed structure reversal"
    keys = (
        "open", "close", "fast", "flow", "atr_fraction", "trend_atr", "prior_high", "prior_low",
        "previous_trend_atr", "previous_close", "previous_fast", "previous_flow",
        "previous_atr_fraction", "previous_prior_high", "previous_prior_low",
    )
    if row.get("entry_timeframe", "15m") not in {"5m", "15m"}:
        return 0, "opposite confirmation requires completed 5- or 15-minute candles", None
    if not all(math.isfinite(float(row.get(key, math.nan))) for key in keys):
        return 0, waiting + "; completed setup history missing", None
    if not rules.min_atr_fraction <= row["atr_fraction"] <= rules.max_atr_fraction:
        return 0, "volatility outside the permitted range", None
    if min(rules.maximum_stop_fraction, rules.stop_atr * row["atr_fraction"]) <= 2 * one_way_cost + 0.0035:
        return 0, "price range too small relative to assumed trading costs", None
    if not rules.min_atr_fraction <= row["previous_atr_fraction"] <= rules.max_atr_fraction:
        return 0, waiting, None
    for old_side in (1, -1):
        side = -old_side
        if (
            old_side * row["previous_trend_atr"] < rules.minimum_trend_atr
            or old_side * row["previous_flow"] < rules.minimum_flow
            or side * row["flow"] < rules.minimum_flow
            or side * (row["close"] - row["open"]) <= 0
            or (side > 0 and rules.allowed_side == "short")
            or (side < 0 and rules.allowed_side == "long")
        ):
            continue
        breakout = row["previous_prior_high" if old_side > 0 else "previous_prior_low"]
        if old_side * (row["previous_close"] - breakout) > 0 and side * (row["close"] - breakout) > 0:
            return side, "Opposite: previous completed breakout failed; closed rejection and reversed flow confirm", float(breakout)
        structure = row["prior_low" if old_side > 0 else "prior_high"]
        if (
            old_side * (row["previous_close"] - row["previous_fast"]) > 0
            and side * (row["close"] - structure) > 0
            and side * (row["close"] - row["fast"]) > 0
        ):
            return side, "Opposite: closed break of prior range and fast average confirms structure reversal with reversed flow", float(structure)
    return 0, waiting, None


def exit_reason(
    position: dict[str, Any],
    mark: float,
    now_ms: int,
    row: dict[str, Any] | None,
    rules: Rules = RULES,
) -> str | None:
    if position.get("exit_policy") == "fixed_roe":
        from .fixed_roe import MAX_HOLD_MINUTES, reason

        bracket = reason(position, mark)
        if bracket is None and now_ms - int(position["opened_ms"]) >= MAX_HOLD_MINUTES * 60_000:
            return f"{MAX_HOLD_MINUTES}-minute holding limit reached"
        return bracket
    side = int(position["side"])
    if side * (mark - float(position["stop_price"])) <= 0:
        return "protective stop or volatility trailing stop reached"
    hold = min(float(position.get("max_hold_hours", rules.maximum_hold_bars / 4)), rules.maximum_hold_bars / 4)
    if now_ms - int(position["opened_ms"]) >= hold * 3_600_000:
        return f"{hold:g}-hour holding limit reached"
    if row is not None and math.isfinite(float(row.get("trend_atr", math.nan))):
        decision = int(position.get("decision_side", side))
        mode = position.get("entry_mode", "trend")
        if position.get("opposite_confirmation_version") == 1:
            # The confirmed reversal is the thesis. Its old trend ending is
            # favorable and must not close the new opposite position.
            if side * (float(row["close"]) - float(position["opposite_level"])) <= 0:
                return "opposite reversal invalidated: price reclaimed the confirmation level"
        elif mode == "failed_breakout":
            if decision * (float(row["close"]) - float(position["rejection_level"])) <= 0:
                return "failed-breakout thesis invalidated: price reclaimed the breakout level"
        elif position.get("momentum_exit_version") == 1:
            from .momentum import reversal

            if reversal(position, row):
                return "momentum trend reversed on two completed candles"
        elif (decision if mode == "trend" else -decision) * float(row["trend_atr"]) < 0:
            return (
                (
                    "recent trend reversed against the position"
                    if decision == side
                    else "recent trend reversed against the original entry decision"
                )
                if mode == "trend"
                else "original breakout trend ended; reversal experiment exit"
            )
    return None


def tighten_stop(position: dict[str, Any], mark: float, atr: float, rules: Rules = RULES) -> float:
    """Never loosen a stop. Activate trailing after the initial planned stop distance is earned."""
    old = float(position["stop_price"])
    if position.get("exit_policy") == "fixed_roe":
        return old
    initial = float(position["initial_stop_distance"])
    side = int(position["side"])
    if (
        not math.isfinite(atr)
        or atr <= 0
        or side * (mark - float(position["entry_price"])) < initial
    ):
        return old
    candidate = mark - side * rules.trailing_atr * atr
    return max(old, candidate) if side > 0 else min(old, candidate)
