#!/usr/bin/env bash
# The one command that runs the unit tests — locally and in CI.
#
# No database, no network, no API keys: everything here is pure logic with
# mocked I/O, so it is safe to run anywhere. DB-backed assertions live in
# cold_war_dbt/tests and run under `dbt test`, not here.
#
#   ./scripts/test.sh              # use `python` from PATH
#   PYTHON=.venv/bin/python ./scripts/test.sh
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-python}"
exec "$PY" -m unittest discover -s tests -v
