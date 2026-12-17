#!/usr/bin/env python
"""One-off: move raw.forensic_intelligence embeddings into Nomic's document subspace.

Why this exists: `nomic-embed-text` is asymmetric — documents embed as
"search_document: …", queries as "search_query: …". The forensic rows were
written without either prefix, so any prefixed query (the private vault's
convention) is compared across two different spaces.

Chain: raw.forensic_intelligence -> stg_forensic_intelligence -> mart_forensic_matrix
both copy `embedding` verbatim, so this pass belongs at the raw layer. Re-embedding
the mart directly is silently undone by the next `dbt run`.

    --dry-run   compute and compare, write nothing
    --apply     back up the old vectors, then overwrite

Rollback (the backup is taken before the first write, once, and never overwritten):

    UPDATE raw.forensic_intelligence f
       SET embedding = b.embedding
      FROM raw.forensic_intelligence_emb_backup b
     WHERE f.nara_id = b.nara_id;

After --apply, run `dbt run` so the mart picks up the new vectors, and make sure
embed_query_text() is prefixing queries at the same time.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

import litellm
import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import RealDictCursor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.ingestion.reference_rag_loader import NOMIC_DOC_PREFIX, NOMIC_QUERY_PREFIX  # noqa: E402

EMBED_MODEL = "ollama/nomic-embed-text"
EXPECTED_DIMS = 768
BATCH = 8
PROBE_QUERY = "radar sighting over a uranium mine"


def connect() -> psycopg2.extensions.connection:
    url = os.getenv("SUPABASE_SESSION_URL") or os.getenv("SUPABASE_POOLER_URL")
    if not url:
        raise SystemExit("Missing SUPABASE_SESSION_URL / SUPABASE_POOLER_URL in .env")
    conn = psycopg2.connect(url)
    conn.autocommit = False
    return conn


def ollama_urls() -> list[str]:
    primary = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    urls = [primary]
    for extra in ("http://localhost:11434", "http://localhost:11435"):
        if extra not in urls:
            urls.append(extra)
    return urls


def embed(texts: list[str]) -> list[list[float]]:
    """Embed a batch, trying each Ollama endpoint before giving up."""
    last: Exception | None = None
    for url in ollama_urls():
        try:
            resp = litellm.embedding(model=EMBED_MODEL, input=texts, api_base=url, timeout=120)
            vectors = [item["embedding"] for item in resp.data]
            if len(vectors) != len(texts):
                raise RuntimeError(f"expected {len(texts)} vectors, got {len(vectors)}")
            for v in vectors:
                if len(v) != EXPECTED_DIMS:
                    raise RuntimeError(f"expected {EXPECTED_DIMS}-dim, got {len(v)}")
                if not any(v):
                    raise RuntimeError("all-zero embedding returned")
            return vectors
        except Exception as exc:  # noqa: BLE001 - try the next endpoint
            last = exc
    raise SystemExit(f"Embedding failed on every endpoint. Last error: {last}")


def cosine(a: list[float], b: list[float]) -> float:
    import math

    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def load_rows(cur) -> list[dict[str, Any]]:
    cur.execute(
        """
        SELECT nara_id, document_title, pristine_transcript, embedding::text AS emb_text
        FROM raw.forensic_intelligence
        ORDER BY nara_id
        """
    )
    rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["old"] = [float(x) for x in r["emb_text"].strip("[]").split(",")]
    return rows


def report(rows: list[dict[str, Any]], new_vecs: dict[str, list[float]], q_old: list[float], q_new: list[float]) -> None:
    print(f"\nprobe query: {PROBE_QUERY!r}")
    print(f"{'nara_id':<46}{'baseline':>10}{'half-way':>10}{'migrated':>10}  title")
    scored = []
    for r in rows:
        new = new_vecs[r["nara_id"]]
        scored.append(
            (
                cosine(q_new, new),
                r["nara_id"],
                cosine(q_old, r["old"]),
                cosine(q_new, r["old"]),
                r["document_title"][:38],
            )
        )
    scored.sort(reverse=True)
    for migrated, nid, baseline, halfway, title in scored[:5]:
        print(f"{nid[:44]:<46}{baseline:>10.4f}{halfway:>10.4f}{migrated:>10.4f}  {title}")

    migrated_scores = sorted((s[0] for s in scored), reverse=True)
    baseline_scores = sorted((s[2] for s in scored), reverse=True)
    halfway_scores = sorted((s[3] for s in scored), reverse=True)
    if len(migrated_scores) > 1:
        def sep(v: list[float]) -> float:
            return v[0] - sum(v[1:]) / len(v[1:])

        print(
            f"\ntop1 - mean(rest): baseline {sep(baseline_scores):+.4f}  "
            f"half-way {sep(halfway_scores):+.4f}  migrated {sep(migrated_scores):+.4f}"
        )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write the new embeddings")
    mode.add_argument("--dry-run", action="store_true", help="compute and compare only (the default)")
    ap.add_argument("--batch", type=int, default=BATCH)
    args = ap.parse_args()

    load_dotenv(".env")
    conn = connect()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    rows = load_rows(cur)
    print(f"rows: {len(rows)}  model: {EMBED_MODEL}  prefix: {NOMIC_DOC_PREFIX!r}")

    new_vecs: dict[str, list[float]] = {}
    for i in range(0, len(rows), args.batch):
        chunk = rows[i : i + args.batch]
        payload = [NOMIC_DOC_PREFIX + (r["pristine_transcript"] or "") for r in chunk]
        for r, vec in zip(chunk, embed(payload)):
            new_vecs[r["nara_id"]] = vec
        print(f"  embedded {min(i + args.batch, len(rows))}/{len(rows)}", end="\r")
    print()

    q_old = embed([PROBE_QUERY])[0]
    q_new = embed([NOMIC_QUERY_PREFIX + PROBE_QUERY])[0]
    report(rows, new_vecs, q_old, q_new)

    if not args.apply:
        print("\ndry run: nothing written. re-run with --apply to migrate.")
        cur.close()
        conn.close()
        return

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS raw.forensic_intelligence_emb_backup (
            nara_id      text PRIMARY KEY,
            embedding    vector(768) NOT NULL,
            backed_up_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    cur.execute(
        """
        INSERT INTO raw.forensic_intelligence_emb_backup (nara_id, embedding)
        SELECT nara_id, embedding FROM raw.forensic_intelligence
        ON CONFLICT (nara_id) DO NOTHING
        """
    )
    print(f"backup rows: {cur.rowcount} (existing backups are never overwritten)")

    updated = 0
    for nid, vec in new_vecs.items():
        cur.execute(
            "UPDATE raw.forensic_intelligence SET embedding = %s::vector WHERE nara_id = %s",
            ("[" + ",".join(f"{x:.8f}" for x in vec) + "]", nid),
        )
        updated += cur.rowcount
    conn.commit()
    print(f"updated rows: {updated}")

    cur.execute("SELECT count(*) AS n FROM raw.forensic_intelligence WHERE embedding IS NULL")
    print(f"null embeddings after update: {cur.fetchone()['n']}")
    cur.close()
    conn.close()
    print("\nnext: `dbt run` in cold_war_dbt, then deploy the code that prefixes queries.")


if __name__ == "__main__":
    main()
