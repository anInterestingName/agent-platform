#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

echo "==> Running ruff format --check..."
uv run ruff format --check .
echo "ruff format --check passed."

echo ""
echo "==> Running ruff check..."
uv run ruff check .
echo "ruff check passed."

echo ""
echo "==> Running pyright..."
uv run pyright
echo "pyright passed."

echo ""
echo "==> Running pytest (with coverage)..."
uv run pytest -v --cov=core --cov=apps --cov=channels --cov=agents --cov-report=term-missing
echo "pytest passed."

echo ""
echo "All checks passed successfully!"
