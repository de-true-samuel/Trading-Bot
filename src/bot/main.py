"""Package entrypoint delegating to the Typer CLI."""

from __future__ import annotations

from bot.cli import app


def main() -> None:
    """Run the trading bot CLI application."""
    app()


if __name__ == "__main__":
    main()
