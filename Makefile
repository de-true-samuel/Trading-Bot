.PHONY: lint type test check

lint:
	uv run ruff check .
	uv run ruff format --check .

type:
	uv run python -m mypy

test:
	uv run python -m pytest

check: lint type test
