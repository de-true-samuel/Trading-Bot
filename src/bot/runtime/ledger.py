"""Audit and tax ledger CSV export from SQLite persistence."""

from __future__ import annotations

import csv
from pathlib import Path

from bot.storage import SqliteStateRepository


def export_ledger_csv(repo: SqliteStateRepository, out_path: Path) -> int:
    """Export fills joined with order metadata to a deterministic CSV ledger."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    orders_by_cid = {o.client_order_id: o for o in repo.list_all_orders()}
    fills = repo.list_all_fills()

    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "fill_id",
                "client_order_id",
                "exchange_order_id",
                "timestamp_utc",
                "bar_ts_utc",
                "symbol",
                "side",
                "qty",
                "price",
                "quote_notional",
                "fee_amount",
                "fee_asset",
                "order_status",
            ]
        )
        for fill in fills:
            order = orders_by_cid.get(fill.client_order_id)
            writer.writerow(
                [
                    fill.fill_id,
                    fill.client_order_id,
                    order.exchange_order_id if order is not None else "",
                    fill.timestamp.isoformat(),
                    order.bar_ts.isoformat() if order is not None else "",
                    fill.symbol.value,
                    fill.side.value,
                    str(fill.qty),
                    str(fill.price),
                    str(fill.quote_notional),
                    str(fill.fee_amount),
                    fill.fee_asset,
                    order.status.value if order is not None else "",
                ]
            )
    return len(fills)
