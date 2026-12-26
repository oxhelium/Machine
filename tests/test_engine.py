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
