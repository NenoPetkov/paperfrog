from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import time
from decimal import Decimal
from typing import Any

import uvicorn

from paperfrog.data.lake import Lake
from paperfrog.domain.types import Quote, SafeError, State
from paperfrog.exchange.binance import BinanceAdapter
from paperfrog.monitoring.health import health_app
from paperfrog.paper.broker import PaperBroker
from paperfrog.settings import Settings
from paperfrog.storage.database import Store
from paperfrog.storage.lock import InstanceLock
from paperfrog.telegram.control import Controls, Telegram
from paperfrog.telegram.events import EventNotifications
from paperfrog.telegram.formatting import positions_text, status_text

from . import confidence, learning, learning_replay, rotation
from .adaptive import Advisor, enrich, request_limit
from .analysis import refresh_reports
from .authorization import directory, verify_simple_arm
from .bitcoin import BTC, MINUTE_BARS, MINUTE_MS, closed_reference, fast_reference, pair_features
from .blockers import explain
from .data import candles, funding, normalize, quote_snapshot, scan
from .engine import Engine
from .fixed_roe import MAX_HOLD_MINUTES
from .live_broker import LiveBroker
from .market_trend import day_context, market_context
from .market_trend import entry_gate as market_entry_gate
from .minute import HISTORY_BARS, MOMENTUM_HISTORY_BARS
from .minute import direction as minute_direction
from .minute import frame as minute_frame
from .momentum import EARLY_VERSION, policy_rules, timing_veto
from .selection import full_universe, select_best
from .strategy import BAR_MS, choose, execution_rules, indicators, require_execution, strategy_name


class SimpleService:
    def __init__(self, s: Settings):
        require_execution(s)
        if s.simple_ai_enabled and not s.openai_api_key.get_secret_value():
            raise SafeError("adaptive AI requires a locally configured OpenAI API key")
        self.s = s
        self.rules = execution_rules(s)
        self.directory = directory(s)
        self.store = Store(self.directory / "paperfrog.sqlite")
        self.advisor = Advisor(s, self.store, clock=self.now_ms) if s.simple_ai_enabled else None
        self.lake = Lake(
            s.data_dir / ("simple-testnet" if s.trading_mode == "testnet" else "simple")
        )
        self.exchange = BinanceAdapter(s)
        self.engine: Engine | None = None
        self.rows: dict[str, dict[str, Any]] = {}
        self.held_rows: dict[str, dict[str, Any]] = {}
        self.context_rows: dict[str, dict[str, Any]] = {}
        self.minute_frames: dict[str, Any] = {}
        self.selected: list[str] = []
        self.crisis = True
        self.scan_complete = False
        self.initial_scan_deadline = time.monotonic() + s.market_stale_seconds
        self.stop = asyncio.Event()
        self.mutex = asyncio.Lock()
        self.controls = Controls(
            s,
            self.store,
            self.resume,
            self.flatten,
            self.status,
            force_resume=self.refuse_force,
            strategy=self.strategy_control,
        )
        self.telegram = (
            Telegram(s, self.store, self.controls)
            if s.telegram_bot_token.get_secret_value()
            else None
        )
        self.auto_start = True

    @property
    def entry_timeframe(self) -> str:
        return rotation.timeframe(self.store, self.s)

    @property
    def entry_bar_ms(self) -> int:
        return {"1m": 60_000, "5m": 300_000, "8m": 480_000, "15m": BAR_MS}[self.entry_timeframe]

    def now_ms(self) -> int:
        """Use Binance's synchronized UTC clock when checking exchange timestamps."""
        return int(time.time() * 1000) + self.exchange.offset_ms

    def require_resume_market(self) -> None:
        if self.engine is None:
            raise SafeError("execution engine is not ready")
        if self.crisis:
            raise SafeError("BTC crisis gate active or reference scan unavailable")
        if not self.selected:
            raise SafeError("no eligible coins in the latest scan; waiting for a qualifying setup")
        now = self.now_ms()
        if any(
            not 0
            <= now - self.rows.get(symbol, {}).get("timestamp_ms", 0)
            < self.entry_bar_ms
            for symbol in self.selected
        ):
            raise SafeError("closed-candle scan is missing, expired or future-dated")

    async def resume(self) -> None:
        await self.resume_operator(force=False)

    async def refuse_force(self) -> None:
        await self.resume_operator(force=True)

    async def resume_operator(self, *, force: bool) -> None:
        async with self.mutex:
            if self.engine is None:
                raise SafeError("execution engine is not ready")
            if not force:
                self.require_resume_market()
            await self.engine.resume(
                self.now_ms(),
                override_locks=True,
                override_resume_market_checks=force,
                before_reset=None if force else self.require_resume_market,
            )
            self.auto_start = False

    async def flatten(self, operation: str) -> bool:
        async with self.mutex:
            if self.engine is None:
                return False
            self.auto_start = False
            self.store.put("manual_lock", True)
            self.store.transition(State.PAUSED, "operator requested closing all positions")
            for symbol in list(self.engine.positions()):
                await self.engine.close(symbol, self.now_ms(), "operator requested flatten")
            return not await self.engine.broker.positions()

    async def strategy_control(self, choice: str | None) -> str:
        async with self.mutex:
            if self.s.simple_entry_profile.startswith("momentum") and choice not in {None, "current"}:
                raise SafeError("momentum profile uses fixed A/B/C selection; automatic and opposite modes are unavailable")
            if choice is not None:
                if self.engine is None:
                    raise SafeError("execution engine is not ready")
                if choice in {"auto", "auto-active"} and (self.s.simple_ai_enabled or self.s.simple_entry_mode != "trend" or not self.s.simple_market_trend_enabled):
                    raise SafeError("historical auto requires trend mode, market context and AI disabled")
                rotation.configure(self.store, choice, self.now_ms())
            description = rotation.describe(self.store, self.s.display_timezone)
            if self.s.simple_confidence_enabled:
                result = confidence.state(self.store)
                description += (
                    f"\nConfidence: {result['wins']} wins / {result['losses']} losses / "
                    f"{result['breakevens']} breakevens; win streak {result['streak']}."
                    f"\nProfit runner activates at {confidence.target(self.store):.2%} net of entry notional; retains 50% of peak net gain. "
                    f"Awaiting verified accounting: {len(result['pending'])}."
                )
            return description

    async def status(self, command: str) -> str:
        positions = (
            self.engine.positions() if self.engine else self.store.get("simple_positions", {})
        )
        if command == "/status":
            policy = "\n" + rotation.describe(self.store, self.s.display_timezone) if rotation.streak_enabled(self.store) else ""
            return status_text(self.store.get("state", State.BOOTING), positions) + policy
        if command == "/positions":
            return positions_text(positions)
        return await self.diagnostics(command)

    async def diagnostics(self, command: str) -> str:
        armed = False
        if self.s.trading_mode == "live":
            with contextlib.suppress(SafeError):
                armed = verify_simple_arm(self.s)
        if command == "/why":
            return await asyncio.to_thread(
                explain, self.s, self.store, self.now_ms(), self.crisis, armed
            )
        if command == "/positions":
            return json.dumps(self.engine.positions() if self.engine else {})
        if command == "/last_signal":
            return json.dumps(self.store.get("last_signal", {"reason": "no qualifying candidate"}))
        if command == "/orders":
            return json.dumps(
                [
                    {"symbol": r["symbol"], "state": r["state"]}
                    for r in self.store.rows("orders", 10)
                ]
            )
        return json.dumps(
            {
                "mode": self.s.trading_mode,
                "account_mode": self.s.futures_account_mode,
                "strategy": ("adaptive-ai-v1+" if self.s.simple_ai_enabled else "")
                + strategy_name(self.s.simple_entry_mode, self.rules)
                + (
                    ("+streak-inverse-v1" if rotation.streak_enabled(self.store) else rotation.VERSION)
                    if rotation.selection(self.store)["active"] == "opposite"
                    else ""
                ),
                "strategy_rotation": rotation.selection(self.store),
                "strategy_scope": "consecutive_results" if rotation.streak_enabled(self.store) else "per_trade" if rotation.selection(self.store)["auto"] else "manual",
                "historical_learning": self.store.get(learning.KEY, {}),
                "learning_research": self.store.get("simple_learning_research", {}),
                "holding_limit_hours": (
                    MAX_HOLD_MINUTES / 60
                    if self.s.simple_exit_policy == "fixed_roe"
                    else rotation.hold_hours(self.store, self.s)
                ),
                "gross_margin_targets": {"profit": rotation.parameters(self.store)["profit_roe"] if rotation.streak_enabled(self.store) else 0.05, "loss": -rotation.parameters(self.store)["stop_roe"] if rotation.streak_enabled(self.store) else -0.05, "leverage": 2} if self.s.simple_exit_policy == "fixed_roe" else None,
                "streak_policy": rotation.parameters(self.store),
                "confidence": {
                    **confidence.state(self.store),
                    "enabled": self.s.simple_confidence_enabled,
                    "target_fraction": confidence.target(self.store),
                    "exit_policy": "net_profit_runner",
                    "retained_peak_fraction": 0.5,
                },
                "entry_mode": self.s.simple_entry_mode,
                "entry_profile": self.s.simple_entry_profile,
                "exit_policy": self.s.simple_exit_policy,
                "candidate_ranking": self.store.get("simple_candidate_ranking"),
                "momentum_timing": self.store.get("simple_momentum_timing"),
                "entry_timeframe": self.entry_timeframe,
                "ai_review_minutes": self.s.simple_ai_review_minutes if self.s.simple_ai_enabled else None,
                "risk_context_timeframe": "15m",
                "loaded_settings": self.s.simple_parameters(),
                "breakout_minutes": 5 * self.entry_bar_ms // MINUTE_MS
                if self.entry_timeframe in {"1m", "5m", "8m"}
                else self.rules.breakout_bars * BAR_MS // 60000,
                "state": self.store.get("state"),
                "scan_pool_count": len(self.store.get("simple_pool", [])),
                "momentum_entry_policy": "bidirectional_streak" if rotation.streak_enabled(self.store) else self.s.simple_momentum_entry_policy,
                "selected": self.selected,
                "open_positions": list(self.engine.positions()) if self.engine else [],
                "equity": self.store.get("anchors", {}).get("equity"),
                "loss_lock": self.store.get("risk_lock"),
                "daily_entry_cap": self.s.max_strategy_entries_per_day,
                "per_coin_daily_cap": self.s.max_entries_per_symbol_per_day,
                "live_permitted": armed,
                "live_armed": armed,
                "research_requirements": "waived_by_operator"
                if self.s.simple_live_research_waiver
                else "required",
                "profitability": "unproven",
                "market_trend": {
                    "enabled": self.s.simple_market_trend_enabled,
                    "context": self.store.get("simple_market_trend"),
                    "policy": "coin 4h return, regression, mean and 1h trend must align; current requires aligned market breadth and BTC/ETH; opposite also accepts a verified MIXED market",
                    "mixed_entries_allowed": rotation.selection(self.store)["auto"] or rotation.selection(self.store)["active"] == "opposite",
                },
                "daily_analysis": {
                    "directory": str(
                        self.s.reports_dir / ("simple-" + self.s.trading_mode) / "daily"
                    ),
                    "timezone": "UTC",
                    "status": self.store.get("simple_daily_analysis_status", "pending"),
                },
                "adaptive_ai": {
                    "enabled": self.s.simple_ai_enabled,
                    "review_minutes": self.s.simple_ai_review_minutes,
                    "max_requests_per_utc_day": request_limit(self.s),
                    "model": self.s.openai_primary_model if self.s.simple_ai_enabled else None,
                    "status": self.store.get("simple_ai_status"),
                    "last_review": self.store.get("simple_ai_active"),
                    "last_usage": self.store.get("simple_ai_last_usage"),
                    "learning": "persisted context and scored forecasts; no model retraining",
                },
                "btc_reference": {
                    "enabled": self.s.simple_btc_reference_enabled,
                    "direction_policy": self.s.simple_btc_direction_policy,
                    "tradable": False,
                    "closed": self.store.get("simple_btc_closed"),
                    "fast": self.store.get("simple_btc_fast"),
                    "eligible_pairs": sum(
                        p.get("btc_pair_valid") is True
                        for p in self.store.get("simple_btc_pairs", {}).values()
                    ),
                    "role": "deterministic direction policy, shock checks and measured lag; independent of OpenAI",
                },
            }
        )

    async def research(self) -> None:
        last_boundary = -1
        while not self.stop.is_set():
            boundary = self.now_ms() // BAR_MS * BAR_MS
            if boundary == last_boundary:
                await asyncio.sleep(2)
                continue
            try:
                await self.exchange.sync_time()
                snapshot = await scan(self.exchange, self.s)
                semaphore = asyncio.Semaphore(3)
                held = list(self.engine.positions()) if self.engine else []
                pool = list(dict.fromkeys([*snapshot["symbols"], *held, "BTCUSDT", "ETHUSDT"]))

                async def one(
                    symbol: str, boundary: int = boundary, semaphore: asyncio.Semaphore = semaphore
                ) -> tuple[str, dict[str, Any] | None, bool, Any]:
                    async with semaphore:
                        try:
                            frame = await asyncio.to_thread(
                                indicators,
                                await candles(
                                    self.exchange,
                                    self.lake,
                                    symbol,
                                    boundary - (self.rules.warmup_bars + 96) * BAR_MS,
                                    boundary,
                                ),
                                self.rules,
                            )
                            if rotation.streak_enabled(self.store) or rotation.selection(self.store)["auto"] or self.advisor is not None or self.entry_timeframe in {
                                "1m",
                                "5m",
                                "8m",
                            }:
                                frame = await asyncio.to_thread(enrich, frame)
                            row = {str(k): v for k, v in frame.iloc[-1].to_dict().items()}
                            if self.s.simple_market_trend_enabled or self.s.simple_entry_profile.startswith("momentum"):
                                row.update(await asyncio.to_thread(day_context, frame, boundary))
                                for key, value in row.items():
                                    if key.startswith("day_"):
                                        frame.loc[frame.index[-1], key] = value
                            blocked = False
                            if symbol == "BTCUSDT":
                                blocked = (
                                    abs(float(frame.close.pct_change().iloc[-1])) >= 0.04
                                    or abs(float(frame.close.pct_change(4).iloc[-1])) >= 0.07
                                )
                            return symbol, row, blocked, frame
                        except (SafeError, ValueError, KeyError):
                            return symbol, None, symbol == "BTCUSDT", None

                observations = await asyncio.gather(*(one(symbol) for symbol in pool))
                rows = {symbol: row for symbol, row, _, _ in observations if row is not None}
                market = None
                if self.s.simple_market_trend_enabled:
                    try:
                        market = market_context(rows, snapshot["symbols"], boundary)
                        market["config_hash"] = self.s.config_hash
                    except SafeError:
                        # Publish unavailability rather than retaining an old permission.
                        market = None
                reference: dict[str, Any] | None = None
                pairs: dict[str, dict[str, Any]] = {}
                if self.s.simple_btc_reference_enabled:
                    frames = {
                        symbol: frame for symbol, _, _, frame in observations if frame is not None
                    }

                    def context(
                        data: dict[str, Any], asof_ms: int
                    ) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
                        btc = data.get(BTC)
                        if btc is None:
                            return None, {}
                        return closed_reference(btc, self.rules), {
                            symbol: pair_features(frame, btc, asof_ms)
                            for symbol, frame in data.items()
                            if symbol != BTC
                        }

                    reference, pairs = await asyncio.to_thread(context, frames, boundary)
                    for symbol, row in rows.items():
                        if symbol != BTC:
                            row.update(pairs.get(symbol, {"btc_pair_valid": False}))
                async with self.mutex:
                    previous_timeframe = self.entry_timeframe
                    if rotation.selection(self.store)["auto"]:
                        learning.review(self.store, self.s, market, self.now_ms())
                    if previous_timeframe != self.entry_timeframe:
                        self.held_rows.update({symbol: row for symbol, row in self.rows.items()
                                               if self.engine and symbol in self.engine.positions()
                                               and row.get("entry_timeframe") == self.engine.positions()[symbol].get("entry_timeframe")})
                        self.rows, self.minute_frames, self.selected = {}, {}, []
                        self.store.put("simple_selected", [])
                        self.scan_complete = False
                    if self.s.simple_market_trend_enabled:
                        self.store.put("simple_market_trend", market)
                        self.store.audit(
                            "simple_market_trend",
                            market or {"status": "unavailable", "asof_ms": boundary},
                        )
                    if self.s.simple_btc_reference_enabled:
                        self.store.put(
                            "simple_btc_closed",
                            {
                                **reference,
                                "config_hash": self.s.config_hash,
                            }
                            if reference
                            else None,
                        )
                        self.store.put("simple_btc_pairs", pairs)
                    self.context_rows = rows
                    if self.entry_timeframe == "15m" and not rotation.streak_enabled(self.store):
                        self.rows = rows
                    self.crisis = "BTCUSDT" not in rows or any(
                        blocked for _, _, blocked, _ in observations
                    )
                    automatic = rotation.selection(self.store)["auto"]
                    context_selected = [] if rotation.streak_enabled(self.store) else choose(
                        {
                            symbol: rows[symbol]
                            for symbol in snapshot["symbols"]
                            if symbol in rows
                            and (not automatic or symbol in learning_replay.SYMBOLS)
                            and (
                                not self.s.simple_market_trend_enabled
                                or any(
                                    market_entry_gate(
                                        self.s, self.store, rows[symbol], side, self.now_ms(),
                                        "opposite" if automatic else None
                                    )
                                    is None
                                    for side in (-1, 1)
                                )
                            )
                        },
                        self.s,
                        self.rules,
                    )
                    if self.entry_timeframe == "15m" and not rotation.streak_enabled(self.store):
                        self.selected = context_selected
                        self.store.put("simple_selected", self.selected)
                    self.store.put("simple_pool", snapshot["symbols"])
                    self.store.put("simple_scan_at_ms", int(time.time() * 1000))
                    self.store.audit(
                        "simple_selection"
                        if self.entry_timeframe == "15m" and not rotation.streak_enabled(self.store)
                        else "simple_risk_context",
                        {
                            "asof_ms": boundary,
                            "entry_timeframe": "15m",
                            "trend_hours": 4,
                            "confirmation_hours": 1,
                            "pool_size": len(snapshot["symbols"]),
                            "usable_size": len(rows),
                            "selected": context_selected,
                            "selection": "recent trailing liquidity, stable volatility and trend strength",
                            "execution_mode": self.s.trading_mode,
                        },
                    )
                    if self.entry_timeframe == "15m" and not rotation.streak_enabled(self.store):
                        self.scan_complete = True
                last_boundary = boundary
                if self.advisor is not None and self.entry_timeframe == "15m":
                    await self.advisor.review(
                        {
                            symbol: frame
                            for symbol, _, _, frame in observations
                            if frame is not None
                        },
                        list(self.selected),
                        boundary,
                    )
            except (SafeError, ValueError, OSError, KeyError) as exc:
                self.store.audit("simple_scan_degraded", {"reason": type(exc).__name__})
                await asyncio.sleep(10)

    async def entry_frame(
        self, symbol: str, timeframe: str, boundary: int, context: dict[str, Any]
    ) -> Any:
        interval_ms = {"1m": MINUTE_MS, "5m": 5 * MINUTE_MS, "8m": 8 * MINUTE_MS, "15m": BAR_MS}[timeframe]
        early_momentum = timeframe in {"5m", "15m"} and self.rules.version == EARLY_VERSION
        bars = MOMENTUM_HISTORY_BARS if early_momentum else HISTORY_BARS
        async with asyncio.timeout(12):
            raw = await self.exchange.request(
                "GET",
                "/fapi/v1/klines",
                {
                    "symbol": symbol,
                    "interval": "1m" if timeframe == "8m" else timeframe,
                    "limit": HISTORY_BARS * 8 if timeframe == "8m" else bars,
                    "startTime": boundary - bars * interval_ms,
                    "endTime": boundary - 1,
                },
            )
        data = await asyncio.to_thread(minute_frame, raw, context, boundary, timeframe, early_momentum=early_momentum)
        columns = [
            "timestamp_ms",
            "open_ms",
            "open",
            "high",
            "low",
            "close",
            "quote_volume",
            "taker_buy_quote",
        ]
        if timeframe == "8m":
            # Archive the exact minute evidence, appending only newly available rows.
            source = normalize(raw, boundary, MINUTE_MS)
            key = "simple_8m_source_saved:" + symbol
            source = source[source.timestamp_ms > self.store.get(key, 0)]
            await asyncio.to_thread(
                self.lake.append, "perp_1m", symbol, source, "binance_simple_closed_minute_klines"
            )
            self.store.put(key, boundary)
        archived = data[columns].copy()
        archived.attrs = {}
        await asyncio.to_thread(
            self.lake.append,
            "perp_" + timeframe,
            symbol,
            archived,
            "binance_simple_aggregated_1m_klines"
            if timeframe == "8m"
            else "binance_simple_closed_minute_klines",
        )
        return data

    async def refresh_held_minutes(self) -> None:
        """Keep existing positions on their recorded candle timeframe after a switch."""
        positions = self.engine.positions() if self.engine else {}
        held = {
            symbol: trade
            for symbol, trade in positions.items()
            if trade.get("entry_timeframe") in {"1m", "5m", "8m"}
            and trade["entry_timeframe"] != self.entry_timeframe
        }
        self.held_rows = {symbol: row for symbol, row in self.held_rows.items() if symbol in held}

        async def one(symbol: str, trade: dict[str, Any]) -> None:
            timeframe = trade["entry_timeframe"]
            interval = {"1m": MINUTE_MS, "5m": 5 * MINUTE_MS, "8m": 8 * MINUTE_MS, "15m": BAR_MS}[timeframe]
            boundary = self.now_ms() // interval * interval
            if self.held_rows.get(symbol, {}).get("timestamp_ms") == boundary:
                return
            context = self.context_rows.get(symbol)
            if context is None or not 0 <= boundary - int(context.get("timestamp_ms", 0)) < BAR_MS:
                return
            try:
                data = await self.entry_frame(symbol, timeframe, boundary, context)
                if not 0 <= self.now_ms() - boundary < interval:
                    raise SafeError("original-timeframe monitoring scan expired")
                self.held_rows[symbol] = data.iloc[-1].to_dict()
            except (
                SafeError,
                ValueError,
                OSError,
                KeyError,
                TypeError,
                IndexError,
                TimeoutError,
            ) as exc:
                self.store.audit(
                    "simple_held_data_degraded",
                    {"symbol": symbol, "error_type": type(exc).__name__},
                )

        await asyncio.gather(*(one(symbol, trade) for symbol, trade in held.items()))

    async def held_research(self) -> None:
        while not self.stop.is_set():
            try:
                await self.refresh_held_minutes()
            except (
                SafeError,
                ValueError,
                OSError,
                KeyError,
                TypeError,
                IndexError,
                TimeoutError,
            ) as exc:
                self.store.audit("simple_held_data_degraded", {"error_type": type(exc).__name__})
            await asyncio.sleep(1)

    async def refresh_minutes(self, boundary: int) -> bool:
        """Rank the liquid pool on each configured entry-candle boundary."""
        interval_ms = self.entry_bar_ms
        timeframe = self.entry_timeframe
        strategy_epoch = rotation.selection(self.store)["epoch"]
        streak_revision = rotation.parameters(self.store)["revision"]
        if not self.context_rows:
            return False
        pool = list(
            dict.fromkeys(
                [
                    *self.store.get("simple_pool", []),
                    *(self.engine.positions() if self.engine else {}),
                ]
            )
        )
        if rotation.selection(self.store)["auto"]:
            held = self.engine.positions() if self.engine else {}
            pool = [symbol for symbol in pool if symbol in learning_replay.SYMBOLS or symbol in held]
        contexts = self.context_rows
        context_at = int(contexts.get(BTC, {}).get("timestamp_ms", 0))
        if self.entry_timeframe == "8m" and boundary < context_at <= self.now_ms():
            # On a late start, the newest completed 15m context can be newer
            # than the last 8m bar. Wait for the next bar without using future
            # context or reporting ordinary readiness as an operational error.
            return False
        if context_at != boundary // BAR_MS * BAR_MS:
            # The quarter-hour scan completes shortly after its boundary. This
            # is normal synchronization, not a failed scan; retry the same bar.
            return False
        semaphore = asyncio.Semaphore(5)

        async def one(symbol: str) -> tuple[str, Any]:
            context = contexts.get(symbol)
            if context is None or symbol == BTC:
                return symbol, None
            async with semaphore:
                try:
                    data = await self.entry_frame(
                        symbol, timeframe, boundary, context
                    )
                    return symbol, data
                except (SafeError, ValueError, TypeError, KeyError, IndexError, TimeoutError):
                    return symbol, None

        observations = await asyncio.gather(*(one(symbol) for symbol in pool))
        if not 0 <= self.now_ms() - boundary < interval_ms:
            raise SafeError("entry-candle scan expired; new entries blocked")
        frames = {symbol: data for symbol, data in observations if data is not None}
        rows = {symbol: data.iloc[-1].to_dict() for symbol, data in frames.items()}
        eligible = {}
        trend_blocks = {}
        for symbol, row in rows.items():
            selected_strategy = self.engine.entry_selection(row, self.now_ms()) if self.engine else rotation.selection(self.store)
            if selected_strategy["active"] == "opposite" and not rotation.streak_enabled(self.store):
                from .strategy import opposite_entry
                actual, _, _ = opposite_entry(row, self.s.fee_rate + self.s.slippage_bps / 10000, self.rules)
                side = -actual
            else:
                side, _ = minute_direction(row, policy_rules(self.rules, self.store))
            if not side:
                continue
            reason = market_entry_gate(self.s, self.store, row, side, self.now_ms(), selected_strategy["active"])
            if reason:
                trend_blocks[symbol] = reason
            else:
                eligible[symbol] = row
        ranking = None
        best = None
        if full_universe(self.s):
            best, ranking = await select_best(self.s, self.store, self.exchange, rows, boundary, self.now_ms)
        async with self.mutex:
            strategy = rotation.selection(self.store)
            if (self.entry_timeframe != timeframe or strategy["epoch"] != strategy_epoch
                    or rotation.parameters(self.store)["revision"] != streak_revision):
                return False
            selected = best if best is not None else choose(eligible, self.s, self.rules)
            if ranking is not None:
                ranking.update(completed_ms=self.now_ms(), entry_timeframe=timeframe,
                               streak_revision=streak_revision)
                self.store.put("simple_candidate_ranking", ranking)
            self.rows, self.minute_frames, self.selected = rows, frames, selected
            # Missing observations immediately revoke dispatch permission for that symbol.
            for symbol in pool:
                self.store.put("simple_minute:" + symbol, rows.get(symbol))
            self.store.put("simple_selected", selected)
            self.store.put("simple_scan_at_ms", self.now_ms())
            if self.rules.version == EARLY_VERSION:
                self.store.put("simple_momentum_timing", {
                    "version": EARLY_VERSION, "asof_ms": boundary, "maximum_trend_age_minutes": 60,
                    "confirmation_minutes": [5, 15] if timeframe == "5m" else [15],
                    "blocked": {symbol: reason for symbol, row in rows.items()
                                if (reason := timing_veto(row, policy_rules(self.rules, self.store)))},
                    "selected": selected,
                })
            self.store.audit(
                "simple_selection",
                {
                    "asof_ms": boundary,
                    "entry_timeframe": self.entry_timeframe,
                    "trend_hours": 4,
                    "confirmation_hours": 1,
                    "pool_size": len(pool),
                    "usable_size": len(rows),
                    "selected": selected,
                    "selection": f"closed {self.entry_timeframe} EMA 5/20, aligned 1/3/5-bar slope and flow",
                    "execution_mode": self.s.trading_mode,
                    "market_trend": self.store.get("simple_market_trend")
                    if self.s.simple_market_trend_enabled
                    else None,
                    "day_trend_blocks": trend_blocks,
                    "strategy": strategy["active"],
                    "strategy_blocks": {},
                    "signals": {
                        symbol: {
                            key: rows[symbol][key]
                            for key in (
                                "close",
                                "trend_atr",
                                "flow",
                                *(
                                    f"return_{bars * interval_ms // MINUTE_MS}m"
                                    for bars in (1, 3, 5)
                                ),
                            )
                        }
                        for symbol in selected
                    },
                },
            )
            self.scan_complete = True
            return True

    async def minute_research(self) -> None:
        last_boundary = -1
        last_revision = -1
        while not self.stop.is_set():
            interval_ms = self.entry_bar_ms
            if self.entry_timeframe == "15m" and not rotation.streak_enabled(self.store):
                last_boundary = -1
                await asyncio.sleep(1)
                continue
            boundary = self.now_ms() // interval_ms * interval_ms
            revision = rotation.parameters(self.store)["revision"]
            if (boundary == last_boundary and revision == last_revision) or not self.context_rows:
                await asyncio.sleep(1)
                continue
            try:
                if await self.refresh_minutes(boundary):
                    last_boundary = boundary
                    last_revision = revision
                else:
                    await asyncio.sleep(1)
            except (SafeError, ValueError, OSError, KeyError) as exc:
                self.store.audit("simple_minute_degraded", {"error_type": type(exc).__name__})
                await asyncio.sleep(5)

    async def minute_ai_reviews(self) -> None:
        """Review fresh minute observations on the locally configured AI cadence."""
        last_boundary = -1
        while not self.stop.is_set():
            review_ms = self.s.simple_ai_review_bar_ms
            boundary = self.now_ms() // review_ms * review_ms
            frames = {
                symbol: data[data.timestamp_ms <= boundary]
                for symbol, data in self.minute_frames.items()
            }
            selected = [
                symbol
                for symbol in self.selected
                if (
                    symbol in frames
                    and len(frames[symbol]) >= 61
                    and int(frames[symbol].iloc[-1].timestamp_ms) == boundary
                )
            ]
            if boundary == last_boundary or not selected or self.advisor is None:
                await asyncio.sleep(1)
                continue
            await self.advisor.review(frames, selected, boundary)
            last_boundary = boundary

    async def bitcoin_reference(self) -> None:
        """Refresh the independent short-term BTC gate every closed minute."""
        last_boundary = -1
        while not self.stop.is_set():
            boundary = self.now_ms() // MINUTE_MS * MINUTE_MS
            if boundary == last_boundary:
                await asyncio.sleep(1)
                continue
            try:
                async with asyncio.timeout(12):
                    raw = await self.exchange.request(
                        "GET",
                        "/fapi/v1/klines",
                        {
                            "symbol": BTC,
                            "interval": "1m",
                            "limit": MINUTE_BARS,
                            "startTime": boundary - MINUTE_BARS * MINUTE_MS,
                            "endTime": boundary - 1,
                        },
                    )
                reference = await asyncio.to_thread(fast_reference, raw, boundary)
                if not 0 <= self.now_ms() - boundary < 2 * MINUTE_MS:
                    raise SafeError("BTC minute response expired")
                reference["config_hash"] = self.s.config_hash
                self.store.put("simple_btc_fast", reference)
                self.store.audit("simple_btc_fast", reference)
                last_boundary = boundary
            except (SafeError, ValueError, KeyError, TypeError, IndexError, TimeoutError) as exc:
                self.store.put("simple_btc_fast", None)
                self.store.audit("simple_btc_unavailable", {"error_type": type(exc).__name__})
                await asyncio.sleep(5)

    async def fetch_quote(self, symbol: str) -> Quote:
        return await quote_snapshot(self.exchange, symbol)

    def idle_scan_ready(self, now: int) -> bool:
        if self.selected or self.crisis or not self.scan_complete or not full_universe(self.s):
            return False
        ranking = self.store.get("simple_candidate_ranking", {})
        return bool(
            ranking.get("selected") == []
            and ranking.get("usable_size", 0) > 0
            and "fresh executable quote or filters unavailable" not in ranking.get("rejected", {}).values()
            and ranking.get("config_hash") == self.s.config_hash
            and ranking.get("entry_timeframe") == self.entry_timeframe
            and ranking.get("streak_revision") == rotation.parameters(self.store)["revision"]
            and 0 <= now - ranking.get("asof_ms", 0) < self.entry_bar_ms
            and 0 <= now - self.context_rows.get(BTC, {}).get("timestamp_ms", 0) < BAR_MS
        )

    async def monitor(self) -> None:
        while not self.stop.is_set():
            try:
                engine = self.engine
                if engine is None:
                    raise SafeError("simple engine unavailable")
                if isinstance(engine.broker, LiveBroker):
                    await engine.broker.refresh()
                    await engine.broker.refresh_funding(self.now_ms())
                    if self.store.get("state") == State.ERROR_SAFE:
                        async with self.mutex:
                            await engine.recover_execution()
                symbols = list(dict.fromkeys([*engine.positions(), *self.selected]))
                if not symbols and full_universe(self.s) and isinstance(engine.broker, LiveBroker):
                    symbols = [BTC]  # A real market quote for a flat monitor with no candidate.
                semaphore = asyncio.Semaphore(3)

                async def one(symbol: str, semaphore: asyncio.Semaphore = semaphore) -> Quote:
                    async with semaphore:
                        return await self.fetch_quote(symbol)

                quotes = await asyncio.gather(*(one(symbol) for symbol in symbols), return_exceptions=True)
                fetched = [q for q in quotes if isinstance(q, Quote)]
                quote_failure = next((q for q in quotes if isinstance(q, BaseException)), None)
                # Funding after downtime is resolved from actual settlements before fresh trading.
                pending_funding = []
                for symbol, trade in engine.positions().items():
                    if not isinstance(engine.broker, PaperBroker):
                        continue
                    now = self.now_ms()
                    last = int(
                        self.store.get("simple_funding_checked:" + symbol, trade["opened_ms"])
                    )
                    if now - last >= 60000:
                        await funding(
                            self.exchange,
                            self.lake,
                            symbol,
                            max(0, last - 60000),
                            now + 1,
                            allow_empty=True,
                        )
                        history = self.lake.read("funding", symbol)
                        if not history.empty:
                            for row in history[
                                history.timestamp_ms.between(trade["opened_ms"] + 1, now)
                            ].to_dict("records"):
                                pending_funding.append((symbol, row))
                        self.store.put("simple_funding_checked:" + symbol, now)
                async with self.mutex:
                    now = self.now_ms()
                    # Apply funding to holdings before an observed stop can close them.
                    for symbol, row in pending_funding:
                        engine.funding(
                            symbol,
                            int(row["timestamp_ms"]),
                            Decimal(str(row["funding_rate"])),
                            Decimal(str(row["mark"])),
                        )
                    for quote in fetched:
                        await engine.quote(quote, self.now_ms())
                    operation = self.store.get("local_flatten_request")
                    if operation:
                        self.auto_start = False
                        self.store.put("manual_lock", True)
                        self.store.transition(State.PAUSED, "local emergency close requested")
                        for symbol in list(engine.positions()):
                            await engine.close(symbol, now, "local emergency flatten requested")
                        if not await engine.broker.positions():
                            self.store.put("local_flatten_request", None)
                            self.store.audit("simple_flatten_verified", {"operation": operation})
                    if engine.positions() or self.selected or (symbols == [BTC] and self.scan_complete):
                        observed_scan = (
                            self.scan_complete or bool(self.rows) or bool(self.held_rows)
                        )
                        pending_original = any(
                            trade.get("entry_timeframe") in {"1m", "5m", "8m"}
                            and trade["entry_timeframe"] != self.entry_timeframe
                            and self.held_rows.get(symbol, {}).get("entry_timeframe")
                            != trade["entry_timeframe"]
                            for symbol, trade in engine.positions().items()
                        )
                        awaiting_initial_scan = (
                            not observed_scan or pending_original
                        ) and time.monotonic() < self.initial_scan_deadline
                        await engine.monitor(
                            self.now_ms(),
                            {
                                **self.context_rows,
                                **{
                                    symbol: {**row, "risk_context": self.context_rows.get(symbol)}
                                    for symbol, row in self.rows.items()
                                },
                                **{
                                    symbol: row
                                    for symbol, row in self.held_rows.items()
                                    if engine.positions().get(symbol, {}).get("entry_timeframe")
                                    == row.get("entry_timeframe")
                                },
                            },
                            self.crisis if observed_scan else False,
                            awaiting_initial_scan=awaiting_initial_scan,
                        )
                    if quote_failure is not None:
                        # Account for any confirmed exits above, but a failed market read
                        # cannot authorize a new entry or a transition back to RUNNING.
                        raise quote_failure
                    self.store.put("market_healthy_at", time.time() if fetched else 0)
                    now = self.now_ms()
                    fresh = (
                        bool(self.selected)
                        and not self.crisis
                        and all(
                            0
                            <= now - self.rows.get(symbol, {}).get("timestamp_ms", 0)
                            < self.entry_bar_ms
                            for symbol in self.selected
                        )
                        and all(
                            symbol in engine.broker.quotes
                            and 0
                            <= now - engine.broker.quotes[symbol].timestamp_ms
                            <= self.s.market_stale_seconds * 1000
                            for symbol in self.selected
                        )
                    )
                    idle = isinstance(engine.broker, LiveBroker) and self.idle_scan_ready(now)
                    if (
                        (self.auto_start or self.store.get("state") == State.DEGRADED)
                        and self.store.get("state") not in {State.ERROR_SAFE, State.RUNNING}
                        and (fresh or idle)
                        and not self.store.get("manual_lock")
                        and not self.store.get("risk_lock")
                    ):
                        await engine.resume(now, idle_market=idle)
                        self.auto_start = False
                    lock = self.store.get("risk_lock")
                    if (
                        lock
                        and lock.get("until") is not None
                        and lock["until"] * 1000 <= now
                        and fresh
                        and not self.store.get("manual_lock")
                    ):
                        await engine.resume(now)
                    if (
                        self.store.get("state") == State.RUNNING
                        and fresh
                        and not self.store.get("manual_lock")
                        and not self.store.get("local_flatten_request")
                    ):
                        for symbol in self.selected:
                            if self.store.get("state") != State.RUNNING:
                                break
                            try:
                                if isinstance(engine.broker, LiveBroker):
                                    await engine.broker.refresh()
                                await engine.enter(symbol, self.rows[symbol], self.now_ms())
                            except (SafeError, ValueError) as exc:
                                self.store.audit(
                                    "simple_entry_blocked",
                                    {
                                        "symbol": symbol,
                                        "reason": str(exc)
                                        if isinstance(exc, SafeError)
                                        else "sizing or filter validation",
                                    },
                                )
                    self.store.put("heartbeat", time.time())
                if self.s.simple_confidence_enabled and isinstance(engine.broker, LiveBroker):
                    await confidence.reconcile(self.s, self.store, self.exchange, self.now_ms())
            except (SafeError, ValueError, KeyError, OSError) as exc:
                self.exchange.entry_authorized = False
                reason = str(exc) if isinstance(exc, SafeError) else type(exc).__name__
                if (
                    not self.store.get("risk_lock")
                    and not self.store.get("manual_lock")
                    and self.store.get("state") != State.ERROR_SAFE
                ):
                    self.store.transition(State.DEGRADED, reason)
                self.store.put("market_healthy_at", 0)
                self.store.audit(
                    "simple_monitor_degraded",
                    {"reason": reason},
                )
                self.store.put("heartbeat", time.time())
            await asyncio.sleep(self.s.simple_poll_seconds)

    async def notifications(self) -> None:
        while True:
            if self.telegram:
                await EventNotifications(self.s, self.store, self.telegram).deliver()
            await asyncio.sleep(5)

    async def learning_research(self) -> None:
        last_refresh = 0
        while not self.stop.is_set():
            now = self.now_ms()
            if rotation.selection(self.store)["auto"] and now - last_refresh >= 3_600_000:
                try:
                    await learning_replay.refresh(self.exchange, self.store, self.s, now)
                    last_refresh = now
                except (SafeError, OSError, ValueError, KeyError) as exc:
                    self.store.audit("simple_learning_unavailable", {"error_type": type(exc).__name__})
                    last_refresh = now - 3_300_000
            await asyncio.sleep(5)

    async def daily_analysis(self) -> None:
        folder = self.s.reports_dir / ("simple-" + self.s.trading_mode) / "daily"
        while True:
            try:
                # Analysis runs off the execution loop and writes only local reports.
                trades = self.store.get("simple_closed", [])
                await asyncio.to_thread(refresh_reports, trades, folder, self.now_ms())
                self.store.put("simple_daily_analysis_status", "ready")
            except Exception as exc:
                # Optional reporting must not interrupt monitoring or hosted protection.
                # Exception text can contain private data; retain only its class.
                self.store.put("simple_daily_analysis_status", "unavailable")
                self.store.audit(
                    "simple_daily_analysis_unavailable", {"error_type": type(exc).__name__}
                )
            await asyncio.sleep(60)

    async def run(self, once: bool = False) -> None:
        with InstanceLock(self.directory):
            tasks: list[asyncio.Task[Any]] = []
            server: uvicorn.Server | None = None
            try:
                await self.exchange.sync_time()
                await self.exchange.exchange_info()
                live_broker = None
                if self.s.trading_mode != "paper":
                    if self.s.trading_mode == "live":
                        verify_simple_arm(self.s)
                    live_broker = LiveBroker(self.s, self.store, self.exchange)
                    await live_broker.preflight()
                self.engine = Engine(
                    self.s, self.store, self.exchange.filters, self.rules, broker=live_broker
                )
                rotation.initialize(self.store, self.engine.strategy, self.now_ms())
                if self.s.simple_entry_profile.startswith("momentum") and not rotation.streak_enabled(self.store):
                    state = rotation.selection(self.store)
                    if state["auto"] or state["active"] != "current":
                        rotation.configure(self.store, "current", self.now_ms())
                await self.engine.restore()
                self.store.put("operating_mode", self.s.trading_mode)
                self.store.put("simple_loaded_settings", self.s.simple_parameters())
                if not once:
                    self.store.audit("simple_process_started", {"mode": self.s.trading_mode})
                if live_broker is not None:
                    from datetime import UTC, datetime

                    self.engine.risk.anchors(float(live_broker.equity()), datetime.now(UTC))
                    self.store.audit(
                        "research_waiver", {"operator_waived": True, "profitability": "unproven"}
                    )
                if self.engine.positions():
                    self.auto_start = self.s.trading_mode != "paper"
                    if self.s.trading_mode == "paper":
                        self.store.put("manual_lock", True)
                if once:
                    print(await self.diagnostics("/status"))
                    return
                # Bind synchronously before tasks can place simulated entries or poll Telegram.
                import socket

                sock = socket.socket()
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(("127.0.0.1", self.s.health_port))
                except OSError:
                    sock.close()
                    raise SafeError(
                        "health port occupied; stop the old service before starting simple"
                    ) from None
                sock.listen(128)
                loop = asyncio.get_running_loop()
                for sig in (signal.SIGTERM, signal.SIGINT):
                    loop.add_signal_handler(sig, self.stop.set)
                app = health_app(self.store)

                @app.get("/simple")
                async def simple_status() -> dict[str, Any]:
                    return dict(json.loads(await self.diagnostics("/status")))

                server = uvicorn.Server(
                    uvicorn.Config(
                        app, host="127.0.0.1", port=self.s.health_port, log_level="warning"
                    )
                )
                tasks = [
                    asyncio.create_task(self.research(), name="market research"),
                    asyncio.create_task(self.monitor(), name="trade monitoring"),
                    asyncio.create_task(self.notifications(), name="Telegram notifications"),
                    asyncio.create_task(self.daily_analysis(), name="daily trade analysis"),
                    asyncio.create_task(server.serve(sockets=[sock]), name="health server"),
                ]
                if self.s.simple_btc_reference_enabled:
                    tasks.append(
                        asyncio.create_task(self.bitcoin_reference(), name="BTC minute reference")
                    )
                tasks.append(asyncio.create_task(self.minute_research(), name="short-interval entries"))
                tasks.append(asyncio.create_task(self.held_research(), name="original-timeframe monitoring"))
                if not rotation.streak_enabled(self.store):
                    tasks.append(asyncio.create_task(self.learning_research(), name="historical strategy research"))
                if self.advisor is not None and self.entry_timeframe != "15m":
                    tasks.append(asyncio.create_task(self.minute_ai_reviews(), name="AI entry policy"))
                if self.telegram:
                    tasks.append(
                        asyncio.create_task(self.telegram.poll(), name="Telegram commands")
                    )
                stop_task = asyncio.create_task(self.stop.wait())
                tasks.append(stop_task)
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if stop_task not in done:
                    failed = next(task for task in tasks if task in done)
                    error = None if failed.cancelled() else failed.exception()
                    detail = type(error).__name__ if error else "task exited"
                    self.store.transition(
                        State.ERROR_SAFE,
                        f"{failed.get_name()} stopped ({detail}); restart required",
                    )
                    self.store.put("manual_lock", True)
                    self.store.audit(
                        "simple_critical_task_stopped",
                        {
                            "action": "stop entries; supervisor restart required",
                            "task": failed.get_name(),
                            "error_type": detail,
                        },
                    )
            finally:
                self.store.transition(
                    State.PAUSED, "bot process stopped; hosted protection retained"
                )
                self.store.audit(
                    "simple_shutdown",
                    {"action": "entries paused; positions and hosted protection retained"},
                )
                if server:
                    server.should_exit = True
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                await self.exchange.close()
                if self.advisor is not None:
                    await self.advisor.close()
                if self.telegram:
                    if tasks:
                        with contextlib.suppress(SafeError, TimeoutError):
                            async with asyncio.timeout(3):
                                await EventNotifications(
                                    self.s, self.store, self.telegram
                                ).deliver()
                    await self.telegram.client.aclose()
                self.store.engine.dispose()
