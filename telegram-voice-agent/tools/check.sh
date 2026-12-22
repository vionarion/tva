#!/usr/bin/env bash
# Lint and test the bot: ./tools/check.sh
set -euo pipefail
cd "$(dirname "$0")/.."

.venv/bin/ruff check agent_bot tests
.venv/bin/python -m pytest tests -q
