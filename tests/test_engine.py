from decimal import Decimal

from engine import MachineEngine, NonceAllocator
from config import LOW_EQUITY_SYMBOLS, SYMBOLS


def test_extract_explicit_account_equity():
    assert MachineEngine._extract_equity({"accountEquity": "512.34"}) == Decimal("512.34")


def test_extract_equity_reconstructs_only_complete_components():
    payload = {
        "deposits": "1000",
        "borrows": "100",
        "unsettledPnl": "-5",
        "funding": "2",
    }
    assert MachineEngine._extract_equity(payload) == Decimal("897")


def test_extract_equity_rejects_incomplete_portfolio():
    try:
        MachineEngine._extract_equity({"deposits": "1000", "borrows": "100"})
    except ValueError as exc:
        assert "unsettled_pnl" in str(exc)
    else:
        raise AssertionError("Incomplete equity data must fail closed")


def test_low_equity_symbols_are_exactly_four():
    assert LOW_EQUITY_SYMBOLS == ("SOL", "BTC", "ETH", "GOLD")
    assert set(LOW_EQUITY_SYMBOLS).issubset(SYMBOLS)


def test_nonce_allocator_is_strictly_monotonic():
    allocator = NonceAllocator()
    values = [allocator.next() for _ in range(20)]
    assert values == sorted(set(values))


def test_entry_price_stays_within_two_ticks_of_mark():
    from types import SimpleNamespace
    engine = MachineEngine()
    market = SimpleNamespace(order_spec=SimpleNamespace(tick_size=5))
    assert engine._price_for(market, 1000, True, ticks=2) == 990
    assert engine._price_for(market, 1000, False, ticks=2) == 1010


def test_entry_price_rejects_more_than_three_ticks():
    from types import SimpleNamespace
    engine = MachineEngine()
    market = SimpleNamespace(order_spec=SimpleNamespace(tick_size=5))
    try:
        engine._price_for(market, 1000, True, ticks=4)
    except ValueError as exc:
        assert "3-tick" in str(exc)
    else:
        raise AssertionError("Price farther than three ticks must be rejected")


def test_entry_size_uses_market_decimals_and_step_rounding():
    from types import SimpleNamespace
    engine = MachineEngine()
    engine.equity = Decimal("1000")
    engine.range_min = Decimal("2000")
    engine.range_max = Decimal("2000")
    market = SimpleNamespace(
        base_decimal=3,
        quote_decimal=2,
        mark_price=10000,
        order_spec=SimpleNamespace(step_size=10, min_order_size=10),
    )
    assert engine._entry_size("BTC", market, 10000) == 20000


def test_low_equity_post_only_is_disabled():
    engine = MachineEngine()
    engine.equity = Decimal("499.99")
    assert engine._post_only() == 0


def test_high_equity_post_only_is_enabled():
    engine = MachineEngine()
    engine.equity = Decimal("500")
    assert engine._post_only() == 1


def test_short_warning_log_is_compact():
    message = "Worker supervisor started but PRIVATE_KEY/SUBACCOUNT are missing; configure host secrets to connect."
    assert MachineEngine._short_message(message, "WARNING") == "Host configuration missing"


def test_short_error_keeps_chain_code_without_verbose_payload():
    message = "RPC failed: chain error 22_13 (OrderNotFound) with payload " + ("x" * 500)
    assert MachineEngine._short_message(message, "ERROR") == "Chain error 22_13 (OrderNotFound)"


def test_week_start_uses_configured_weekly_boundary():
    start_ms, end_ms = MachineEngine._week_start_ms()
    assert start_ms < end_ms
    assert end_ms - start_ms <= 7 * 24 * 60 * 60 * 1000


def test_weekly_volume_aggregates_perp_spot_and_all_pages():
    import asyncio
    from types import SimpleNamespace

    class FakeAccount:
        def wallet_subaccounts(self, *, address):
            return {"data": [{"address": "sub-1"}]}

        def subaccount_perp_trades(self, **kwargs):
            if kwargs.get("cursor") == "perp-page-2":
                return {"data": [{"price": "50", "qty": "1"}], "hasMore": False}
            return {"data": [{"price": "100", "qty": "2"}], "hasMore": True, "nextCursor": "perp-page-2"}

        def subaccount_spot_trades(self, **kwargs):
            return {"data": [{"price": "10", "qty": "3", "quoteQty": "30"}], "hasMore": False}

    engine = MachineEngine()
    engine.wallet = "wallet"
    engine.api = SimpleNamespace(v1=SimpleNamespace(account=FakeAccount()))
    assert asyncio.run(engine._weekly_volume_from_trades()) == Decimal("280")


def test_weekly_volume_reads_nested_items_and_snake_case_quote_amount():
    import asyncio
    from types import SimpleNamespace

    class FakeAccount:
        def wallet_subaccounts(self, *, address):
            return {"data": {"items": [{"subaccountAddress": "sub-nested"}]}}

        def subaccount_perp_trades(self, **kwargs):
            return {"data": {"items": [{"price": "12.5", "qty": "2"}],
                             "hasNext": False, "nextCursor": None}}

        def subaccount_spot_trades(self, **kwargs):
            return {"data": {"items": [{"quote_amount": "7.25"}],
                             "hasNext": False, "nextCursor": None}}

    engine = MachineEngine()
    engine.wallet = "wallet"
    engine.api = SimpleNamespace(v1=SimpleNamespace(account=FakeAccount()))
    assert asyncio.run(engine._weekly_volume_from_trades()) == Decimal("32.25")



def test_weekly_volume_supports_more_than_twenty_pages():
    import asyncio
    from types import SimpleNamespace

    class FakeAccount:
        def wallet_subaccounts(self, *, address):
            return {"data": [{"address": "sub-many-pages"}]}

        def subaccount_perp_trades(self, **kwargs):
            cursor = kwargs.get("cursor")
            page = int(cursor) if cursor is not None else 0
            return {
                "data": [{"price": "2", "qty": "1"}],
                "hasNext": page < 20,
                "nextCursor": str(page + 1) if page < 20 else None,
            }

        def subaccount_spot_trades(self, **kwargs):
            return {"items": [], "hasNext": False, "nextCursor": None}

    engine = MachineEngine()
    engine.wallet = "wallet"
    engine.api = SimpleNamespace(v1=SimpleNamespace(account=FakeAccount()))
    assert asyncio.run(engine._weekly_volume_from_trades()) == Decimal("42")


def test_weekly_volume_parses_string_false_has_next():
    import asyncio
    from types import SimpleNamespace

    class FakeAccount:
        def wallet_subaccounts(self, *, address):
            return {"data": [{"address": "sub-string-bool"}]}

        def subaccount_perp_trades(self, **kwargs):
            return {
                "data": [{"price": "3", "qty": "2"}],
                "hasNext": "false",
                "nextCursor": None,
            }

        def subaccount_spot_trades(self, **kwargs):
            return {"items": [], "hasNext": False, "nextCursor": None}

    engine = MachineEngine()
    engine.wallet = "wallet"
    engine.api = SimpleNamespace(v1=SimpleNamespace(account=FakeAccount()))
    assert asyncio.run(engine._weekly_volume_from_trades()) == Decimal("6")



def test_manual_ranges_are_exactly_the_requested_choices():
    from config import MANUAL_RANGES
    assert MANUAL_RANGES == (
        (1000, 1200), (1200, 1250), (1250, 1500), (1500, 2000),
        (2000, 2500), (2500, 3000), (3000, 3500), (3500, 4000),
        (4000, 4500), (4500, 5000), (5000, 6000),
    )


def test_default_high_equity_range_is_1200_to_1250():
    engine = MachineEngine()
    assert engine.range_min == Decimal("1200")
    assert engine.range_max == Decimal("1250")


def test_dashboard_controls_persist_across_engine_restart(tmp_path):
    state_file = tmp_path / "state" / "control_state.json"
    first = MachineEngine()
    first.control_state_path = state_file
    first.enabled["DOGE"] = False
    first.range_min = Decimal("1200")
    first.range_max = Decimal("1250")
    first._save_control_state()

    second = MachineEngine()
    second.control_state_path = state_file
    second._load_control_state()
    assert second.enabled["DOGE"] is False
    assert second.enabled["BTC"] is True
    assert (second.range_min, second.range_max) == (Decimal("1200"), Decimal("1250"))


def test_invalid_saved_range_is_ignored(tmp_path):
    state_file = tmp_path / "control_state.json"
    state_file.write_text('{"pairs":{"BTC":false},"range_min":1234,"range_max":5678}')
    engine = MachineEngine()
    engine.control_state_path = state_file
    engine._load_control_state()
    assert engine.enabled["BTC"] is False
    assert (engine.range_min, engine.range_max) == (Decimal("1200"), Decimal("1250"))



def test_market_workers_have_no_portfolio_wide_flat_gate():
    engine = MachineEngine()
    assert not hasattr(engine, "_check_all_flat")
    assert not hasattr(engine, "_startup_reconcile")
    assert engine.worker_initialized == set()


def test_active_order_snapshot_is_coalesced_and_invalidated():
    import asyncio
    from types import SimpleNamespace

    calls = []

    class FakePerpMarket:
        def user_active_orders(self, *, user):
            calls.append(user)
            return [{"order_id": 7}]

    engine = MachineEngine()
    engine.sync_clients = {"BTC": SimpleNamespace(perp_market=FakePerpMarket())}

    async def run():
        first, second = await asyncio.gather(
            engine._active_orders_snapshot("BTC"),
            engine._active_orders_snapshot("BTC"),
        )
        assert first == second == [{"order_id": 7}]
        engine._invalidate_active_orders_snapshot()
        third = await engine._active_orders_snapshot("BTC")
        assert third == [{"order_id": 7}]

    asyncio.run(run())
    assert len(calls) == 2


def test_market_workers_initialize_independently():
    import asyncio

    engine = MachineEngine()
    completed = set()

    async def fake_cycle(symbol):
        await asyncio.sleep(0)
        completed.add(symbol)
        engine.worker_initialized.add(symbol)
        engine.startup_reconciled = len(engine.worker_initialized) == len(SYMBOLS)
        if len(completed) == 2:
            engine._stop.set()

    engine._worker_cycle = fake_cycle

    async def run():
        await asyncio.gather(
            engine._worker_guard("BTC"),
            engine._worker_guard("ETH"),
        )

    asyncio.run(run())
    assert completed == {"BTC", "ETH"}
    assert engine.worker_initialized == {"BTC", "ETH"}
    assert engine.startup_reconciled is False


def test_startup_reconcile_cancels_only_the_given_market_orders():
    import asyncio
    from types import SimpleNamespace

    engine = MachineEngine()
    canceled = []

    async def fake_positions_orders(symbol, market_id):
        assert symbol == "BTC"
        assert market_id == 2
        return None, [SimpleNamespace(order_id=11), SimpleNamespace(order_id=12)]

    async def fake_cancel(market_id, order_id):
        canceled.append((market_id, order_id))

    engine._positions_orders = fake_positions_orders
    engine._cancel_order = fake_cancel
    asyncio.run(engine._startup_reconcile_symbol("BTC", 2))
    assert canceled == [(2, 11), (2, 12)]
