from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from bot.domain import (
    Fill,
    MarketRules,
    Order,
    OrderStatus,
    OrderType,
    PortfolioState,
    Side,
    Symbol,
    TimeInForce,
)
from bot.storage import SqliteStateRepository

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_BTC = Symbol.parse("BTC/USDT")
_RULES = MarketRules(_BTC, Decimal("0.0001"), Decimal("0.1"), Decimal("0.0001"), Decimal("10"))


def test_sqlite_repo_migrations_runs_orders_fills_and_portfolio_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    repo = SqliteStateRepository(db_path)
    try:
        repo.create_run(
            run_id="run-1",
            mode="shadow",
            started_at=_T0,
            config_hash="abc123",
        )
        run_rec = repo.get_run("run-1")
        assert run_rec is not None
        assert run_rec.status == "RUNNING"

        order = Order(
            client_order_id="tb-sh-BTCUSDT-1767225600-b-01",
            symbol=_BTC,
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            qty=Decimal("0.1000"),
            limit_price=Decimal("50000.0"),
            bar_ts=_T0,
            created_at=_T0,
            updated_at=_T0,
            status=OrderStatus.OPEN,
            exchange_order_id="ex-1",
        )
        repo.upsert_order(order, run_id="run-1")
        assert len(repo.list_active_orders()) == 1

        fill = Fill(
            fill_id="fill-1",
            client_order_id=order.client_order_id,
            symbol=_BTC,
            side=Side.BUY,
            qty=Decimal("0.1000"),
            price=Decimal("50000.0"),
            fee_amount=Decimal("0.0001"),
            fee_asset="BTC",
            timestamp=_T0 + timedelta(seconds=2),
        )
        order = order.apply_fill(fill)
        assert repo.record_fill(fill) is True
        assert repo.record_fill(fill) is False  # idempotent
        repo.upsert_order(order, run_id="run-1")
        assert repo.list_active_orders() == []

        loaded_order = repo.get_order(order.client_order_id)
        assert loaded_order is not None
        assert loaded_order.status is OrderStatus.FILLED
        assert loaded_order.applied_fill_ids == frozenset({"fill-1"})
        assert len(repo.list_fills_for_order(order.client_order_id)) == 1
        assert len(repo.list_all_fills()) == 1
        assert len(repo.list_all_orders()) == 1

        # Portfolio with open position + dust + cooldown
        pf = PortfolioState.initial(Decimal("10000"), as_of_utc=_T0).apply_fill(
            fill, _RULES, initial_stop_price=Decimal("47500")
        )
        # Add partial sell leaving dust and setting cooldown
        sell_dust = Fill(
            fill_id="fill-2",
            client_order_id=order.client_order_id,
            symbol=_BTC,
            side=Side.SELL,
            qty=Decimal("0.0998"),
            price=Decimal("51000"),
            fee_amount=Decimal("5.0"),
            fee_asset="USDT",
            timestamp=_T0 + timedelta(hours=4),
        )
        pf = pf.apply_fill(
            sell_dust,
            _RULES,
            stop_exit_cooldown_until=_T0 + timedelta(hours=16),
        )
        pf = pf.mark_equity({_BTC: Decimal("51000")}, as_of_utc=_T0 + timedelta(hours=4))
        repo.save_portfolio_state(
            pf,
            mark_prices={_BTC: Decimal("51000")},
            as_of_utc=_T0 + timedelta(hours=4),
            run_id="run-1",
        )

        loaded_pf = repo.load_portfolio_state()
        assert loaded_pf is not None
        assert loaded_pf.cash_usdt == pf.cash_usdt
        assert loaded_pf.dust[_BTC].qty == Decimal("0.0001")
        assert loaded_pf.cooldown_until_bar_ts[_BTC] == _T0 + timedelta(hours=16)
        assert len(repo.list_equity_snapshots()) == 1

        repo.set_flag("kill_switch_active", "true", updated_at=_T0)
        assert repo.get_bool_flag("kill_switch_active") is True
        repo.delete_flag("kill_switch_active")
        assert repo.get_bool_flag("kill_switch_active") is False

        # Rollback verification
        def _abort_tx() -> None:
            with repo.transaction():
                repo.set_flag("should_rollback", "1", updated_at=_T0)
                raise RuntimeError("abort")

        with pytest.raises(RuntimeError):
            _abort_tx()
        assert repo.get_flag("should_rollback") is None

        repo.finish_run("run-1", ended_at=_T0 + timedelta(hours=8), status="STOPPED")
        finished = repo.get_run("run-1")
        assert finished is not None
        assert finished.status == "STOPPED"
    finally:
        repo.close()
