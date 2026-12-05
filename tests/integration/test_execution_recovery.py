from dataclasses import replace
from decimal import Decimal

import httpx
import pytest
from test_execution import order
from test_simple_live import setup_engine

from paperfrog.domain.types import OrderNotFound, SafeError, State, UnknownOrder
from paperfrog.exchange.binance import BinanceAdapter
from paperfrog.settings import Settings
from paperfrog.simple.authorization import directory
from paperfrog.simple.service import SimpleService


@pytest.mark.parametrize("lookup_misses", [0, 1, 2, 3])
async def test_order_lookup_visibility_delay_never_repeats_submission(filters, lookup_misses):
    calls = []
    result = {
        "clientOrderId": "pf-first", "symbol": "SOLUSDT", "side": "BUY",
        "executedQty": "1", "avgPrice": "100", "status": "FILLED", "orderId": 101,
    }
    misses = lookup_misses

    def handle(request):
        nonlocal misses
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(200, json={**result, "avgPrice": "0"})
        assert request.url.params["origClientOrderId"] == "pf-first"
        if misses:
            misses -= 1
            return httpx.Response(400, json={"code": -2013})
        return httpx.Response(200, json=result)

    s = Settings(_env_file=None, trading_mode="testnet", binance_api_key="key", binance_api_secret="secret")
    adapter = BinanceAdapter(s, httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    adapter.filters = filters
    adapter.entry_authorized = True
    try:
        if lookup_misses == 3:
            with pytest.raises(OrderNotFound):
                await adapter.submit(order())
        else:
            fill = await adapter.submit(order())
            assert fill.quantity == 1 and fill.price == 100
        assert sum(method == "POST" for method, _ in calls) == 1
        assert sum(method == "GET" for method, _ in calls) == min(3, lookup_misses + 1)
    finally:
        await adapter.close()


async def test_resolved_unknown_close_recovers_and_runtime_resumes_without_operator(
    settings, store, filters, monkeypatch
):
    import paperfrog.simple.service as service_module

    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)
    try:
        await engine.enter("SOLUSDT", obs, now)
        sim.unknown_order = True
        with pytest.raises(UnknownOrder):
            await engine.close("SOLUSDT", now, "profit exit")
        assert store.get("state") == State.ERROR_SAFE
        assert store.get("simple_closing") and sim.quantity == 0
        before = sum(method == "POST" for method, _ in sim.calls)
        service = SimpleService(engine.s)
        service.store.engine.dispose()
        await service.exchange.close()
        service.store, service.engine, service.exchange = store, engine, adapter
        service.rows, service.selected, service.crisis = {"SOLUSDT": {**obs, "flow": 0}}, ["SOLUSDT"], False
        service.auto_start = False

        async def fetch_quote(symbol):
            return replace(engine.broker.quotes[symbol], timestamp_ms=service.now_ms())

        async def sleep(seconds):
            service.stop.set()

        monkeypatch.setattr(service, "fetch_quote", fetch_quote)
        monkeypatch.setattr(service_module.asyncio, "sleep", sleep)
        await service.monitor()
        assert store.get("state") == State.RUNNING
        assert not store.get("simple_closing") and not store.unresolved_orders()
        assert not engine.positions() and not store.get("live_stops")
        assert sum(method == "POST" for method, _ in sim.calls) == before
        assert len(store.get("simple_closed")) == 1
        assert sum(r["kind"] == "simple_execution_recovered" for r in store.rows("audit")) == 1
        assert not any(r["kind"] == "operator_risk_reset" for r in store.rows("audit"))
    finally:
        await adapter.close()


async def test_unknown_result_keeps_gate_closed_until_original_order_resolves(settings, store, filters, monkeypatch):
    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)
    try:
        await engine.enter("SOLUSDT", obs, now)
        sim.unknown_order = True
        with pytest.raises(UnknownOrder):
            await engine.close("SOLUSDT", now, "test exit")
        before = sum(method == "POST" for method, _ in sim.calls)
        sim.order_lookup_misses = 3
        with pytest.raises(SafeError, match="unresolved startup execution"):
            await engine.recover_execution()
        assert store.get("state") == State.ERROR_SAFE
        assert store.get("simple_closing") and store.unresolved_orders()
        calls = list(sim.calls)
        assert await engine.recover_execution() is False
        assert sim.calls == calls  # Backoff avoids hammering the exchange.
        import time

        after_backoff = time.time() + 15
        monkeypatch.setattr(time, "time", lambda: after_backoff)
        assert await engine.recover_execution() is True
        assert store.get("state") == State.DEGRADED
        assert not store.get("simple_closing") and not store.unresolved_orders()
        assert sum(method == "POST" for method, _ in sim.calls) == before
    finally:
        await adapter.close()


@pytest.mark.parametrize("lock", ["manual", "risk", "none"])
async def test_execution_recovery_preserves_financial_anchors_losses_and_locks(
    settings, store, filters, lock
):
    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)
    try:
        await engine.enter("SOLUSDT", obs, now)
        store.put("consecutive_losses", 2)
        store.put("loss_cooldown_step", 3)
        store.put("cooldown:OTHERUSDT", now / 1000 + 100)
        if lock == "manual":
            store.put("manual_lock", True)
        elif lock == "risk":
            store.put("risk_lock", {"state": State.HARD_RISK_LOCK, "until": None, "reason": "high_water"})
        keys = ["anchors", "risk_lock", "manual_lock", "consecutive_losses", "loss_cooldown_step", "cooldown:OTHERUSDT"]
        before = {key: store.get(key) for key in keys}
        posts = sum(method == "POST" for method, _ in sim.calls)
        store.transition(State.ERROR_SAFE, "temporary execution confirmation failed")
        assert await engine.recover_execution() is True
        assert {key: store.get(key) for key in keys} == before
        assert store.get("state") == {"manual": State.PAUSED, "risk": State.HARD_RISK_LOCK, "none": State.DEGRADED}[lock]
        assert store.get("live_stops")["SOLUSDT"]["state"] == "CONFIRMED"
        assert Decimal(engine.positions()["SOLUSDT"]["quantity"]) == sim.quantity
        assert sum(method == "POST" for method, _ in sim.calls) == posts
    finally:
        await adapter.close()


@pytest.mark.parametrize("fault", ["missing_stop", "external_stop", "quantity_mismatch", "disarmed"])
async def test_unverified_protection_account_or_authorization_cannot_auto_resume(
    settings, store, filters, fault
):
    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)
    try:
        await engine.enter("SOLUSDT", obs, now)
        if fault == "missing_stop":
            sim.stops.clear()
        elif fault == "external_stop":
            sim.stops["external"] = {"clientAlgoId": "external", "algoStatus": "NEW"}
        elif fault == "quantity_mismatch":
            sim.quantity /= 2
        else:
            (directory(engine.s) / "live-arm.json").unlink()
        store.transition(State.ERROR_SAFE, "execution verification needed")
        before = sum(method == "POST" for method, _ in sim.calls)
        with pytest.raises(SafeError):
            await engine.recover_execution()
        assert store.get("state") == State.ERROR_SAFE
        assert sum(method == "POST" for method, _ in sim.calls) == before
        assert not store.get("simple_closed")
    finally:
        await adapter.close()


@pytest.mark.parametrize("fault", ["critical_task", "emergency_close"])
async def test_recovery_does_not_override_supervisor_or_emergency_close(settings, store, filters, fault):
    engine, sim, adapter, _, _ = await setup_engine(settings, store, filters)
    try:
        store.transition(State.ERROR_SAFE, "trade monitoring stopped (RuntimeError); restart required" if fault == "critical_task" else "execution fault")
        if fault == "emergency_close":
            store.put("local_flatten_request", "operation")
        before = list(sim.calls)
        assert await engine.recover_execution() is False
        assert sim.calls == before
        assert store.get("state") == State.ERROR_SAFE
    finally:
        await adapter.close()


async def test_already_reconciled_close_does_not_leave_stale_execution_latch(settings, store, filters):
    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)
    try:
        await engine.enter("SOLUSDT", obs, now)
        await engine.close("SOLUSDT", now, "confirmed close")
        assert not store.get("simple_closing") and not store.unresolved_orders()
        assert not engine.positions() and sim.quantity == 0
        store.transition(State.ERROR_SAFE, "order not found; absence does not authorize resubmission")
        before = sum(method == "POST" for method, _ in sim.calls)
        closed = store.get("simple_closed")
        assert await engine.recover_execution() is True
        assert store.get("state") == State.DEGRADED
        assert store.get("simple_closed") == closed
        assert sum(method == "POST" for method, _ in sim.calls) == before
        assert await engine.recover_execution() is False
    finally:
        await adapter.close()


@pytest.mark.parametrize("stop_fired", [False, True])
@pytest.mark.parametrize("fill_journaled", [False, True])
async def test_protection_timeout_recovers_original_entry_and_stop_without_resubmission(
    settings, store, filters, monkeypatch, stop_fired, fill_journaled
):
    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)
    original = engine.broker.query_stop

    async def timeout_after_stop_created(key):
        raise TimeoutError()

    try:
        monkeypatch.setattr(engine.broker, "query_stop", timeout_after_stop_created)
        with pytest.raises(TimeoutError):
            await engine.enter("SOLUSDT", obs, now)
        assert store.get("state") == State.ERROR_SAFE
        intent = store.get("simple_pending")["SOLUSDT"]
        journal = store.get("trade:" + intent["id"])
        assert not journal["execution_complete"]
        if not fill_journaled:
            journal["fills"] = []
            store.put("trade:" + intent["id"], journal)
        monkeypatch.setattr(engine.broker, "query_stop", original)
        if stop_fired:
            sim.fire_stop()
        posts = sum(method == "POST" for method, _ in sim.calls)
        assert await engine.recover_execution() is True
        assert not store.get("simple_pending")
        assert store.get("trade:" + intent["id"])["execution_complete"]
        assert sum(method == "POST" for method, _ in sim.calls) == posts
        if stop_fired:
            assert not engine.positions() and not sim.quantity
            assert not store.get("live_stops")
            assert len(store.get("simple_closed")) == 1
            await engine.restore(recover_state=False)
            assert len(store.get("simple_closed")) == 1
        else:
            assert Decimal(engine.positions()["SOLUSDT"]["quantity"]) == sim.quantity
            assert store.get("live_stops")["SOLUSDT"]["state"] == "CONFIRMED"
        assert store.get("reconciled") is True
    finally:
        await adapter.close()


@pytest.mark.parametrize("fault", ["missing_stop", "changed_fill", "partial_stop"])
async def test_protection_timeout_cannot_recover_unverified_execution(
    settings, store, filters, monkeypatch, fault
):
    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)
    original = engine.broker.query_stop

    async def timeout_after_stop_created(key):
        raise TimeoutError()

    try:
        monkeypatch.setattr(engine.broker, "query_stop", timeout_after_stop_created)
        with pytest.raises(TimeoutError):
            await engine.enter("SOLUSDT", obs, now)
        monkeypatch.setattr(engine.broker, "query_stop", original)
        if fault == "missing_stop":
            sim.stops.clear()
        elif fault == "changed_fill":
            next(iter(sim.orders.values()))["avgPrice"] = "105"
        else:
            sim.fire_stop()
            list(sim.orders.values())[-1]["executedQty"] = "0.001"
        posts = sum(method == "POST" for method, _ in sim.calls)
        with pytest.raises(SafeError):
            await engine.recover_execution()
        assert store.get("state") == State.ERROR_SAFE
        assert store.get("simple_pending") and not engine.positions()
        assert sum(method == "POST" for method, _ in sim.calls) == posts
    finally:
        await adapter.close()


@pytest.mark.parametrize("condition", ["healthy", "old_scan", "manual_lock", "risk_lock", "crisis", "missing_quote"])
async def test_empty_live_scan_recovers_monitor_with_real_market_data_only(
    settings, store, filters, monkeypatch, condition
):
    from unittest.mock import AsyncMock

    from test_fixed_roe import options

    from paperfrog.domain.types import ExchangeReadUnavailable, Quote
    from paperfrog.simple import rotation
    from paperfrog.simple.strategy import BAR_MS

    engine, sim, adapter, _, _ = await setup_engine(settings, store, filters, **options())
    service = SimpleService(engine.s)
    await service.exchange.close()
    service.store.engine.dispose()
    service.store, service.engine, service.exchange = store, engine, adapter
    now = engine.broker.now_ms()
    rotation.activate_streak(store, now)
    service.scan_complete = True
    service.crisis = condition == "crisis"
    service.context_rows = {"BTCUSDT": {"timestamp_ms": now}}
    store.put("simple_selected", [])
    store.put("simple_candidate_ranking", {
        "config_hash": engine.s.config_hash, "selected": [], "usable_size": 100,
        "asof_ms": now - BAR_MS if condition == "old_scan" else now,
        "streak_revision": 0, "entry_timeframe": "15m",
    })
    store.transition(State.DEGRADED, "exchange transport unavailable")
    if condition == "manual_lock":
        store.put("manual_lock", True)
    elif condition == "risk_lock":
        store.put("risk_lock", {"state": State.HARD_RISK_LOCK, "reason": "high_water", "until": None})

    async def quote(symbol):
        assert symbol == "BTCUSDT"
        service.stop.set()
        if condition == "missing_quote":
            raise ExchangeReadUnavailable("exchange read temporarily unavailable")
        return Quote(symbol, Decimal(99), Decimal(101), Decimal(100), Decimal(100),
                     Decimal(100), engine.broker.now_ms())

    monkeypatch.setattr(service, "fetch_quote", quote)
    monkeypatch.setattr("paperfrog.simple.service.asyncio.sleep", AsyncMock())
    try:
        await service.monitor()
        assert (store.get("state") == State.RUNNING) == (condition == "healthy")
        assert not sim.orders
        assert bool(store.get("manual_lock")) == (condition == "manual_lock")
        assert bool(store.get("risk_lock")) == (condition == "risk_lock")
    finally:
        await adapter.close()


@pytest.mark.parametrize("failure", ["read", "timeout"])
async def test_failed_pre_dispatch_read_releases_only_the_unsent_entry(
    settings, store, filters, monkeypatch, failure
):
    from paperfrog.domain.types import EntryVeto, ExchangeReadUnavailable

    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)

    async def unavailable(_order):
        if failure == "timeout":
            raise TimeoutError
        raise ExchangeReadUnavailable("exchange read temporarily unavailable")

    monkeypatch.setattr(engine.broker, "check_entry", unavailable)
    before = len(sim.calls)
    try:
        with pytest.raises(EntryVeto):
            await engine.enter("SOLUSDT", obs, now)
        assert not any(m == "POST" and p.endswith("/order") for m, p in sim.calls[before:])
        assert not store.unresolved_orders() and not store.rows("entries") and not store.get("simple_pending")
        assert store.get("state") == State.RUNNING and store.get("reconciled")
    finally:
        await adapter.close()


async def test_transient_read_retry_never_replays_a_mutation(filters):
    requests = []

    def handle(request):
        requests.append(request.method)
        if requests == ["GET", "GET"]:
            return httpx.Response(200, json={"totalMarginBalance": "500"})
        raise httpx.ReadError("transport failure")

    s = Settings(_env_file=None, trading_mode="testnet", binance_api_key="test-key", binance_api_secret="test-secret")
    adapter = BinanceAdapter(s, httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    adapter.filters = filters
    adapter.entry_authorized = True
    try:
        assert (await adapter.account())["totalMarginBalance"] == "500"
        with pytest.raises(UnknownOrder):
            await adapter.submit(order())
        assert requests == ["GET", "GET", "POST"]
    finally:
        await adapter.close()


async def test_original_order_backoff_is_shared_across_calls_and_restarts(
    settings, store, filters, monkeypatch
):
    import time
    from unittest.mock import AsyncMock

    from paperfrog.execution.coordinator import Coordinator

    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)
    try:
        await engine.enter("SOLUSDT", obs, now)
        sim.unknown_order = True
        with pytest.raises(UnknownOrder):
            await engine.close("SOLUSDT", now, "test close")
        ms = time.time()
        monkeypatch.setattr(time, "time", lambda: ms)
        original = engine.broker.query
        lookup = AsyncMock(side_effect=OrderNotFound("original order not visible"))
        monkeypatch.setattr(engine.broker, "query", lookup)
        intent = engine.positions()["SOLUSDT"]
        from paperfrog.domain.types import Order

        close = Order.model_validate(store.get("simple_closing")["SOLUSDT"]["order"])
        restarted = Coordinator(engine.broker, store, engine.risk, filters)
        for seconds in (0, 5, 10, 20, 40, 80, 160, 300, 300):
            ms += seconds
            before = lookup.await_count
            for coordinator in (restarted, engine.coordinator, restarted):
                with pytest.raises(SafeError):
                    await coordinator.submit_once(close)
            assert lookup.await_count == before + 1
        assert sum(r["kind"] == "unknown_order" for r in store.rows("audit")) == 1
        assert store.unresolved_orders() and not store.get("reconciled")
        monkeypatch.setattr(engine.broker, "query", original)
        ms += 300
        await engine.recover_closings()
        assert not store.unresolved_orders() and not engine.positions()
        assert store.get("order_lookup:" + close.client_id) is None
        assert [r["trade_id"] for r in store.get("simple_closed")] == [intent["id"]]
        assert sim.calls.count(("POST", "/fapi/v1/order")) == 2
    finally:
        await adapter.close()


async def test_lost_conditional_ack_verifies_original_stop_and_take(settings, store, filters, monkeypatch):
    from test_fixed_roe import opened

    original = BinanceAdapter.create_stop

    async def lost_ack(exchange, *args, **kwargs):
        await original(exchange, *args, **kwargs)
        raise UnknownOrder("exchange mutation result unknown; reconcile")

    monkeypatch.setattr(BinanceAdapter, "create_stop", lost_ack)
    engine, sim, adapter, _, _ = await opened(settings, store, filters)
    try:
        assert engine.positions() and sim.quantity
        assert sim.calls.count(("POST", "/fapi/v1/order")) == 1
        assert sim.calls.count(("POST", "/fapi/v1/algoOrder")) == 2
        for key in ("live_stops", "live_takes"):
            saved = store.get(key)["SOLUSDT"]
            assert saved["state"] == "CONFIRMED" and saved["algo_id"]
    finally:
        await adapter.close()


async def test_restart_after_confirmed_local_veto_releases_only_that_reservation(
    settings, store, filters, monkeypatch
):
    from unittest.mock import AsyncMock

    from paperfrog.simple.engine import Engine

    engine, sim, adapter, obs, now = await setup_engine(settings, store, filters)
    monkeypatch.setattr(engine.broker, "check_entry", AsyncMock(side_effect=SafeError("entry gate closed")))

    def interrupted(*args):
        raise RuntimeError("interrupted before reservation cleanup")

    monkeypatch.setattr(engine.coordinator, "release_local_veto", interrupted)
    try:
        with pytest.raises(RuntimeError):
            await engine.enter("SOLUSDT", obs, now)
        assert store.get("simple_pending") and store.rows("entries") and not sim.orders
        before = store.get("anchors")
        restored = Engine(engine.s, store, filters, broker=engine.broker)
        await restored.restore()
        assert not store.get("simple_pending") and not store.rows("entries") and not sim.orders
        assert store.get("reconciled") and store.get("anchors") == before
    finally:
        await adapter.close()


async def test_one_stale_mark_is_refetched_without_degrading_healthy_monitor(settings, store, filters, monkeypatch):
    from unittest.mock import AsyncMock

    from paperfrog.simple.data import quote_snapshot

    engine, sim, adapter, obs, _ = await setup_engine(settings, store, filters)
    service = SimpleService(engine.s)
    await service.exchange.close()
    service.store.engine.dispose()
    service.store, service.engine, service.exchange = store, engine, adapter
    obs["flow"] = 0
    service.rows, service.selected, service.crisis = {"SOLUSDT": obs}, ["SOLUSDT"], False
    original = adapter.request
    marks = 0

    async def request(method, path, *args, **kwargs):
        nonlocal marks
        result = await original(method, path, *args, **kwargs)
        if path.endswith("/premiumIndex"):
            marks += 1
            if marks == 1:
                result["time"] -= 120_000
        return result

    async def one(symbol):
        q = await quote_snapshot(adapter, symbol)
        service.stop.set()
        return q

    monkeypatch.setattr(adapter, "request", request)
    monkeypatch.setattr(service, "fetch_quote", one)
    monkeypatch.setattr("paperfrog.simple.service.asyncio.sleep", AsyncMock())
    try:
        await service.monitor()
        assert marks == 2 and store.get("state") == State.RUNNING and not sim.orders
        assert not any(r["kind"] == "simple_monitor_degraded" for r in store.rows("audit"))
    finally:
        await adapter.close()
