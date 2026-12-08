"""Portfolio ledger, spot fee accounting, dust handling, and equity tracking."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal

from bot.domain.errors import InsufficientBalanceError, InvalidDomainValueError
from bot.domain.models import MarketRules, Side, Symbol, ensure_finite_decimal, ensure_utc
from bot.domain.orders import Fill

_ZERO = Decimal("0")


@dataclass(frozen=True, slots=True)
class Position:
    """Open long spot position for a single symbol."""

    symbol: Symbol
    qty: Decimal
    avg_entry_price: Decimal
    stop_price: Decimal
    highest_close: Decimal
    opened_at: datetime
    total_cost_quote: Decimal

    def __post_init__(self) -> None:
        q = ensure_finite_decimal(self.qty, "qty")
        ep = ensure_finite_decimal(self.avg_entry_price, "avg_entry_price")
        sp = ensure_finite_decimal(self.stop_price, "stop_price")
        hc = ensure_finite_decimal(self.highest_close, "highest_close")
        cost = ensure_finite_decimal(self.total_cost_quote, "total_cost_quote")
        if q <= _ZERO:
            raise InvalidDomainValueError(f"position qty must be > 0; got {q}")
        if ep <= _ZERO:
            raise InvalidDomainValueError(f"avg_entry_price must be > 0; got {ep}")
        if sp < _ZERO:
            raise InvalidDomainValueError(f"stop_price cannot be negative; got {sp}")
        if hc <= _ZERO:
            raise InvalidDomainValueError(f"highest_close must be > 0; got {hc}")
        if cost < _ZERO:
            raise InvalidDomainValueError(f"total_cost_quote cannot be negative; got {cost}")
        object.__setattr__(self, "opened_at", ensure_utc(self.opened_at))

    def with_trailing_stop(self, bar_close: Decimal, candidate_stop: Decimal) -> Position:
        """Advance highest_close and monotonically raise stop_price."""
        close_val = ensure_finite_decimal(bar_close, "bar_close")
        stop_val = ensure_finite_decimal(candidate_stop, "candidate_stop")
        if close_val <= _ZERO:
            raise InvalidDomainValueError(f"bar_close must be > 0; got {close_val}")
        if stop_val < _ZERO:
            raise InvalidDomainValueError(f"candidate_stop cannot be negative; got {stop_val}")
        return replace(
            self,
            highest_close=max(self.highest_close, close_val),
            stop_price=max(self.stop_price, stop_val),
        )


@dataclass(frozen=True, slots=True)
class DustBalance:
    """Residual base balance below exchange min_amount or min_cost."""

    symbol: Symbol
    asset: str
    qty: Decimal
    updated_at: datetime

    def __post_init__(self) -> None:
        q = ensure_finite_decimal(self.qty, "qty")
        if q <= _ZERO:
            raise InvalidDomainValueError(f"dust qty must be > 0; got {q}")
        if not self.asset.strip():
            raise InvalidDomainValueError("dust asset must be non-empty")
        object.__setattr__(self, "asset", self.asset.strip().upper())
        object.__setattr__(self, "updated_at", ensure_utc(self.updated_at))


@dataclass(frozen=True, slots=True)
class PortfolioState:
    """Immutable portfolio state with exact Decimal cash, position, fee, and dust accounting."""

    cash_usdt: Decimal
    reserved_usdt: Decimal = _ZERO
    positions: dict[Symbol, Position] = field(default_factory=dict)
    dust: dict[Symbol, DustBalance] = field(default_factory=dict)
    cooldown_until_bar_ts: dict[Symbol, datetime] = field(default_factory=dict)
    realized_pnl_usdt: Decimal = _ZERO
    cumulative_fees_quote_equiv: Decimal = _ZERO
    equity_hwm: Decimal = _ZERO
    daily_start_equity: Decimal = _ZERO
    daily_start_date: date | None = None

    def __post_init__(self) -> None:
        cash = ensure_finite_decimal(self.cash_usdt, "cash_usdt")
        res = ensure_finite_decimal(self.reserved_usdt, "reserved_usdt")
        pnl = ensure_finite_decimal(self.realized_pnl_usdt, "realized_pnl_usdt")
        fees = ensure_finite_decimal(self.cumulative_fees_quote_equiv, "cumulative_fees_quote")
        hwm = ensure_finite_decimal(self.equity_hwm, "equity_hwm")
        daily_eq = ensure_finite_decimal(self.daily_start_equity, "daily_start_equity")
        if cash < _ZERO:
            raise InvalidDomainValueError(f"cash_usdt cannot be negative; got {cash}")
        if res < _ZERO:
            raise InvalidDomainValueError(f"reserved_usdt cannot be negative; got {res}")
        if fees < _ZERO:
            raise InvalidDomainValueError(f"cumulative_fees cannot be negative; got {fees}")
        if hwm < _ZERO or daily_eq < _ZERO:
            raise InvalidDomainValueError("equity_hwm and daily_start_equity cannot be negative")
        _ = (pnl,)

        # Defensive shallow copies of container mappings.
        object.__setattr__(self, "positions", dict(self.positions))
        object.__setattr__(self, "dust", dict(self.dust))
        object.__setattr__(
            self,
            "cooldown_until_bar_ts",
            {sym: ensure_utc(ts) for sym, ts in self.cooldown_until_bar_ts.items()},
        )

    @classmethod
    def initial(cls, cash_usdt: Decimal, *, as_of_utc: datetime) -> PortfolioState:
        """Create a fresh portfolio funded with initial quote cash."""
        cash = ensure_finite_decimal(cash_usdt, "cash_usdt")
        if cash < _ZERO:
            raise InvalidDomainValueError(f"initial cash_usdt cannot be negative; got {cash}")
        utc_dt = ensure_utc(as_of_utc)
        return cls(
            cash_usdt=cash,
            equity_hwm=cash,
            daily_start_equity=cash,
            daily_start_date=utc_dt.date(),
        )

    @property
    def total_cash_usdt(self) -> Decimal:
        """Return free plus reserved quote cash."""
        return self.cash_usdt + self.reserved_usdt

    def reserve_cash(self, amount: Decimal) -> PortfolioState:
        """Move quote cash from free cash_usdt into reserved_usdt for an open buy order."""
        amt = ensure_finite_decimal(amount, "amount")
        if amt <= _ZERO:
            raise InvalidDomainValueError(f"reserve amount must be > 0; got {amt}")
        if amt > self.cash_usdt:
            raise InsufficientBalanceError(
                f"cannot reserve {amt} USDT; free cash_usdt is {self.cash_usdt}"
            )
        return replace(
            self,
            cash_usdt=self.cash_usdt - amt,
            reserved_usdt=self.reserved_usdt + amt,
        )

    def release_cash(self, amount: Decimal) -> PortfolioState:
        """Return unused reserved quote cash back to free cash_usdt."""
        amt = ensure_finite_decimal(amount, "amount")
        if amt <= _ZERO:
            raise InvalidDomainValueError(f"release amount must be > 0; got {amt}")
        if amt > self.reserved_usdt:
            raise InsufficientBalanceError(
                f"cannot release {amt} USDT; reserved_usdt is {self.reserved_usdt}"
            )
        return replace(
            self,
            cash_usdt=self.cash_usdt + amt,
            reserved_usdt=self.reserved_usdt - amt,
        )

    def apply_fill(
        self,
        fill: Fill,
        rules: MarketRules,
        *,
        initial_stop_price: Decimal = _ZERO,
        stop_exit_cooldown_until: datetime | None = None,
    ) -> PortfolioState:
        """Apply a spot fill with exact base/quote fee accounting and dust handling."""
        if fill.symbol != rules.symbol:
            raise InvalidDomainValueError(
                f"fill symbol {fill.symbol} != MarketRules symbol {rules.symbol}"
            )

        if fill.fee_asset == fill.symbol.quote:
            fee_quote_equiv = fill.fee_amount
        elif fill.fee_asset == fill.symbol.base:
            fee_quote_equiv = fill.fee_amount * fill.price
        else:
            # Fee paid in a third asset (e.g., exchange discount token); do not mutate quote/base.
            fee_quote_equiv = _ZERO

        if fill.side is Side.BUY:
            return self._apply_buy_fill(
                fill=fill,
                rules=rules,
                fee_quote_equiv=fee_quote_equiv,
                initial_stop_price=initial_stop_price,
            )
        return self._apply_sell_fill(
            fill=fill,
            rules=rules,
            fee_quote_equiv=fee_quote_equiv,
            stop_exit_cooldown_until=stop_exit_cooldown_until,
        )

    def _apply_buy_fill(
        self,
        *,
        fill: Fill,
        rules: MarketRules,
        fee_quote_equiv: Decimal,
        initial_stop_price: Decimal,
    ) -> PortfolioState:
        gross_quote = fill.quote_notional
        extra_quote_fee = fill.fee_amount if fill.fee_asset == fill.symbol.quote else _ZERO
        total_quote_out = gross_quote + extra_quote_fee
        if total_quote_out > self.total_cash_usdt:
            raise InsufficientBalanceError(
                f"buy fill requires {total_quote_out} USDT; available={self.total_cash_usdt}"
            )

        base_fee = fill.fee_amount if fill.fee_asset == fill.symbol.base else _ZERO
        net_base = fill.qty - base_fee
        if net_base < _ZERO:
            raise InvalidDomainValueError(f"base fee ({base_fee}) exceeds fill qty ({fill.qty})")

        from_reserved = min(self.reserved_usdt, total_quote_out)
        new_reserved = self.reserved_usdt - from_reserved
        new_cash = self.cash_usdt - (total_quote_out - from_reserved)

        new_positions = dict(self.positions)
        new_dust = dict(self.dust)
        existing = new_positions.get(fill.symbol)

        if existing is not None:
            combined_qty = existing.qty + net_base
            combined_cost = existing.total_cost_quote + total_quote_out
            prev_exec_notional = existing.qty * existing.avg_entry_price
            avg_price = (
                (prev_exec_notional + gross_quote) / combined_qty
                if combined_qty > _ZERO
                else fill.price
            )
            new_positions[fill.symbol] = replace(
                existing,
                qty=combined_qty,
                avg_entry_price=avg_price,
                highest_close=max(existing.highest_close, fill.price),
                total_cost_quote=combined_cost,
            )
        elif net_base > _ZERO:
            if net_base < rules.min_amount or (net_base * fill.price) < rules.min_cost:
                prev_dust = new_dust.get(fill.symbol)
                dust_qty = net_base + (prev_dust.qty if prev_dust is not None else _ZERO)
                new_dust[fill.symbol] = DustBalance(
                    symbol=fill.symbol,
                    asset=fill.symbol.base,
                    qty=dust_qty,
                    updated_at=fill.timestamp,
                )
            else:
                new_positions[fill.symbol] = Position(
                    symbol=fill.symbol,
                    qty=net_base,
                    avg_entry_price=fill.price,
                    stop_price=ensure_finite_decimal(initial_stop_price, "initial_stop_price"),
                    highest_close=fill.price,
                    opened_at=fill.timestamp,
                    total_cost_quote=total_quote_out,
                )

        return replace(
            self,
            cash_usdt=new_cash,
            reserved_usdt=new_reserved,
            positions=new_positions,
            dust=new_dust,
            cumulative_fees_quote_equiv=self.cumulative_fees_quote_equiv + fee_quote_equiv,
        )

    def _apply_sell_fill(
        self,
        *,
        fill: Fill,
        rules: MarketRules,
        fee_quote_equiv: Decimal,
        stop_exit_cooldown_until: datetime | None,
    ) -> PortfolioState:
        pos = self.positions.get(fill.symbol)
        base_fee = fill.fee_amount if fill.fee_asset == fill.symbol.base else _ZERO
        base_consumed = fill.qty + base_fee
        if pos is None or pos.qty < base_consumed:
            held = pos.qty if pos is not None else _ZERO
            raise InsufficientBalanceError(
                f"sell fill consumes {base_consumed} {fill.symbol.base}; held={held}"
            )

        quote_fee = fill.fee_amount if fill.fee_asset == fill.symbol.quote else _ZERO
        net_proceeds = fill.quote_notional - quote_fee
        if net_proceeds < _ZERO:
            raise InvalidDomainValueError(
                f"quote fee ({quote_fee}) exceeds gross proceeds ({fill.quote_notional})"
            )

        remaining_qty = pos.qty - base_consumed
        is_dust_or_closed = (
            remaining_qty == _ZERO
            or remaining_qty < rules.min_amount
            or (remaining_qty * fill.price) < rules.min_cost
        )

        if is_dust_or_closed:
            cost_basis_sold = pos.total_cost_quote
        else:
            cost_basis_sold = pos.total_cost_quote * (base_consumed / pos.qty)

        realized_delta = net_proceeds - cost_basis_sold
        new_positions = dict(self.positions)
        new_dust = dict(self.dust)
        new_cooldowns = dict(self.cooldown_until_bar_ts)

        if is_dust_or_closed:
            new_positions.pop(fill.symbol, None)
            if remaining_qty > _ZERO:
                prev_dust = new_dust.get(fill.symbol)
                dust_qty = remaining_qty + (prev_dust.qty if prev_dust is not None else _ZERO)
                new_dust[fill.symbol] = DustBalance(
                    symbol=fill.symbol,
                    asset=fill.symbol.base,
                    qty=dust_qty,
                    updated_at=fill.timestamp,
                )
            if stop_exit_cooldown_until is not None:
                new_cooldowns[fill.symbol] = ensure_utc(stop_exit_cooldown_until)
        else:
            new_positions[fill.symbol] = replace(
                pos,
                qty=remaining_qty,
                total_cost_quote=pos.total_cost_quote - cost_basis_sold,
            )

        return replace(
            self,
            cash_usdt=self.cash_usdt + net_proceeds,
            positions=new_positions,
            dust=new_dust,
            cooldown_until_bar_ts=new_cooldowns,
            realized_pnl_usdt=self.realized_pnl_usdt + realized_delta,
            cumulative_fees_quote_equiv=self.cumulative_fees_quote_equiv + fee_quote_equiv,
        )

    def compute_equity(
        self,
        mark_prices: Mapping[Symbol, Decimal],
        *,
        include_dust: bool = True,
    ) -> Decimal:
        """Compute total mark-to-market equity in quote currency (USDT)."""
        equity = self.total_cash_usdt
        for sym, pos in self.positions.items():
            if sym not in mark_prices:
                raise InvalidDomainValueError(f"missing mark price for open position {sym}")
            price = ensure_finite_decimal(mark_prices[sym], f"mark_price[{sym}]")
            if price <= _ZERO:
                raise InvalidDomainValueError(f"mark price for {sym} must be > 0; got {price}")
            equity += pos.qty * price
        if include_dust:
            for sym, dust_bal in self.dust.items():
                if sym in mark_prices:
                    price = ensure_finite_decimal(mark_prices[sym], f"mark_price[{sym}]")
                    equity += dust_bal.qty * price
        return equity

    def mark_equity(
        self,
        mark_prices: Mapping[Symbol, Decimal],
        *,
        as_of_utc: datetime,
    ) -> PortfolioState:
        """Update equity_hwm and UTC daily_start_equity snapshot."""
        utc_dt = ensure_utc(as_of_utc)
        equity = self.compute_equity(mark_prices)
        new_hwm = max(self.equity_hwm, equity)
        current_date = utc_dt.date()
        if self.daily_start_date is None or current_date > self.daily_start_date:
            new_daily_start = equity
            new_daily_date = current_date
        else:
            new_daily_start = self.daily_start_equity
            new_daily_date = self.daily_start_date
        return replace(
            self,
            equity_hwm=new_hwm,
            daily_start_equity=new_daily_start,
            daily_start_date=new_daily_date,
        )
