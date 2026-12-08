"""Command-line interface for the trading bot."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Annotated, Literal

import structlog
import typer

from bot.adapters.binance_vision_data import BinanceVisionDataAdapter
from bot.adapters.ccxt_exchange import CcxtExchangePort
from bot.adapters.ccxt_market_data import CcxtMarketDataAdapter
from bot.adapters.shadow_exchange import ShadowExchangePort
from bot.alerts import AlertSeverity, HttpNotifier
from bot.backtest import (
    BacktestSimulator,
    default_bybit_spot_rules,
    run_is_oos_split,
    run_parameter_sensitivity,
    run_walk_forward,
    write_backtest_artifacts,
    write_validation_artifacts,
)
from bot.config import load_config, load_secrets
from bot.data import MarketDataPort, ParquetCandleStore, sync_ohlcv
from bot.domain import MarketRules, PortfolioState, Symbol, Timeframe
from bot.execution import (
    FLAG_CONSECUTIVE_REJECTIONS,
    FLAG_KILL_SWITCH_ACTIVE,
    FLAG_RECONCILIATION_HALTED,
    ExchangePort,
    ExecutionEngine,
    flatten_all,
    reconcile_state,
)
from bot.logging import configure_logging
from bot.runtime import (
    InstanceLock,
    TradingDaemon,
    audit_shadow_parity,
    export_ledger_csv,
    write_parity_artifacts,
)
from bot.storage import SqliteStateRepository

app = typer.Typer(
    name="bot",
    no_args_is_help=True,
    help="Long-only crypto spot trend-following trading bot.",
)
data_app = typer.Typer(no_args_is_help=True, help="Market data ingestion and validation.")
app.add_typer(data_app, name="data")

_DEFAULT_CONFIG = Path("config/shadow.toml")
_DEFAULT_BACKTEST_CONFIG = Path("config/backtest.toml")


def _not_implemented(phase_hint: str) -> None:
    typer.echo(f"Command not yet implemented; scheduled for {phase_hint}.", err=True)
    raise typer.Exit(code=2)


@app.command("config-check")
def config_check(
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to TOML config file."),
    ] = _DEFAULT_CONFIG,
) -> None:
    """Validate configuration and print its deterministic SHA-256 config_hash."""
    cfg = load_config(config)
    configure_logging(
        level=cfg.observability.log_level,
        log_json=cfg.observability.log_json,
        log_file=None,
    )
    logger = structlog.get_logger(__name__)
    digest = cfg.config_hash()
    logger.info("config_validated", mode=cfg.mode, config_hash=digest)
    typer.echo(f"OK mode={cfg.mode} config_hash={digest}")


@data_app.command("sync")
def data_sync(
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to TOML config file."),
    ] = _DEFAULT_CONFIG,
    source: Annotated[
        Literal["bybit", "binance"] | None,
        typer.Option("--source", help="Historical OHLCV source (bybit or binance)."),
    ] = None,
    symbols: Annotated[
        str | None,
        typer.Option("--symbols", help="Comma-separated spot pairs (defaults to config universe)."),
    ] = None,
    timeframe: Annotated[
        str | None,
        typer.Option("--timeframe", help="Candle timeframe (defaults to config timeframe)."),
    ] = None,
    since: Annotated[
        str,
        typer.Option("--since", help="UTC start date (YYYY-MM-DD)."),
    ] = "2020-01-01",
) -> None:
    """Download and validate historical OHLCV candles into local Parquet storage."""
    cfg = load_config(config)
    configure_logging(
        level=cfg.observability.log_level,
        log_json=cfg.observability.log_json,
        log_file=cfg.storage.log_file,
        retention_days=cfg.observability.log_retention_days,
    )
    raw_symbols = symbols.split(",") if symbols is not None else list(cfg.exchange.universe)
    parsed_symbols = [Symbol.parse(s) for s in raw_symbols if s.strip()]
    tf = Timeframe(timeframe or cfg.strategy.timeframe)
    since_dt = datetime.combine(date.fromisoformat(since), time.min, tzinfo=UTC)
    resolved_source = source or cfg.backtest.data_source

    adapter: MarketDataPort
    binance_adapter: BinanceVisionDataAdapter | None = None
    if resolved_source == "binance":
        binance_adapter = BinanceVisionDataAdapter()
        adapter = binance_adapter
    else:
        adapter = CcxtMarketDataAdapter(metadata_refresh_hours=cfg.exchange.metadata_refresh_hours)

    store = ParquetCandleStore(
        raw_dir=cfg.storage.raw_data_dir,
        curated_dir=cfg.storage.curated_data_dir,
        exchange=resolved_source,
    )
    try:
        results = sync_ohlcv(
            adapter,
            store,
            symbols=parsed_symbols,
            timeframe=tf,
            since_utc=since_dt,
            grace_seconds=cfg.strategy.bar_close_grace_seconds,
        )
    finally:
        if binance_adapter is not None:
            binance_adapter.close()

    for sym, res in results.items():
        typer.echo(
            f"[{resolved_source}] {sym.value} ({tf.value}): new={res.new_closed_bars} "
            f"total={res.total_curated_bars} gaps={len(res.validation.missing_timestamps)} "
            f"valid={res.validation.valid}"
        )


@app.command("backtest")
def backtest(
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to backtest TOML config."),
    ] = _DEFAULT_BACKTEST_CONFIG,
    source: Annotated[
        Literal["bybit", "binance"] | None,
        typer.Option("--source", help="Curated OHLCV source folder (bybit or binance)."),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Output directory for backtest artifacts."),
    ] = None,
    validate: Annotated[
        bool,
        typer.Option("--validate", help="Run IS/OOS split, walk-forward, and sensitivity sweep."),
    ] = False,
    split_date: Annotated[
        str,
        typer.Option("--split-date", help="UTC IS/OOS split date (YYYY-MM-DD)."),
    ] = "2024-01-01",
) -> None:
    """Run deterministic event-driven backtest and generate validation metrics."""
    cfg = load_config(config)
    configure_logging(
        level=cfg.observability.log_level,
        log_json=cfg.observability.log_json,
        log_file=cfg.storage.log_file,
        retention_days=cfg.observability.log_retention_days,
    )
    resolved_source = source or cfg.backtest.data_source
    store = ParquetCandleStore(
        raw_dir=cfg.storage.raw_data_dir,
        curated_dir=cfg.storage.curated_data_dir,
        exchange=resolved_source,
    )
    tf = Timeframe(cfg.strategy.timeframe)
    candles_by_symbol = {}
    for raw_sym in cfg.exchange.universe:
        sym = Symbol.parse(raw_sym)
        try:
            candles_by_symbol[sym] = store.load_curated(sym, tf)
        except FileNotFoundError as exc:
            typer.echo(
                f"Missing curated dataset for {sym.value}: {exc}. Run `bot data sync` first.",
                err=True,
            )
            raise typer.Exit(code=2) from exc

    result = BacktestSimulator(cfg).run(candles_by_symbol)
    run_stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target_dir = out if out is not None else cfg.storage.runs_dir / f"backtest_{run_stamp}"
    write_backtest_artifacts(result, target_dir)

    m = result.metrics
    typer.echo(
        f"Backtest complete -> {target_dir} | "
        f"return={m.total_return_pct:.2%} sharpe={m.sharpe_ratio:.2f} "
        f"max_dd={m.max_drawdown_pct:.2%} trades={m.trade_count} "
        f"gate={'PASS' if m.gate_passed else 'FAIL'}"
    )
    if validate:
        split_dt = datetime.combine(date.fromisoformat(split_date), time.min, tzinfo=UTC)
        split_res = run_is_oos_split(cfg, candles_by_symbol, split_ts=split_dt)
        wf_windows = run_walk_forward(cfg, candles_by_symbol)
        sens = run_parameter_sensitivity(cfg, candles_by_symbol)
        write_validation_artifacts(
            split_result=split_res,
            walk_forward=wf_windows,
            sensitivity=sens,
            out_dir=target_dir,
        )
        oos = split_res.out_of_sample.metrics
        typer.echo(
            f"Validation complete -> {target_dir / 'validation.md'} | "
            f"OOS sharpe={oos.sharpe_ratio:.2f} OOS max_dd={oos.max_drawdown_pct:.2%} "
            f"OOS pf={oos.profit_factor:.2f} OOS trades={oos.trade_count} | "
            f"sensitivity profitable={sens.profitable_fraction:.1%} "
            f"sharpe>=0.8={sens.sharpe_above_0_8_fraction:.1%}"
        )


@app.command("run")
def run(
    mode: Annotated[
        Literal["shadow", "live"],
        typer.Option("--mode", help="Execution mode: shadow or live."),
    ] = "shadow",
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to runtime TOML config."),
    ] = _DEFAULT_CONFIG,
    source: Annotated[
        Literal["bybit", "binance"] | None,
        typer.Option("--source", help="Shadow market-data source (bybit or binance)."),
    ] = None,
    max_cycles: Annotated[
        int | None,
        typer.Option("--max-cycles", help="Optional maximum bar cycles before clean exit."),
    ] = None,
) -> None:
    """Start the 4h bar-aligned trading daemon."""
    cfg = load_config(config).model_copy(update={"mode": mode})
    configure_logging(
        level=cfg.observability.log_level,
        log_json=cfg.observability.log_json,
        log_file=cfg.storage.log_file,
        retention_days=cfg.observability.log_retention_days,
    )
    resolved_source = source or ("bybit" if mode == "live" else cfg.backtest.data_source)
    if mode == "live" and resolved_source != "bybit":
        typer.echo("Live mode only supports --source bybit.", err=True)
        raise typer.Exit(code=2)

    secrets = load_secrets()
    if mode == "live" and (secrets.bybit_api_key is None or secrets.bybit_api_secret is None):
        typer.echo("Live mode requires BYBIT_API_KEY and BYBIT_API_SECRET in env/.env.", err=True)
        raise typer.Exit(code=2)

    notifier = HttpNotifier(
        secrets,
        timeout_seconds=float(cfg.observability.alert_timeout_seconds),
    )
    binance_md: BinanceVisionDataAdapter | None = None
    exchange: ExchangePort
    if mode == "shadow":
        market_data: MarketDataPort
        default_rules: dict[Symbol, MarketRules] | None = None
        if resolved_source == "binance":
            binance_md = BinanceVisionDataAdapter()
            market_data = binance_md
            default_rules = {
                Symbol.parse(s): default_bybit_spot_rules(Symbol.parse(s))
                for s in cfg.exchange.universe
            }
        else:
            market_data = CcxtMarketDataAdapter(
                metadata_refresh_hours=cfg.exchange.metadata_refresh_hours
            )
        exchange = ShadowExchangePort(
            market_data=market_data,
            initial_cash_usdt=cfg.backtest.initial_equity_usdt,
            fee_bps=cfg.execution.backtest_fee_bps,
            quote_currency=cfg.exchange.quote_currency,
            market_rules=default_rules,
        )
    else:
        exchange = CcxtExchangePort(
            secrets=secrets,
            metadata_refresh_hours=cfg.exchange.metadata_refresh_hours,
        )

    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        daemon = TradingDaemon(
            config=cfg,
            exchange=exchange,
            repo=repo,
            notifier=notifier,
        )
        daemon.run(max_cycles=max_cycles)
    finally:
        repo.close()
        notifier.close()
        if binance_md is not None:
            binance_md.close()


@app.command("status")
def status(
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to runtime TOML config."),
    ] = _DEFAULT_CONFIG,
) -> None:
    """Display persisted positions, open orders, equity, and circuit-breaker flags."""
    cfg = load_config(config)
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        portfolio = repo.load_portfolio_state()
        active_orders = repo.list_active_orders()
        kill_sw = repo.get_bool_flag(FLAG_KILL_SWITCH_ACTIVE)
        rec_halt = repo.get_bool_flag(FLAG_RECONCILIATION_HALTED)
        rej = repo.get_flag(FLAG_CONSECUTIVE_REJECTIONS) or "0"
    finally:
        repo.close()

    typer.echo(
        f"mode={cfg.mode} db={cfg.storage.db_path} "
        f"kill_switch={kill_sw} reconcile_halted={rec_halt} consecutive_rejections={rej}"
    )
    if portfolio is None:
        typer.echo("portfolio=uninitialized active_orders=0")
        return

    typer.echo(
        f"cash_usdt={portfolio.cash_usdt} reserved_usdt={portfolio.reserved_usdt} "
        f"hwm={portfolio.equity_hwm} positions={len(portfolio.positions)} "
        f"dust={len(portfolio.dust)} active_orders={len(active_orders)}"
    )
    for sym, pos in sorted(portfolio.positions.items()):
        typer.echo(
            f"  POS {sym.value}: qty={pos.qty} entry={pos.avg_entry_price} "
            f"stop={pos.stop_price} highest_close={pos.highest_close}"
        )
    for ord_item in active_orders:
        typer.echo(
            f"  ORD {ord_item.client_order_id}: {ord_item.symbol.value} {ord_item.side.value} "
            f"{ord_item.status.value} filled={ord_item.filled_qty}/{ord_item.qty}"
        )


@app.command("reconcile")
def reconcile(
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to runtime TOML config."),
    ] = _DEFAULT_CONFIG,
) -> None:
    """Reconcile local SQLite state against live exchange balances and orders."""
    cfg = load_config(config)
    configure_logging(
        level=cfg.observability.log_level,
        log_json=cfg.observability.log_json,
        log_file=cfg.storage.log_file,
        retention_days=cfg.observability.log_retention_days,
    )
    secrets = load_secrets()
    exchange = CcxtExchangePort(
        secrets=secrets,
        metadata_refresh_hours=cfg.exchange.metadata_refresh_hours,
    )
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        now_utc = datetime.now(UTC)
        portfolio = repo.load_portfolio_state() or PortfolioState.initial(
            cfg.backtest.initial_equity_usdt,
            as_of_utc=now_utc,
        )
        all_markets = exchange.load_markets()
        rules_by_sym: dict[Symbol, MarketRules] = {
            Symbol.parse(s): all_markets[Symbol.parse(s)]
            for s in cfg.exchange.universe
            if Symbol.parse(s) in all_markets
        }
        report = reconcile_state(
            exchange=exchange,
            repo=repo,
            portfolio=portfolio,
            rules_by_symbol=rules_by_sym,
            quote_currency=cfg.exchange.quote_currency,
            now_utc=now_utc,
        )
        if report.reconciled_orders:
            marks = {sym: exchange.fetch_ticker(sym).last for sym in report.portfolio.positions}
            repo.save_portfolio_state(report.portfolio, mark_prices=marks, as_of_utc=now_utc)
    finally:
        repo.close()

    if report.clean:
        typer.echo(f"RECONCILE CLEAN (reconciled_orders={len(report.reconciled_orders)})")
        return

    for err in report.mismatches:
        typer.echo(f"MISMATCH: {err}", err=True)
    raise typer.Exit(code=1)


@app.command("flatten")
def flatten(
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to runtime TOML config."),
    ] = _DEFAULT_CONFIG,
    confirm: Annotated[
        bool,
        typer.Option("--confirm", help="Required confirmation flag to cancel and liquidate."),
    ] = False,
) -> None:
    """Emergency kill-switch: cancel all open orders and flatten non-dust positions."""
    if not confirm:
        typer.echo("Refusing to flatten without --confirm.", err=True)
        raise typer.Exit(code=2)

    cfg = load_config(config)
    configure_logging(
        level=cfg.observability.log_level,
        log_json=cfg.observability.log_json,
        log_file=cfg.storage.log_file,
        retention_days=cfg.observability.log_retention_days,
    )
    secrets = load_secrets()
    exchange = CcxtExchangePort(
        secrets=secrets,
        metadata_refresh_hours=cfg.exchange.metadata_refresh_hours,
    )
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        now_utc = datetime.now(UTC)
        portfolio = repo.load_portfolio_state() or PortfolioState.initial(
            cfg.backtest.initial_equity_usdt,
            as_of_utc=now_utc,
        )
        all_markets = exchange.load_markets()
        rules_by_sym = {
            Symbol.parse(s): all_markets[Symbol.parse(s)]
            for s in cfg.exchange.universe
            if Symbol.parse(s) in all_markets
        }
        engine = ExecutionEngine(
            exchange=exchange,
            repo=repo,
            exec_config=cfg.execution,
            mode=cfg.mode,
        )
        report = flatten_all(
            exchange=exchange,
            repo=repo,
            engine=engine,
            portfolio=portfolio,
            rules_by_symbol=rules_by_sym,
            now_utc=now_utc,
        )
        marks = {sym: exchange.fetch_ticker(sym).last for sym in report.portfolio.positions}
        repo.save_portfolio_state(report.portfolio, mark_prices=marks, as_of_utc=now_utc)
    finally:
        repo.close()

    typer.echo(
        f"FLATTEN COMPLETE: canceled_open={report.canceled_open_orders} "
        f"sell_orders={len(report.sell_outcomes)}"
    )


@app.command("export-ledger")
def export_ledger(
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to runtime TOML config."),
    ] = _DEFAULT_CONFIG,
    fmt: Annotated[
        Literal["csv"],
        typer.Option("--format", help="Export format."),
    ] = "csv",
    out: Annotated[
        Path,
        typer.Option("--out", help="Destination output file."),
    ] = Path("runs/ledger.csv"),
) -> None:
    """Export immutable order, fill, fee, and equity history for auditing."""
    _ = fmt
    cfg = load_config(config)
    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        count = export_ledger_csv(repo, out)
    finally:
        repo.close()
    typer.echo(f"Exported {count} fills to {out}")


@app.command("preflight")
def preflight(
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to runtime TOML config."),
    ] = _DEFAULT_CONFIG,
    source: Annotated[
        Literal["bybit", "binance"] | None,
        typer.Option("--source", help="Market-data source to verify (bybit or binance)."),
    ] = None,
    check_network: Annotated[
        bool,
        typer.Option("--check-network/--no-check-network", help="Probe live market data feed."),
    ] = True,
    send_test_alert: Annotated[
        bool,
        typer.Option("--send-test-alert", help="Send an INFO test alert to configured channels."),
    ] = False,
) -> None:
    """Verify config, secrets, SQLite, OS lock, market data, and alert channels before burn-in."""
    cfg = load_config(config)
    secrets = load_secrets()
    resolved_source = source or ("bybit" if cfg.mode == "live" else cfg.backtest.data_source)

    if cfg.mode == "live" and (secrets.bybit_api_key is None or secrets.bybit_api_secret is None):
        typer.echo("FAIL: live mode requires BYBIT_API_KEY and BYBIT_API_SECRET", err=True)
        raise typer.Exit(code=2)

    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        kill_sw = repo.get_bool_flag(FLAG_KILL_SWITCH_ACTIVE)
        rec_halt = repo.get_bool_flag(FLAG_RECONCILIATION_HALTED)
    finally:
        repo.close()

    with InstanceLock(cfg.storage.lock_file):
        pass

    has_tg = secrets.telegram_bot_token is not None and bool(secrets.telegram_chat_id)
    has_dc = secrets.discord_webhook_url is not None
    has_hc = secrets.heartbeat_ping_url is not None
    typer.echo(
        f"CONFIG OK mode={cfg.mode} source={resolved_source} hash={cfg.config_hash()[:12]} "
        f"kill_switch={kill_sw} reconcile_halted={rec_halt}"
    )
    typer.echo(
        f"SECRETS OK telegram={has_tg} discord={has_dc} heartbeat={has_hc} "
        f"bybit_keys={secrets.bybit_api_key is not None} testnet={secrets.bybit_testnet}"
    )

    if check_network:
        tf = Timeframe(cfg.strategy.timeframe)
        first_sym = Symbol.parse(cfg.exchange.universe[0])
        binance_md: BinanceVisionDataAdapter | None = None
        md: MarketDataPort
        if resolved_source == "binance":
            binance_md = BinanceVisionDataAdapter()
            md = binance_md
        else:
            md = CcxtMarketDataAdapter(metadata_refresh_hours=cfg.exchange.metadata_refresh_hours)
        try:
            candles = md.fetch_ohlcv(first_sym, tf, limit=2)
            book = md.fetch_order_book(first_sym, limit=5)
        finally:
            if binance_md is not None:
                binance_md.close()
        latest_ts = candles[-1].timestamp.isoformat() if candles else "none"
        typer.echo(
            f"FEED OK {first_sym.value}: bars={len(candles)} latest={latest_ts} "
            f"bid={book.best_bid} ask={book.best_ask} spread={book.spread_pct:.6f}"
        )

    if send_test_alert:
        notifier = HttpNotifier(
            secrets,
            timeout_seconds=float(cfg.observability.alert_timeout_seconds),
        )
        try:
            notifier.notify(
                AlertSeverity.INFO,
                "Preflight check",
                f"mode={cfg.mode} source={resolved_source} ready",
            )
            notifier.ping_heartbeat()
        finally:
            notifier.close()
        typer.echo("ALERTS SENT (check Telegram/Discord/Heartbeat)")


@app.command("parity-check")
def parity_check(
    config: Annotated[
        Path,
        typer.Option("--config", help="Path to shadow TOML config."),
    ] = _DEFAULT_CONFIG,
    source: Annotated[
        Literal["bybit", "binance"] | None,
        typer.Option("--source", help="Curated OHLCV source folder (bybit or binance)."),
    ] = None,
    sync_first: Annotated[
        bool,
        typer.Option("--sync-first", help="Refresh curated OHLCV candles before auditing parity."),
    ] = False,
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Output directory for parity.json and parity.md."),
    ] = None,
) -> None:
    """Audit Shadow Mode orders and slippage against a fresh BacktestSimulator run."""
    cfg = load_config(config)
    resolved_source = source or cfg.backtest.data_source
    tf = Timeframe(cfg.strategy.timeframe)
    symbols = [Symbol.parse(s) for s in cfg.exchange.universe]

    store = ParquetCandleStore(
        raw_dir=cfg.storage.raw_data_dir,
        curated_dir=cfg.storage.curated_data_dir,
        exchange=resolved_source,
    )
    if sync_first:
        binance_md: BinanceVisionDataAdapter | None = None
        adapter: MarketDataPort
        if resolved_source == "binance":
            binance_md = BinanceVisionDataAdapter()
            adapter = binance_md
        else:
            adapter = CcxtMarketDataAdapter(
                metadata_refresh_hours=cfg.exchange.metadata_refresh_hours
            )
        try:
            sync_ohlcv(
                adapter,
                store,
                symbols=symbols,
                timeframe=tf,
                since_utc=datetime(2020, 1, 1, tzinfo=UTC),
                grace_seconds=cfg.strategy.bar_close_grace_seconds,
            )
        finally:
            if binance_md is not None:
                binance_md.close()

    candles_by_symbol = {}
    for sym in symbols:
        try:
            candles_by_symbol[sym] = store.load_curated(sym, tf)
        except FileNotFoundError as exc:
            typer.echo(
                f"Missing curated dataset for {sym.value} ({resolved_source}): {exc}. "
                "Run `bot data sync` or pass --sync-first.",
                err=True,
            )
            raise typer.Exit(code=2) from exc

    repo = SqliteStateRepository(cfg.storage.db_path)
    try:
        report = audit_shadow_parity(
            config=cfg,
            repo=repo,
            candles_by_symbol=candles_by_symbol,
        )
    finally:
        repo.close()

    run_stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target_dir = out if out is not None else cfg.storage.runs_dir / f"parity_{run_stamp}"
    write_parity_artifacts(report, target_dir)

    typer.echo(
        f"Parity audit -> {target_dir / 'parity.md'} | "
        f"status={'PASS' if report.passed else 'FAIL'} "
        f"parity={report.signal_parity_pct:.2%} "
        f"shadow_events={report.shadow_event_count} "
        f"backtest_events={report.backtest_event_count} "
        f"avg_slippage_bps={report.avg_slippage_bps:.2f}"
    )
    if not report.passed:
        for fail in report.failures:
            typer.echo(f"  FAIL: {fail}", err=True)
        raise typer.Exit(code=1)
