"""
reference_rag_loader.py — ingest for the private deep-reference vault.

Parses PDFs and seed passages, chunks them with page anchors, embeds with Nomic
v1.5 and upserts into raw.reference_knowledge_chunks.

Contract:
  * Documents embed as "search_document: …". Retrieval MUST prepend
    NOMIC_QUERY_PREFIX ("search_query: ") — unprefixed Nomic queries still return
    results, so this failure is silent, not loud.
  * Every file needs a manifest.json entry (author, year, rights_status). Files
    without one are skipped and reported, never stamped with a year of 0.
  * Rows carry source_sha256 and page_start/page_end, so a hit is citable as
    "p. 143" and a changed file is detectable.
  * Upserts use ON CONFLICT (source_title, chunk_index); that unique index is
    created by sql/2026-12-15_reference_vault_hardening.sql.

Rights values: public_domain | gov_foia | copyrighted_personal_use | own_summary

Usage:
    python -m src.ingestion.reference_rag_loader --dry-run         # parse only, no DB
    python -m src.ingestion.reference_rag_loader --build-manifest  # scaffold manifest.json
    python -m src.ingestion.reference_rag_loader                   # index into Supabase
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

import litellm
import pdfplumber
import psycopg2
from psycopg2.extras import Json

litellm.suppress_debug_info = True

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(PROJECT_ROOT / ".env")

# --- sentence splitting -------------------------------------------------------
# LlamaIndex's SentenceSplitter reaches for NLTK's punkt/stopwords corpora, which are
# absent in the Airflow image and refused under a hardened NLTK when the bundled cache
# dir is group-writable. A regex splitter keeps chunking dependency-free and
# deterministic; chunk boundaries are okay to be slightly coarser than punkt's.
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[\"'(\[]?[A-Z0-9])")


def split_sentences(text: str) -> List[str]:
    parts = [p.strip() for p in _SENTENCE_RE.split(text)]
    parts = [p for p in parts if p]
    return parts or [text]


# --- Nomic embedding contract -------------------------------------------------
# Nomic v1.5 is asymmetric: documents and queries need different prefixes, or recall
# degrades with no error raised anywhere.
NOMIC_DOC_PREFIX = "search_document: "
NOMIC_QUERY_PREFIX = "search_query: "
EMBED_MODEL = "ollama/nomic-embed-text"
EMBED_DIM = 768

VAULT_ROOT = PROJECT_ROOT / "data" / "raw" / "private_library"
MANIFEST_PATH = VAULT_ROOT / "manifest.json"

ALLOWED_RIGHTS = {"public_domain", "gov_foia", "copyrighted_personal_use", "own_summary"}

# The seeded passages are the user's own abstracts of public-domain documents, so they
# are marked own_summary rather than pretending to be source text.
FOUNDATIONAL_MONOGRAPHS: List[Dict[str, Any]] = [
    {
        "source_title": "The Report on Unidentified Flying Objects (USAF Project Blue Book Monograph)",
        "author": "Capt. Edward J. Ruppelt (Former Head of Project Blue Book)",
        "publication_year": 1956,
        "document_category": "TECHNICAL_MONOGRAPH",
        "sector_domain": "ALPHA",
        "rights_status": "own_summary",
        "text": (
            "During the July 1952 Washington D.C. National Airport and Andrews Air Force Base radar-visual "
            "sightings, CAA Senior Controller Harry G. Barnes and his radar crew tracked seven unidentified "
            "targets moving at speeds between 100 and 130 mph before accelerating beyond 500 mph across restricted "
            "White House and Capitol airspace. Simultaneous visual confirmations by commercial airline pilots "
            "including Capt. C.S. Pierman (Capitol Airlines Flight 807) and USAF F-94 interceptor pilots Lt. William "
            "Patterson and Lt. John McHugo demonstrated correlated radar-visual returns that could not be fully "
            "explained by standard temperature inversions alone, despite official USAF press conference attributions."
        ),
    },
    {
        "source_title": "A Perceptual Channel for Information Transfer Over Kilometer Distances (IEEE Proceedings)",
        "author": "Harold E. Puthoff & Russell Targ (Stanford Research Institute - Project Stargate)",
        "publication_year": 1976,
        "document_category": "PEER_REVIEWED_PAPER",
        "sector_domain": "BETA",
        "rights_status": "own_summary",
        "text": (
            "Peer-reviewed laboratory investigations conducted at Stanford Research Institute (SRI) under DIA/CIA "
            "sponsorship (Projects Scanate, Grill Flame, and Stargate) evaluated coordinate remote viewing (CRV) "
            "protocols. Subjects were provided geographic target coordinates or encrypted target references under "
            "double-blind electromagnetic shielding conditions. Statistical evaluation of descriptor matrices and "
            "blind-judging ranks indicated information transfer above chance expectation, leading to operational "
            "deployments by Defense Intelligence Agency (DIA) and U.S. Army INSCOM units at Fort Meade."
        ),
    },
    {
        "source_title": "Project MKULTRA, The CIA's Program of Research in Behavioral Modification (Senate Hearing)",
        "author": "U.S. Senate Select Committee on Intelligence (Church Committee)",
        "publication_year": 1977,
        "document_category": "TECHNICAL_MONOGRAPH",
        "sector_domain": "GAMMA",
        "rights_status": "own_summary",
        "text": (
            "In January 1973, CIA Director Richard Helms and Technical Services Division (TSD) chief Sidney Gottlieb "
            "ordered the systematic destruction of primary Project MKULTRA, Artichoke, and Bluebird operational files. "
            "In 1977, FOIA requests uncovered approximately 8,000 pages of surviving financial and administrative "
            "routing records that had been misfiled in a budget archive, exposing 149 subprojects across universities, "
            "hospitals, and safe houses involving LSD-25, mescaline, scopolamine, and electro-cognitive conditioning. "
            "Forensic analysis of surviving MKULTRA documents relies on cross-referencing unredacted financial subproject "
            "ledgers against heavily redacted operational memoranda."
        ),
    },
]


# --- hashing / manifest -------------------------------------------------------

def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def load_manifest() -> Dict[str, Dict[str, Any]]:
    if not MANIFEST_PATH.exists():
        raise FileNotFoundError(
            f"No manifest at {MANIFEST_PATH}. Run with --build-manifest, fill in author/year/"
            "rights_status, then re-run."
        )
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if not k.startswith("_")}


def build_manifest() -> int:
    """Scaffold manifest.json from disk. Never overwrites an existing manifest."""
    if MANIFEST_PATH.exists():
        print(f"[=] Manifest already exists: {MANIFEST_PATH} — not overwriting.")
        return 0
    entries: Dict[str, Any] = {
        "_comment": "Fill author, year, rights_status. See manifest.example.json."
    }
    count = 0
    for path in sorted(VAULT_ROOT.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".pdf", ".txt", ".md"):
            continue
        rel = path.relative_to(VAULT_ROOT).as_posix()
        entries[rel] = {
            "title": path.stem.replace("_", " ").replace("-", " ").title(),
            "author": "",
            "year": 0,
            "rights_status": "unknown",
            "document_category": "EBOOK_OR_PAPER",
            "sector_domain": path.parent.name.upper()
            if path.parent.name.upper() in ("ALPHA", "BETA", "GAMMA")
            else "ALL",
            "source_sha256": sha256_file(path),
        }
        count += 1
    MANIFEST_PATH.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    print(f"[+] Scaffolded {MANIFEST_PATH} with {count} entries (rights_status=unknown — fill it in).")
    return count


# --- extraction with page anchors --------------------------------------------

def extract_pages(path: pathlib.Path) -> List[Tuple[int, str]]:
    """Returns [(page_number, text)], 1-based physical page numbers."""
    if path.suffix.lower() == ".pdf":
        pages: List[Tuple[int, str]] = []
        with pdfplumber.open(path) as pdf:
            for i, page in enumerate(pdf.pages, start=1):
                text = (page.extract_text() or "").strip()
                if text:
                    pages.append((i, text))
        return pages
    body = path.read_text(encoding="utf-8", errors="ignore").strip()
    return [(1, body)] if body else []


def flatten_with_bounds(pages: List[Tuple[int, str]]) -> Tuple[str, List[Tuple[int, int, int]]]:
    """Joins pages with a blank line and records (start_offset, end_offset, page_no)."""
    parts: List[str] = []
    bounds: List[Tuple[int, int, int]] = []
    cursor = 0
    for page_no, text in pages:
        if parts:
            cursor += 2  # the "\n\n" separator
        start = cursor
        parts.append(text)
        cursor += len(text)
        bounds.append((start, cursor, page_no))
    return "\n\n".join(parts), bounds


def pages_for_span(
    start: int, end: int, bounds: List[Tuple[int, int, int]]
) -> Tuple[Optional[int], Optional[int]]:
    touched = [page for (b_start, b_end, page) in bounds if b_start < end and b_end > start]
    if not touched:
        return None, None
    return touched[0], touched[-1]


# --- chunking ----------------------------------------------------------------
# Chunking is done here rather than through LlamaIndex's SentenceSplitter, because that
# path needs NLTK's punkt/stopwords corpora (missing in the Airflow image, and refused
# by a hardened NLTK when the bundled cache is group-writable) and because it rebuilds
# node text in a normalised form that cannot be mapped back to page offsets.

def _sentence_spans(full_text: str) -> List[Tuple[int, int, str]]:
    """[(start_offset, end_offset, sentence)] with monotonically increasing offsets."""
    spans: List[Tuple[int, int, str]] = []
    cursor = 0
    for sentence in split_sentences(full_text):
        pos = full_text.find(sentence, cursor)
        if pos < 0:
            pos = full_text.find(sentence)
        if pos < 0:
            continue
        spans.append((pos, pos + len(sentence), sentence))
        cursor = pos + len(sentence)
    return spans


def _group_sentences(
    spans: List[Tuple[int, int, str]], target_words: int = 300, overlap_words: int = 50
) -> List[Tuple[int, int]]:
    """Greedy sentence grouping to ~target_words with ~overlap_words of carry-over."""
    words = [len(s[2].split()) for s in spans]
    groups: List[Tuple[int, int]] = []
    n = len(spans)
    i = 0
    while i < n:
        j, count = i, 0
        while j < n and count < target_words:
            count += words[j]
            j += 1
        groups.append((i, j))
        if j >= n:
            break
        k, back = j, 0
        while k - 1 > i and back < overlap_words:
            back += words[k - 1]
            k -= 1
        i = max(k, i + 1)
    return groups


def chunk_document(pages: List[Tuple[int, str]], doc_meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Sentence-window chunks with page anchors: focal text, expanded window, page span."""
    if not pages:
        return []
    full_text, bounds = flatten_with_bounds(pages)

    if len(full_text.split()) <= 450:
        first, last = pages[0][0], pages[-1][0]
        return [
            {
                "focal_text": full_text.strip(),
                "window": full_text.strip()[:1800],
                "page_start": first,
                "page_end": last,
                "metadata": {
                    **doc_meta,
                    "rag_engine": "sentence_window_v2",
                    "page_start": first,
                    "page_end": last,
                },
            }
        ]

    spans = _sentence_spans(full_text)
    groups = _group_sentences(spans)
    texts = [" ".join(s[2] for s in spans[a:b]).strip() for a, b in groups]
    out: List[Dict[str, Any]] = []

    for idx, ((a, b), focal) in enumerate(zip(groups, texts)):
        if len(focal) < 40:
            continue
        start = spans[a][0]
        end = spans[b - 1][1]
        page_start, page_end = pages_for_span(start, end, bounds)
        window = " ".join(
            t for t in (texts[idx - 1] if idx > 0 else "", focal, texts[idx + 1] if idx < len(texts) - 1 else "") if t
        )
        out.append(
            {
                "focal_text": focal,
                "window": window[:1800],
                "page_start": page_start,
                "page_end": page_end,
                "metadata": {
                    **doc_meta,
                    "rag_engine": "sentence_window_v2",
                    "chunk_idx": idx,
                    "total_nodes": len(groups),
                    "page_start": page_start,
                    "page_end": page_end,
                },
            }
        )
    return out


# --- embeddings --------------------------------------------------------------

def embed(text: str, *, is_query: bool = False) -> List[float]:
    """Nomic requires asymmetric prefixes; retrieval must call with is_query=True."""
    payload = (NOMIC_QUERY_PREFIX if is_query else NOMIC_DOC_PREFIX) + text
    primary = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    # Try the configured URL, then the local default once. Deduped so the default
    # is not retried when OLLAMA_BASE_URL already points at it.
    candidates = list(dict.fromkeys((primary, "http://localhost:11434")))
    for url in candidates:
        try:
            resp = litellm.embedding(model=EMBED_MODEL, input=[payload], api_base=url, timeout=30)
            vec = resp.data[0]["embedding"]
        except Exception:
            continue
        if len(vec) != EMBED_DIM:
            # Outside the try on purpose: a wrong-dimension vector is not an
            # unreachable server, and must not be masked as one.
            raise ValueError(f"expected {EMBED_DIM} dims, got {len(vec)}")
        return vec
    raise RuntimeError(f"Ollama nomic-embed-text unreachable on {', '.join(candidates)}.")


# --- database ----------------------------------------------------------------

def get_supabase_connection():
    """PostgreSQL connection to Supabase via the transaction pooler (port 6543)."""
    url = os.getenv("SUPABASE_POOLER_URL")
    if not url:
        raise ValueError("Missing SUPABASE_POOLER_URL in .env file.")
    return psycopg2.connect(url)


UPSERT_SQL = """
INSERT INTO raw.reference_knowledge_chunks (
    source_title, author, publication_year, document_category, sector_domain,
    chunk_index, chunk_text, metadata, embedding,
    rights_status, source_sha256, page_start, page_end, library_path
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s, %s, %s, %s)
ON CONFLICT (source_title, chunk_index) DO UPDATE SET
    chunk_text    = EXCLUDED.chunk_text,
    metadata      = EXCLUDED.metadata,
    embedding     = EXCLUDED.embedding,
    rights_status = EXCLUDED.rights_status,
    source_sha256 = EXCLUDED.source_sha256,
    page_start    = EXCLUDED.page_start,
    page_end      = EXCLUDED.page_end,
    library_path  = EXCLUDED.library_path,
    ingested_at   = NOW();
"""


def upsert_chunks(cursor, doc: Dict[str, Any], chunks: List[Dict[str, Any]], dry_run: bool) -> int:
    written = 0
    for idx, chunk in enumerate(chunks):
        if not dry_run:
            vec = embed(chunk["focal_text"])
            cursor.execute(
                UPSERT_SQL,
                (
                    doc["source_title"],
                    doc["author"],
                    doc["publication_year"],
                    doc["document_category"],
                    doc["sector_domain"],
                    idx,
                    chunk["focal_text"],
                    Json({**chunk["metadata"], "window": chunk["window"]}),
                    vec,
                    doc["rights_status"],
                    doc["source_sha256"],
                    chunk["page_start"],
                    chunk["page_end"],
                    doc.get("library_path"),
                ),
            )
        written += 1
    return written


def ingest(dry_run: bool = False) -> int:
    total = 0
    cursor = None
    conn = None

    if not dry_run:
        conn = get_supabase_connection()
        cursor = conn.cursor()

    try:
        # Phase 1 — seeded own-summary abstracts.
        for seed in FOUNDATIONAL_MONOGRAPHS:
            doc = {**seed, "source_sha256": sha256_text(seed["text"]), "library_path": None}
            chunks = chunk_document(
                [(1, seed["text"])], {"seed_monograph": True, "sector": seed["sector_domain"]}
            )
            print(f"[*] {seed['sector_domain']} seed: {seed['source_title'][:58]} -> {len(chunks)} chunk(s)")
            total += upsert_chunks(cursor, doc, chunks, dry_run)
            if conn:
                conn.commit()

        # Phase 2 — files, manifest-gated.
        skipped: List[str] = []
        if not VAULT_ROOT.exists():
            print(f"[!] Vault directory missing: {VAULT_ROOT}")
            manifest: Dict[str, Dict[str, Any]] = {}
        else:
            manifest = load_manifest()

        for path in sorted(VAULT_ROOT.rglob("*")) if VAULT_ROOT.exists() else []:
            if not path.is_file() or path.suffix.lower() not in (".pdf", ".txt", ".md"):
                continue
            rel = path.relative_to(VAULT_ROOT).as_posix()
            entry = manifest.get(rel)

            if entry is None:
                skipped.append(f"{rel} (no manifest entry)")
                continue
            if entry.get("rights_status") not in ALLOWED_RIGHTS:
                skipped.append(f"{rel} (rights_status={entry.get('rights_status')!r})")
                continue
            if not entry.get("author") or not int(entry.get("year") or 0):
                skipped.append(f"{rel} (missing author/year)")
                continue

            pages = extract_pages(path)
            if not pages:
                skipped.append(f"{rel} (no extractable text)")
                continue

            doc = {
                "source_title": entry["title"],
                "author": entry["author"],
                "publication_year": int(entry["year"]),
                "document_category": entry.get("document_category", "EBOOK_OR_PAPER"),
                "sector_domain": entry.get("sector_domain", "ALL"),
                "rights_status": entry["rights_status"],
                "source_sha256": sha256_file(path),
                "library_path": rel,
            }
            chunks = chunk_document(
                pages,
                {"filename": path.name, "sector": doc["sector_domain"], "library_path": rel},
            )
            if not chunks:
                skipped.append(f"{rel} (chunked to nothing)")
                continue
            if entry.get("source_sha256") and entry["source_sha256"] != doc["source_sha256"]:
                print(f"[!] {rel}: hash differs from manifest — file changed, re-indexing.")

            print(
                f"[*] {rel}: {len(pages)}p -> {len(chunks)} chunks "
                f"[{doc['rights_status']}] {doc['author'][:32]!r}"
            )
            total += upsert_chunks(cursor, doc, chunks, dry_run)
            if conn:
                conn.commit()

        if skipped:
            print("\n[!] Skipped (not indexed):")
            for line in skipped:
                print(f"    - {line}")

        verb = "would index" if dry_run else "indexed"
        print(f"\n[+] Done. {verb} {total} chunk(s).")
        return total
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None:
            conn.close()


def ingest_reference_library() -> int:
    """Back-compat entry point — dags/cold_war_pipeline_dag.py imports this name."""
    return ingest(dry_run=False)


def main() -> None:
    ap = argparse.ArgumentParser(description="Ingest the private reference vault.")
    ap.add_argument("--dry-run", action="store_true", help="parse and chunk without the DB or Ollama")
    ap.add_argument("--build-manifest", action="store_true", help="scaffold manifest.json and exit")
    args = ap.parse_args()

    if args.build_manifest:
        build_manifest()
        return
    ingest(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
