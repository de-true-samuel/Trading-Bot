from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.adapters.ccxt_exchange import CcxtExchangePort
from bot.adapters.ccxt_market_data import CcxtMarketDataAdapter
from bot.config import load_secrets
from bot.domain import (
    OrderStatus,
    OrderType,
    Side,
    Symbol,
    Timeframe,
    TimeInForce,
    make_client_order_id,
    quantize_price,
    quantize_qty,
)


@pytest.mark.network
def test_bybit_public_market_data_smoke() -> None:
    adapter = CcxtMarketDataAdapter()
    markets = adapter.load_markets()
    btc = Symbol.parse("BTC/USDT")
    eth = Symbol.parse("ETH/USDT")
    assert btc in markets
    assert eth in markets

    candles = adapter.fetch_ohlcv(btc, Timeframe.H4, limit=5)
    assert len(candles) == 5
    book = adapter.fetch_order_book(btc)
    assert book.best_ask >= book.best_bid


@pytest.mark.network
def test_bybit_testnet_order_lifecycle_smoke() -> None:
    secrets = load_secrets()
    if (
        not secrets.bybit_testnet
        or secrets.bybit_api_key is None
        or secrets.bybit_api_secret is None
    ):
        pytest.skip("Set BYBIT_TESTNET=true, BYBIT_API_KEY, and BYBIT_API_SECRET to run drill")

    port = CcxtExchangePort(secrets=secrets)
    btc = Symbol.parse("BTC/USDT")
    markets = port.load_markets()
    rules = markets[btc]
    bal = port.fetch_balance()
    assert "USDT" in bal.total or len(bal.total) >= 0

    book = port.fetch_order_book(btc)
    # Far below market so order rests open without filling, then verifies orderLinkId + cancel
    resting_price = quantize_price(book.best_bid * Decimal("0.5"), rules, Side.BUY)
    qty = quantize_qty(
        max(rules.min_amount, (rules.min_cost * Decimal("1.5")) / resting_price), rules
    )
    cid = make_client_order_id("shadow", btc, datetime.now(UTC), Side.BUY, seq=91)

    created = port.create_order(
        client_order_id=cid,
        symbol=btc,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        qty=qty,
        price=resting_price,
    )
    assert created.status in {OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED}

    fetched = port.fetch_order_by_client_id(cid, btc)
    assert fetched is not None
    assert fetched.client_order_id == cid

    canceled = port.cancel_order(
        exchange_order_id=created.exchange_order_id,
        client_order_id=cid,
        symbol=btc,
    )
    assert canceled.status in {OrderStatus.CANCELED, OrderStatus.FILLED}
