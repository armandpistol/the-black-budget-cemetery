"""
supabase_loader.py
Streams in-memory BlackBudgetCemeterySchema objects, generates 768-dim pgvector embeddings,
constructs PostGIS geography points, and executes atomic upserts into Supabase via Port 6543.
"""

import os
import pathlib
import sys
from collections import defaultdict, deque
from typing import List, Optional

from dotenv import load_dotenv
from litellm import embedding
import psycopg2
from psycopg2.extras import Json

# Anchor project root so 'src.*' imports work in both PyCharm CLI and Airflow containers
PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.models.schemas import BlackBudgetCemeterySchema
from src.parsing.vision_extractor import extract_document_intelligence

# Load SUPABASE_POOLER_URL and OLLAMA_BASE_URL from .env
load_dotenv(PROJECT_ROOT / ".env")


def get_supabase_connection():
    """
    Opens a PostgreSQL connection to Supabase via Supavisor Transaction Pooler (Port 6543).
    Why: Port 6543 handles high-concurrency stateless ingestion and agent queries efficiently.
    """
    pooler_url = os.getenv("SUPABASE_POOLER_URL")
    if not pooler_url:
        raise ValueError("Missing SUPABASE_POOLER_URL in .env file.")
    return psycopg2.connect(pooler_url)


def generate_text_embedding(text: str, ollama_base_url: str) -> List[float]:
    """
    Generates a 768-dimension semantic vector using local 'nomic-embed-text' (274 MB).
    Why: Matches our Supabase VECTOR(768) HNSW index with zero cloud API cost.
    """
    print("[*] Generating 768-dimension pgvector embedding via nomic-embed-text...")
    resp = embedding(
        model="ollama/nomic-embed-text",
        input=[text],
        api_base=ollama_base_url,
    )
    # noinspection PyUnresolvedReferences
    return resp.data[0]["embedding"]


def register_manifest_entry(cursor, nara_id: str, source_archive: str, source_path: str) -> None:
    """
    Idempotently registers the target document in raw.ingestion_manifest before extraction.
    Why: Enables automated incremental discovery and tracks pipeline failure lineage.
    """
    cursor.execute(
        """
        INSERT INTO raw.ingestion_manifest (nara_id, source_archive, source_path_or_url, ingestion_status)
        VALUES (%s, %s, %s, 'PENDING')
        ON CONFLICT (nara_id) DO UPDATE
        SET ingestion_status = 'PENDING',
            error_log = NULL;
        """,
        (nara_id, source_archive, source_path),
    )


def upsert_forensic_record(
    cursor,
    record: BlackBudgetCemeterySchema,
    vector_768: Optional[List[float]],
) -> None:
    """
    Atomically upserts the validated Pydantic contract, JSONB sectors, pgvector embedding,
    and PostGIS GEOGRAPHY(POINT, 4326) coordinate into raw.forensic_intelligence.
    """
    lat = record.sector_alpha.latitude
    lon = record.sector_alpha.longitude

    cursor.execute(
        """
        INSERT INTO raw.forensic_intelligence (
            nara_id, document_title, pristine_transcript,
            craft_type, historical_era, redaction_fingerprint,
            linguistic_stress_score, latitude, longitude,
            sector_alpha, sector_beta, sector_gamma,
            geom, embedding, ingested_at
        )
        VALUES (
            %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s,
            CASE
                WHEN %s IS NOT NULL AND %s IS NOT NULL
                THEN ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography
            END,
            %s::vector,
            NOW()
        )
        ON CONFLICT (nara_id) DO UPDATE SET
            document_title = EXCLUDED.document_title,
            pristine_transcript = EXCLUDED.pristine_transcript,
            craft_type = EXCLUDED.craft_type,
            historical_era = EXCLUDED.historical_era,
            redaction_fingerprint = EXCLUDED.redaction_fingerprint,
            linguistic_stress_score = EXCLUDED.linguistic_stress_score,
            latitude = EXCLUDED.latitude,
            longitude = EXCLUDED.longitude,
            sector_alpha = EXCLUDED.sector_alpha,
            sector_beta = EXCLUDED.sector_beta,
            sector_gamma = EXCLUDED.sector_gamma,
            geom = EXCLUDED.geom,
            embedding = EXCLUDED.embedding,
            ingested_at = NOW();
        """,
        (
            record.nara_id,
            record.document_title,
            record.pristine_transcript,
            record.sector_alpha.craft_type,
            record.sector_gamma.historical_era,
            record.sector_gamma.redaction_fingerprint,
            record.sector_beta.linguistic_stress_score,
            lat,
            lon,
            Json(record.sector_alpha.model_dump()),
            Json(record.sector_beta.model_dump()),
            Json(record.sector_gamma.model_dump()),
            lon,
            lat,
            lon,
            lat,  # Note: PostGIS ST_MakePoint takes (longitude, latitude) in X, Y order!
            vector_768,
        ),
    )

    # Mark manifest status as COMPLETED once the forensic row is safely stored
    cursor.execute(
        """
        UPDATE raw.ingestion_manifest
        SET ingestion_status = 'COMPLETED',
            processed_at = NOW()
        WHERE nara_id = %s;
        """,
        (record.nara_id,),
    )


def ingest_single_document(source_path: str, nara_id: str, source_archive: str = "NARA-595466") -> None:
    """End-to-end in-memory pipeline: Manifest -> Vision LLM -> Embedding -> Supabase PostGIS/pgvector."""
    # 11435 has never had a listener on this host; 11434 is the real Ollama port.
    ollama_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    conn = get_supabase_connection()
    cursor = conn.cursor()

    try:
        print(f"[*] Registering {nara_id} in Supabase raw.ingestion_manifest...")
        register_manifest_entry(cursor, nara_id, source_archive, str(source_path))
        conn.commit()

        # Step 1: Extract structured Pydantic v2 intelligence in RAM
        record = extract_document_intelligence(
            source=str(source_path),
            nara_id=nara_id,
            ollama_base_url=ollama_url,
        )

        # Step 2: Generate 768-dim vector embedding from the extracted transcript
        vec = generate_text_embedding(record.pristine_transcript, ollama_base_url=ollama_url)

        # Step 3: Upsert into raw.forensic_intelligence with PostGIS point & pgvector
        print(f"[*] Upserting {nara_id} into Supabase raw.forensic_intelligence (Port 6543)...")
        upsert_forensic_record(cursor, record, vec)
        conn.commit()
        print(f"[+] SUCCESS: {nara_id} ('{record.document_title}') locked into Supabase Vault!")

    except Exception as exc:
        conn.rollback()
        cursor.execute(
            """
            UPDATE raw.ingestion_manifest
            SET ingestion_status = 'FAILED', error_log = %s
            WHERE nara_id = %s;
            """,
            (str(exc), nara_id),
        )
        conn.commit()
        print(f"[!] FAILED ingesting {nara_id}: {exc}")
        raise
    finally:
        cursor.close()
        conn.close()


def get_completed_nara_ids() -> set:
    """Fetches all nara_id keys already marked COMPLETED in Supabase raw.ingestion_manifest."""
    conn = get_supabase_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT nara_id FROM raw.ingestion_manifest WHERE ingestion_status = 'COMPLETED';"
        )
        return {row[0] for row in cursor.fetchall()}
    finally:
        cursor.close()
        conn.close()


def build_clean_record_id(archive_folder: str, clean_stem: str) -> str:
    """
    Constructs a clean, non-repeating NARA/Archive ID by stripping any leading
    stem tokens that already appear in the archive_folder prefix.
    """
    if clean_stem.startswith(archive_folder):
        return clean_stem

    folder_tokens = archive_folder.split("-")
    folder_token_set = set(folder_tokens)
    stem_tokens = clean_stem.split("-")

    # Strip leading tokens from stem_tokens if they already exist inside archive_folder
    idx = 0
    while idx < len(stem_tokens) and stem_tokens[idx] in folder_token_set:
        idx += 1

    remaining_stem = "-".join(stem_tokens[idx:])
    return f"{archive_folder}-{remaining_stem}" if remaining_stem else archive_folder


def interleave_files_by_agency(files: List[pathlib.Path]) -> List[pathlib.Path]:
    """
    Reorders candidate files in a Round-Robin cycle across archive subdirectories.
    Why: Ensures scheduled runs mix NARA, FBI Vault, CIA CREST, DIA, and USAF cases evenly
    instead of draining one agency folder alphabetically before touching the next.
    """
    buckets = defaultdict(deque)
    for f in sorted(files):
        buckets[f.parent.name].append(f)

    interleaved: List[pathlib.Path] = []
    active_queues = [buckets[k] for k in sorted(buckets.keys())]
    while any(active_queues):
        for q in active_queues:
            if q:
                interleaved.append(q.popleft())
    return interleaved


def run_incremental_batch(raw_root: Optional[pathlib.Path] = None) -> int:
    """
    Scans data/raw/ subdirectories for archival files (.jpg, .png, .pdf), interleaves them
    round-robin across agencies, skips any record already marked COMPLETED in
    raw.ingestion_manifest, and ingests only new/pending files.
    """
    target_root = raw_root or (PROJECT_ROOT / "data" / "raw")
    completed_ids = get_completed_nara_ids()
    print(f"[*] Manifest Radar: {len(completed_ids)} records already COMPLETED in Supabase Vault.")

    # Discover all supported archival files across data/raw/ subdirectories (excluding private_library)
    raw_candidates = [
        f for f in target_root.rglob("*")
        if f.is_file()
        and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".pdf", ".mp3", ".wav", ".m4a", ".mp4", ".mov")
        and "private_library" not in f.parts
    ]

    # Mix files round-robin across archive folders (CIA -> DIA -> FBI -> NARA -> USAF)
    candidate_files = interleave_files_by_agency(raw_candidates)

    newly_ingested = 0
    failed_targets: List[str] = []
    for file_path in candidate_files:
        archive_folder = file_path.parent.name.upper().replace("_", "-")
        clean_stem = file_path.stem.replace("_", "-").upper()

        legacy_id = f"{archive_folder}-{clean_stem}"
        clean_id = build_clean_record_id(archive_folder, clean_stem)

        # Skip if EITHER the legacy stuttering ID or the new clean ID is already COMPLETED
        if legacy_id in completed_ids or clean_id in completed_ids:
            print(f"  [SKIP] {clean_id} ({file_path.name}) already in Vault.")
            continue

        print(f"\n=== [NEW TARGET // {archive_folder}] Ingesting {file_path.name} -> {clean_id} ===")
        # Per-document isolation: one poisoned record must never abort the weekly batch
        # (or strand dbt downstream). Failures are already logged to raw.ingestion_manifest.
        try:
            ingest_single_document(
                source_path=str(file_path),
                nara_id=clean_id,
                source_archive=archive_folder,
            )
        except Exception as exc:
            failed_targets.append(clean_id)
            print(f"[!] SKIPPING {clean_id} after failure ({type(exc).__name__}); continuing batch: {exc}")
            continue
        newly_ingested += 1

    print(f"\n[+] Incremental batch finished. Newly ingested records: {newly_ingested}")
    if failed_targets:
        print(f"[!] {len(failed_targets)} target(s) marked FAILED in raw.ingestion_manifest: {', '.join(failed_targets)}")
    return newly_ingested


if __name__ == "__main__":
    run_incremental_batch()