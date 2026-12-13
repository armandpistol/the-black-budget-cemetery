# AGENTS.md — THE BLACK-BUDGET CEMETERY

Instructions for any agent working in this repo. Read `README.md` first: it is the
authoritative description of the stack and the sectors. This file describes how to work
here, not what the product is.

## Host constraints (non-negotiable)

- Dev/build host: Lenovo Legion 5 — Ryzen 7 4800H, 64 GB RAM, **GTX 1660 Ti with 6 GB VRAM**.
- 6 GB is the hard ceiling for anything loaded locally. Do not propose a local model, batch
  size, or image resolution that exceeds it. The 2-page stitcher is deliberately tuned to
  800px pages / 4096 context for exactly this reason — treat those numbers as load-bearing.
- Heavy inference is remote by design: vision via `Qwen 2.5-VL 7B` on host Ollama, audio via
  `Whisper Large v3 Turbo` on Groq. Never move Whisper in-process without checking VRAM first.
- If `nvidia-smi` fails with NVML driver/library mismatch, the driver is stale, not broken —
  see the `nvidia-driver-mismatch` skill. Verify the GPU before blaming the pipeline.

## Environment

- Python **3.11** in `.venv/` (`.venv/bin/python`). Do not run system python against this repo.
- Airflow 2.9 runs in Docker Compose (`docker-compose.yml`), `LocalExecutor`, UI on `:8080`.
  Containers are long-running and `unless-stopped`: never `docker compose down -v` — that
  drops the `postgres_db_volume` metadata DB.
- `~/.dbt/profiles.yml` is bind-mounted read-only into the Airflow containers. dbt profile
  name is `cold_war_dbt`; do not commit profiles or credentials.
- In containers `PYTHONPATH=/opt/airflow`, so imports are `from src.ingestion...`. Keep that
  root-relative import style; don't rewrite to relative imports.
- Supabase hosts the real data (`pgvector` 768-dim HNSW + `PostGIS` 4326). Local Postgres is
  **only** Airflow's metadata store — never point dbt or app logic at it.

## Verification gates

Never claim a change works without running it:

- dbt: `dbt run` then `dbt test` in `cold_war_dbt/` against the Supabase target. `models/schema.yml`
  and `models/staging/sources.yml` hold the contracts; a new mart column needs a test.
- Python: `.venv/bin/python -m py_compile <files>` at minimum; prefer a real import of the
  module, since the DAG imports `src.*` at parse time and a broken import silently breaks
  the whole DAG.
- Airflow: after editing `dags/`, check the scheduler log or UI for parse errors before saying
  the DAG is fine. `catchup=False`, `schedule_interval="@weekly"` — do not change the schedule
  without being asked.
- `tests/` and `cold_war_dbt/tests/` are currently empty placeholders. Do not describe the
  repo as "tested" on the strength of dbt schema tests alone; be precise about what ran.

## Data & secrets

- `.env` is gitignored and mounted into containers. Never print, echo, log, or commit its
  contents — not even partially, not even in error output.
- `data/raw/` is gitignored: ingestion artifacts are regenerated, never committed.
- Pydantic v2 (`src/models/schemas.py`, `BlackBudgetCemeterySchema`) is the data contract
  between extraction and storage. Change the schema and the loader and the dbt staging model
  together, or rows will silently fail validation.

## Git

- `origin` → GitHub portfolio repo. `hf` → Hugging Face Spaces, **live production**.
- Never push to `hf` without an explicit instruction in the current conversation. A push
  there is a deploy to armandpistol.dev.
- Commit messages in this repo use conventional prefixes (`feat`, `fix`, `perf`, `docs`)
  scoped by area, e.g. `perf(vlm): ...`. Match that.
- Leave the tree clean before finishing, or say plainly what is dirty and why.

## Style

- Python 3.11+, type hints on public functions, Pydantic v2 for anything crossing a boundary.
- SQL: explicit column lists, no `SELECT *` in marts, keep the longitude hemisphere guardrail.
- Prefer surgical log reads (`tail -n 40`, `grep -n`) over dumping Airflow logs into context.
- Explain *why* an anomaly happened before changing code to silence it.
