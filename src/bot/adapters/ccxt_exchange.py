"""Authenticated CCXT ExchangePort implementation for Bybit Spot."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

import ccxt

from bot.adapters.ccxt_market_data import CcxtMarketDataAdapter, CcxtPublicClient
from bot.config import RuntimeSecrets
from bot.domain import Fill, OrderStatus, OrderType, Side, Symbol, TimeInForce
from bot.execution import (
    AccountBalance,
    ExchangeOrderResult,
    ExchangeRejectedError,
    ExchangeTimeoutError,
    ExchangeTransientError,
)


class CcxtPrivateClient(CcxtPublicClient, Protocol):
    """Subset of authenticated CCXT methods required by CcxtExchangePort."""

    def create_order(
        self,
        symbol: str,
        type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def fetch_order(
        self,
        id: str,
        symbol: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def fetch_open_orders(
        self,
        symbol: str | None = None,
        since: int | None = None,
        limit: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]: ...

    def fetch_closed_orders(
        self,
        symbol: str | None = None,
        since: int | None = None,
        limit: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]: ...

    def cancel_order(
        self,
        id: str | None,
        symbol: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def fetch_balance(self, params: dict[str, Any] | None = None) -> dict[str, Any]: ...

    def fetch_my_trades(
        self,
        symbol: str | None = None,
        since: int | None = None,
        limit: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]: ...


def _map_ccxt_status(raw_status: str | None, *, filled: Decimal, amount: Decimal) -> OrderStatus:
    norm = (raw_status or "").lower()
    if norm in {"open", "new", "partially_filled"}:
        return OrderStatus.PARTIALLY_FILLED if filled > Decimal("0") else OrderStatus.OPEN
    if norm in {"closed", "filled"}:
        return (
            OrderStatus.FILLED
            if filled >= amount or amount == Decimal("0")
            else OrderStatus.CANCELED
        )
    if norm in {"canceled", "cancelled"}:
        return OrderStatus.CANCELED
    if norm == "rejected":
        return OrderStatus.REJECTED
    if norm == "expired":
        return OrderStatus.EXPIRED
    return OrderStatus.UNKNOWN_NEEDS_RECONCILE


def _map_ccxt_trade_to_fill(
    trade: dict[str, Any],
    *,
    default_symbol: Symbol,
    default_cid: str,
    default_side: Side,
) -> Fill:
    fee_obj = trade.get("fee") or {}
    fee_cost = Decimal(str(fee_obj.get("cost") or "0"))
    fee_asset = str(fee_obj.get("currency") or default_symbol.quote)
    ts_ms = trade.get("timestamp")
    ts = (
        datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=UTC)
        if ts_ms is not None
        else datetime.now(UTC)
    )
    raw_side = str(trade.get("side") or default_side.value).upper()
    side = Side.BUY if raw_side == "BUY" else Side.SELL
    cid = str(trade.get("clientOrderId") or trade.get("order") or default_cid)
    return Fill(
        fill_id=str(trade["id"]),
        client_order_id=cid,
        symbol=Symbol.parse(str(trade.get("symbol") or default_symbol.value)),
        side=side,
        qty=Decimal(str(trade["amount"])),
        price=Decimal(str(trade["price"])),
        fee_amount=fee_cost,
        fee_asset=fee_asset,
        timestamp=ts,
    )


def _map_ccxt_order(
    raw: dict[str, Any],
    *,
    fallback_symbol: Symbol | None = None,
    fallback_cid: str | None = None,
) -> ExchangeOrderResult:
    sym_str = raw.get("symbol")
    symbol = Symbol.parse(str(sym_str)) if sym_str else fallback_symbol
    if symbol is None:
        raise ValueError("exchange order missing symbol")
    cid = str(raw.get("clientOrderId") or fallback_cid or raw.get("id") or "")
    side_str = str(raw.get("side") or "BUY").upper()
    side = Side.BUY if side_str == "BUY" else Side.SELL
    amount = Decimal(str(raw.get("amount") or "0"))
    filled = Decimal(str(raw.get("filled") or "0"))
    avg_raw = raw.get("average") or raw.get("price")
    avg_price = Decimal(str(avg_raw)) if avg_raw is not None and filled > Decimal("0") else None
    status = _map_ccxt_status(raw.get("status"), filled=filled, amount=amount)

    raw_trades = raw.get("trades") or []
    fills = tuple(
        _map_ccxt_trade_to_fill(
            t,
            default_symbol=symbol,
            default_cid=cid,
            default_side=side,
        )
        for t in raw_trades
        if isinstance(t, dict) and t.get("id") is not None
    )
    ex_id = str(raw["id"]) if raw.get("id") is not None else None
    return ExchangeOrderResult(
        exchange_order_id=ex_id,
        client_order_id=cid,
        symbol=symbol,
        side=side,
        status=status,
        filled_qty=filled,
        avg_fill_price=avg_price,
        fills=fills,
    )


class CcxtExchangePort(CcxtMarketDataAdapter):
    """Authenticated CCXT ExchangePort for Bybit Spot."""

    def __init__(
        self,
        *,
        secrets: RuntimeSecrets | None = None,
        client: CcxtPrivateClient | None = None,
        max_retries: int = 3,
        base_backoff_seconds: float = 1.0,
        metadata_refresh_hours: int = 24,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        if client is not None:
            resolved_client: CcxtPrivateClient = client
        else:
            params: dict[str, Any] = {
                "enableRateLimit": True,
                "options": {"defaultType": "spot"},
            }
            if secrets is not None:
                if secrets.bybit_api_key is not None:
                    params["apiKey"] = secrets.bybit_api_key.get_secret_value()
                if secrets.bybit_api_secret is not None:
                    params["secret"] = secrets.bybit_api_secret.get_secret_value()
            ex = ccxt.bybit(params)
            if secrets is not None and secrets.bybit_testnet:
                ex.set_sandbox_mode(True)
            resolved_client = ex

        self._priv_client: CcxtPrivateClient = resolved_client
        super().__init__(
            client=resolved_client,
            max_retries=max_retries,
            base_backoff_seconds=base_backoff_seconds,
            metadata_refresh_hours=metadata_refresh_hours,
            sleep_fn=sleep_fn,
            jitter_fn=jitter_fn,
        )

    def create_order(
        self,
        *,
        client_order_id: str,
        symbol: Symbol,
        side: Side,
        order_type: OrderType,
        time_in_force: TimeInForce,
        qty: Decimal,
        price: Decimal | None = None,
        stop_price: Decimal | None = None,
    ) -> ExchangeOrderResult:
        """Submit a new spot order without blind retries on ambiguous timeouts."""
        params: dict[str, Any] = {
            "clientOrderId": client_order_id,
            "timeInForce": time_in_force.value,
        }
        ccxt_type = order_type.value.lower()
        if order_type is OrderType.STOP_LIMIT:
            if stop_price is None:
                raise ExchangeRejectedError("STOP_LIMIT order requires stop_price")
            ccxt_type = "limit"
            params["triggerPrice"] = float(stop_price)
            params["orderFilter"] = "StopOrder"
        try:
            raw = self._priv_client.create_order(
                symbol.value,
                ccxt_type,
                side.value.lower(),
                float(qty),
                float(price) if price is not None else None,
                params,
            )
        except ccxt.RequestTimeout as exc:
            raise ExchangeTimeoutError(str(exc)) from exc
        except (ccxt.InvalidOrder, ccxt.InsufficientFunds, ccxt.BadRequest) as exc:
            raise ExchangeRejectedError(str(exc)) from exc
        except (ccxt.RateLimitExceeded, ccxt.NetworkError, ccxt.ExchangeNotAvailable) as exc:
            raise ExchangeTransientError(str(exc)) from exc
        return _map_ccxt_order(raw, fallback_symbol=symbol, fallback_cid=client_order_id)

    def fetch_order_by_client_id(
        self,
        client_order_id: str,
        symbol: Symbol,
    ) -> ExchangeOrderResult | None:
        """Query an order by clientOrderId (Bybit orderLinkId); returns None if not found."""
        query_params: dict[str, Any] = {"orderLinkId": client_order_id}
        try:
            open_rows = self._with_retries(
                "fetch_open_orders_by_link_id",
                lambda: self._priv_client.fetch_open_orders(symbol.value, None, None, query_params),
            )
            if open_rows:
                return _map_ccxt_order(
                    open_rows[0],
                    fallback_symbol=symbol,
                    fallback_cid=client_order_id,
                )

            closed_rows = self._with_retries(
                "fetch_closed_orders_by_link_id",
                lambda: self._priv_client.fetch_closed_orders(
                    symbol.value, None, None, query_params
                ),
            )
            if closed_rows:
                return _map_ccxt_order(
                    closed_rows[0],
                    fallback_symbol=symbol,
                    fallback_cid=client_order_id,
                )
            return None
        except ccxt.OrderNotFound:
            return None
        except ccxt.RequestTimeout as exc:
            raise ExchangeTimeoutError(str(exc)) from exc
        except (ccxt.RateLimitExceeded, ccxt.NetworkError, ccxt.ExchangeNotAvailable) as exc:
            raise ExchangeTransientError(str(exc)) from exc

    def fetch_open_orders(self, symbol: Symbol | None = None) -> list[ExchangeOrderResult]:
        """Fetch currently open spot orders."""
        sym_str = symbol.value if symbol is not None else None
        try:
            rows = self._with_retries(
                "fetch_open_orders",
                lambda: self._priv_client.fetch_open_orders(sym_str),
            )
        except ccxt.RequestTimeout as exc:
            raise ExchangeTimeoutError(str(exc)) from exc
        except (ccxt.RateLimitExceeded, ccxt.NetworkError, ccxt.ExchangeNotAvailable) as exc:
            raise ExchangeTransientError(str(exc)) from exc
        return [_map_ccxt_order(row, fallback_symbol=symbol) for row in rows]

    def cancel_order(
        self,
        *,
        exchange_order_id: str | None,
        client_order_id: str,
        symbol: Symbol,
    ) -> ExchangeOrderResult:
        """Cancel an open order and follow up with fetch_order_by_client_id for final state."""
        target_id = exchange_order_id if exchange_order_id else None
        params: dict[str, Any] = {} if target_id is not None else {"orderLinkId": client_order_id}
        try:
            raw = self._with_retries(
                "cancel_order",
                lambda: self._priv_client.cancel_order(target_id, symbol.value, params),
            )
        except ccxt.OrderNotFound:
            fetched = self.fetch_order_by_client_id(client_order_id, symbol)
            if fetched is not None:
                return fetched
            return ExchangeOrderResult(
                exchange_order_id=exchange_order_id,
                client_order_id=client_order_id,
                symbol=symbol,
                side=Side.BUY,
                status=OrderStatus.CANCELED,
                filled_qty=Decimal("0"),
                avg_fill_price=None,
            )
        except ccxt.RequestTimeout as exc:
            raise ExchangeTimeoutError(str(exc)) from exc
        except (ccxt.RateLimitExceeded, ccxt.NetworkError, ccxt.ExchangeNotAvailable) as exc:
            raise ExchangeTransientError(str(exc)) from exc

        mapped = _map_ccxt_order(raw, fallback_symbol=symbol, fallback_cid=client_order_id)
        # Bybit v5 /v5/order/cancel returns only orderId/orderLinkId without status/filled qty.
        if mapped.status is OrderStatus.UNKNOWN_NEEDS_RECONCILE or mapped.filled_qty == Decimal(
            "0"
        ):
            refetched = self.fetch_order_by_client_id(client_order_id, symbol)
            if refetched is not None:
                return refetched
        return mapped

    def fetch_balance(self) -> AccountBalance:
        """Fetch free/used/total spot wallet balances."""
        try:
            raw = self._with_retries("fetch_balance", lambda: self._priv_client.fetch_balance())
        except ccxt.RequestTimeout as exc:
            raise ExchangeTimeoutError(str(exc)) from exc
        except (ccxt.RateLimitExceeded, ccxt.NetworkError, ccxt.ExchangeNotAvailable) as exc:
            raise ExchangeTransientError(str(exc)) from exc

        free_map: dict[str, Decimal] = {}
        used_map: dict[str, Decimal] = {}
        total_map: dict[str, Decimal] = {}
        for asset, val in (raw.get("free") or {}).items():
            if val is not None:
                free_map[str(asset).upper()] = Decimal(str(val))
        for asset, val in (raw.get("used") or {}).items():
            if val is not None:
                used_map[str(asset).upper()] = Decimal(str(val))
        for asset, val in (raw.get("total") or {}).items():
            if val is not None:
                total_map[str(asset).upper()] = Decimal(str(val))
        return AccountBalance(free=free_map, used=used_map, total=total_map)

    def fetch_fills_for_order(
        self,
        *,
        exchange_order_id: str | None,
        client_order_id: str,
        symbol: Symbol,
    ) -> list[Fill]:
        """Fetch trades for symbol and filter to fills matching this order."""
        try:
            trades = self._with_retries(
                "fetch_my_trades",
                lambda: self._priv_client.fetch_my_trades(symbol.value, limit=50),
            )
        except ccxt.RequestTimeout as exc:
            raise ExchangeTimeoutError(str(exc)) from exc
        except (ccxt.RateLimitExceeded, ccxt.NetworkError, ccxt.ExchangeNotAvailable) as exc:
            raise ExchangeTransientError(str(exc)) from exc

        matched: list[Fill] = []
        for tr in trades:
            if not isinstance(tr, dict) or tr.get("id") is None:
                continue
            tr_order = tr.get("order")
            tr_cid = tr.get("clientOrderId")
            if (exchange_order_id and str(tr_order) == exchange_order_id) or (
                tr_cid and str(tr_cid) == client_order_id
            ):
                side_raw = str(tr.get("side") or "BUY").upper()
                side = Side.BUY if side_raw == "BUY" else Side.SELL
                matched.append(
                    _map_ccxt_trade_to_fill(
                        tr,
                        default_symbol=symbol,
                        default_cid=client_order_id,
                        default_side=side,
                    )
                )
        return matched

    def check_stablecoin_depeg(
        self,
        *,
        max_depeg_pct: Decimal = Decimal("0.02"),
    ) -> tuple[bool, str | None]:
        """Check USDC/USDT peg if listed to detect severe USDT depeg events."""
        usdc_usdt = Symbol.parse("USDC/USDT")
        markets = self.load_markets()
        if usdc_usdt not in markets:
            return True, None
        ticker = self.fetch_ticker(usdc_usdt)
        deviation = abs(ticker.last - Decimal("1"))
        if deviation > max_depeg_pct:
            return (
                False,
                f"USDC/USDT={ticker.last} deviates {deviation:.4f} > max {max_depeg_pct}",
            )
        return True, None
