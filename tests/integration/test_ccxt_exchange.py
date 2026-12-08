from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import ccxt
import pytest
from typer.testing import CliRunner

from bot.adapters.ccxt_exchange import CcxtExchangePort
from bot.cli import app
from bot.domain import OrderStatus, OrderType, Side, Symbol, TimeInForce
from bot.execution import ExchangeRejectedError, ExchangeTimeoutError

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")


class _FakeCcxtPrivateClient:
    def __init__(self) -> None:
        self.precisionMode: int = getattr(ccxt, "TICK_SIZE", 4)
        self.raise_on_create: Exception | None = None
        self.raise_not_found_on_fetch = False

    def load_markets(self, reload: bool = False) -> dict[str, Any]:
        _ = reload
        return {
            "BTC/USDT": {
                "spot": True,
                "active": True,
                "precision": {"amount": 0.0001, "price": 0.1},
                "limits": {"amount": {"min": 0.0001}, "cost": {"min": 10}},
            },
            "USDC/USDT": {
                "spot": True,
                "active": True,
                "precision": {"amount": 0.01, "price": 0.0001},
                "limits": {"amount": {"min": 1}, "cost": {"min": 5}},
            },
        }

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1m",
        since: int | None = None,
        limit: int | None = None,
    ) -> list[list[float | int]]:
        _ = (symbol, timeframe, since, limit)
        return []

    def fetch_order_book(self, symbol: str, limit: int | None = None) -> dict[str, Any]:
        _ = (symbol, limit)
        return {"bids": [[50000.0, 1.0]], "asks": [[50010.0, 1.0]], "timestamp": 1767225600000}

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        price = 0.9999 if symbol == "USDC/USDT" else 50000.0
        return {"last": price, "bid": price, "ask": price, "timestamp": 1767225600000}

    def create_order(
        self,
        symbol: str,
        type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = (amount, price)
        self.last_create_call = (type, params or {})
        if self.raise_on_create is not None:
            raise self.raise_on_create
        is_stop = (params or {}).get("orderFilter") == "StopOrder"
        return {
            "id": "ex-99",
            "clientOrderId": (params or {}).get("clientOrderId", "cid"),
            "symbol": symbol,
            "side": side,
            "amount": 0.1,
            "filled": 0.0 if is_stop else 0.1,
            "average": None if is_stop else 50005.0,
            "status": "open" if is_stop else "closed",
            "trades": [],
        }

    def fetch_order(
        self,
        id: str,
        symbol: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = (id, symbol)
        if self.raise_not_found_on_fetch:
            raise ccxt.OrderNotFound("not found")
        return {
            "id": "ex-99",
            "clientOrderId": (params or {}).get("clientOrderId", "cid"),
            "symbol": "BTC/USDT",
            "side": "buy",
            "amount": 0.1,
            "filled": 0.05,
            "average": 50000.0,
            "status": "open",
        }

    def fetch_open_orders(
        self,
        symbol: str | None = None,
        since: int | None = None,
        limit: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        _ = (symbol, since, limit)
        link_id = (params or {}).get("orderLinkId")
        if self.raise_not_found_on_fetch or link_id != "cid-open":
            return []
        return [
            {
                "id": "ex-99",
                "clientOrderId": "cid-open",
                "symbol": "BTC/USDT",
                "side": "buy",
                "amount": 0.1,
                "filled": 0.05,
                "average": 50000.0,
                "status": "open",
            }
        ]

    def fetch_closed_orders(
        self,
        symbol: str | None = None,
        since: int | None = None,
        limit: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        _ = (symbol, since, limit)
        link_id = (params or {}).get("orderLinkId")
        if self.raise_not_found_on_fetch or link_id != "cid-canceled":
            return []
        return [
            {
                "id": "ex-99",
                "clientOrderId": "cid-canceled",
                "symbol": "BTC/USDT",
                "side": "buy",
                "amount": 0.1,
                "filled": 0.05,
                "average": 50000.0,
                "status": "canceled",
            }
        ]

    def cancel_order(
        self,
        id: str | None,
        symbol: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = (id, symbol)
        # Simulate Bybit v5 /v5/order/cancel returning only orderId + orderLinkId
        return {
            "id": id or "ex-99",
            "clientOrderId": (params or {}).get("orderLinkId", "cid-canceled"),
            "symbol": "BTC/USDT",
        }

    def fetch_balance(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        _ = params
        return {"free": {"USDT": 5000.0}, "used": {"USDT": 0.0}, "total": {"USDT": 5000.0}}

    def fetch_my_trades(
        self,
        symbol: str | None = None,
        since: int | None = None,
        limit: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        _ = (symbol, since, limit, params)
        return [
            {
                "id": "tr-1",
                "order": "ex-99",
                "clientOrderId": "cid",
                "symbol": "BTC/USDT",
                "side": "buy",
                "amount": 0.1,
                "price": 50005.0,
                "fee": {"cost": 0.0001, "currency": "BTC"},
                "timestamp": 1767225600000,
            }
        ]


def test_ccxt_exchange_port_mapping_and_error_translation() -> None:
    client = _FakeCcxtPrivateClient()
    port = CcxtExchangePort(client=client, sleep_fn=lambda _: None, jitter_fn=lambda a, b: 0.0)

    res = port.create_order(
        client_order_id="cid",
        symbol=_BTC,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        qty=Decimal("0.1"),
        price=Decimal("50010"),
    )
    assert res.status is OrderStatus.FILLED
    assert res.exchange_order_id == "ex-99"

    fills = port.fetch_fills_for_order(
        exchange_order_id="ex-99", client_order_id="cid", symbol=_BTC
    )
    assert len(fills) == 1
    assert fills[0].fee_asset == "BTC"

    bal = port.fetch_balance()
    assert bal.total["USDT"] == Decimal("5000.0")

    peg_ok, _ = port.check_stablecoin_depeg()
    assert peg_ok is True

    client.raise_on_create = ccxt.RequestTimeout("timed out")
    with pytest.raises(ExchangeTimeoutError):
        port.create_order(
            client_order_id="cid2",
            symbol=_BTC,
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            qty=Decimal("0.1"),
            price=Decimal("50010"),
        )

    client.raise_on_create = ccxt.InsufficientFunds("no funds")
    with pytest.raises(ExchangeRejectedError):
        port.create_order(
            client_order_id="cid3",
            symbol=_BTC,
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            qty=Decimal("0.1"),
            price=Decimal("50010"),
        )

    open_found = port.fetch_order_by_client_id("cid-open", _BTC)
    assert open_found is not None
    assert open_found.status is OrderStatus.PARTIALLY_FILLED
    assert open_found.filled_qty == Decimal("0.05")

    cxl_res = port.cancel_order(
        exchange_order_id=None,
        client_order_id="cid-canceled",
        symbol=_BTC,
    )
    assert cxl_res.status is OrderStatus.CANCELED
    assert cxl_res.filled_qty == Decimal("0.05")

    client.raise_on_create = None
    stop_res = port.create_order(
        client_order_id="cid-stop",
        symbol=_BTC,
        side=Side.SELL,
        order_type=OrderType.STOP_LIMIT,
        time_in_force=TimeInForce.GTC,
        qty=Decimal("0.1"),
        price=Decimal("44550"),
        stop_price=Decimal("45000"),
    )
    assert stop_res.status is OrderStatus.OPEN
    assert client.last_create_call[0] == "limit"
    assert client.last_create_call[1]["triggerPrice"] == 45000.0
    assert client.last_create_call[1]["orderFilter"] == "StopOrder"

    client.raise_not_found_on_fetch = True
    assert port.fetch_order_by_client_id("missing", _BTC) is None


def test_cli_status_and_flatten_guard(tmp_path: Path) -> None:
    cfg_file = tmp_path / "shadow.toml"
    cfg_file.write_text(
        "\n".join(
            [
                'mode = "shadow"',
                "[storage]",
                f'db_path = "{(tmp_path / "runs" / "st.sqlite").as_posix()}"',
            ]
        ),
        encoding="utf-8",
    )
    runner = CliRunner()
    st_res = runner.invoke(app, ["status", "--config", str(cfg_file)])
    assert st_res.exit_code == 0
    assert "portfolio=uninitialized" in st_res.output

    flat_res = runner.invoke(app, ["flatten", "--config", str(cfg_file)])
    assert flat_res.exit_code == 2
    assert "--confirm" in flat_res.output
