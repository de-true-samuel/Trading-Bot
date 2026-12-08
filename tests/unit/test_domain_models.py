from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from bot.domain import (
    Candle,
    InvalidDomainValueError,
    MarketRules,
    Symbol,
    Timeframe,
    ensure_utc,
    is_timeframe_aligned,
)


def test_ensure_utc_accepts_utc_and_rejects_naive_or_non_utc() -> None:
    dt = datetime(2026, 1, 1, 4, 0, tzinfo=UTC)
    assert ensure_utc(dt) == dt

    with pytest.raises(InvalidDomainValueError, match="naive"):
        ensure_utc(datetime(2026, 1, 1, 4, 0))  # noqa: DTZ001

    plus_one = timezone(timedelta(hours=1))
    with pytest.raises(InvalidDomainValueError, match="UTC"):
        ensure_utc(datetime(2026, 1, 1, 5, 0, tzinfo=plus_one))


def test_symbol_parse_and_ordering() -> None:
    btc = Symbol.parse(" btc/usdt ")
    eth = Symbol.parse("ETH/USDT")
    assert btc.base == "BTC"
    assert btc.quote == "USDT"
    assert btc.value == "BTC/USDT"
    assert btc.code == "BTCUSDT"
    assert str(btc) == "BTC/USDT"
    assert btc < eth

    for bad in ("BTCUSDT", "", "BTC/", "/USDT", "BTC/BTC", "A/B/C"):
        with pytest.raises(InvalidDomainValueError):
            Symbol.parse(bad)


def test_timeframe_duration_and_alignment() -> None:
    tf = Timeframe.H4
    assert tf.duration == timedelta(hours=4)
    assert tf.seconds == 14400
    assert is_timeframe_aligned(datetime(2026, 1, 1, 0, 0, tzinfo=UTC), tf)
    assert is_timeframe_aligned(datetime(2026, 1, 1, 20, 0, tzinfo=UTC), tf)
    assert not is_timeframe_aligned(datetime(2026, 1, 1, 1, 0, tzinfo=UTC), tf)
    assert not is_timeframe_aligned(datetime(2026, 1, 1, 0, 0, 0, 1, tzinfo=UTC), tf)


def test_candle_invariants() -> None:
    sym = Symbol.parse("BTC/USDT")
    ts = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    candle = Candle(
        symbol=sym,
        timeframe=Timeframe.H4,
        timestamp=ts,
        open=Decimal("50000"),
        high=Decimal("51000"),
        low=Decimal("49500"),
        close=Decimal("50500"),
        volume=Decimal("123.45"),
    )
    assert candle.close_timestamp == datetime(2026, 1, 1, 4, 0, tzinfo=UTC)

    with pytest.raises(InvalidDomainValueError, match="high"):
        Candle(
            symbol=sym,
            timeframe=Timeframe.H4,
            timestamp=ts,
            open=Decimal("50000"),
            high=Decimal("50400"),
            low=Decimal("49500"),
            close=Decimal("50500"),
            volume=Decimal("1"),
        )

    with pytest.raises(InvalidDomainValueError, match="low"):
        Candle(
            symbol=sym,
            timeframe=Timeframe.H4,
            timestamp=ts,
            open=Decimal("50000"),
            high=Decimal("51000"),
            low=Decimal("50100"),
            close=Decimal("50500"),
            volume=Decimal("1"),
        )

    with pytest.raises(InvalidDomainValueError, match="positive"):
        Candle(
            symbol=sym,
            timeframe=Timeframe.H4,
            timestamp=ts,
            open=Decimal("10"),
            high=Decimal("10"),
            low=Decimal("0"),
            close=Decimal("10"),
            volume=Decimal("1"),
        )

    with pytest.raises(InvalidDomainValueError, match="negative"):
        Candle(
            symbol=sym,
            timeframe=Timeframe.H4,
            timestamp=ts,
            open=Decimal("10"),
            high=Decimal("10"),
            low=Decimal("10"),
            close=Decimal("10"),
            volume=Decimal("-0.1"),
        )

    with pytest.raises(InvalidDomainValueError, match="finite"):
        Candle(
            symbol=sym,
            timeframe=Timeframe.H4,
            timestamp=ts,
            open=Decimal("NaN"),
            high=Decimal("10"),
            low=Decimal("10"),
            close=Decimal("10"),
            volume=Decimal("1"),
        )


def test_market_rules_validation() -> None:
    sym = Symbol.parse("ETH/USDT")
    with pytest.raises(InvalidDomainValueError, match="step_size"):
        MarketRules(
            symbol=sym,
            step_size=Decimal("0"),
            tick_size=Decimal("0.01"),
            min_amount=Decimal("0.001"),
            min_cost=Decimal("5"),
        )
    with pytest.raises(InvalidDomainValueError, match="tick_size"):
        MarketRules(
            symbol=sym,
            step_size=Decimal("0.001"),
            tick_size=Decimal("-0.01"),
            min_amount=Decimal("0.001"),
            min_cost=Decimal("5"),
        )
    with pytest.raises(InvalidDomainValueError, match="min_amount"):
        MarketRules(
            symbol=sym,
            step_size=Decimal("0.001"),
            tick_size=Decimal("0.01"),
            min_amount=Decimal("-1"),
            min_cost=Decimal("5"),
        )
    with pytest.raises(InvalidDomainValueError, match="min_cost"):
        MarketRules(
            symbol=sym,
            step_size=Decimal("0.001"),
            tick_size=Decimal("0.01"),
            min_amount=Decimal("0.001"),
            min_cost=Decimal("-1"),
        )


def test_domain_package_has_zero_io_or_external_imports() -> None:
    import ast
    from pathlib import Path

    forbidden = {"ccxt", "pandas", "pyarrow", "pydantic", "sqlite3", "httpx", "typer", "pathlib"}
    domain_dir = Path("src/bot/domain")
    for py_file in domain_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, (
                        f"{py_file} imports forbidden module {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                assert node.module.split(".")[0] not in forbidden, (
                    f"{py_file} imports forbidden module {node.module}"
                )
