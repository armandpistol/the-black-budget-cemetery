# noinspection SqlNoDataSourceInspection,SqlResolve,HttpUrlsUsage,PyUnresolvedReferences
"""
sector_graph.py
R.E.A.P.E.R. [MOD-0] (Retrieval Engine for Autonomous Processing & Entity Resolution)
LangGraph Cyclic Multi-Sector Intelligence Workflow (ReAct-style tool pass + Reflexion-style grounding audit)
& Hybrid Dual-Vault RAG:
- Node 1: retrieve_dual_vault (3-Tier pgvector/SQL Cascade + LlamaIndex Hybrid Reranker & SentenceWindow)
- Node 2: react_forensic_tool_loop (policy-dispatched PostGIS + JSONB tools -> Observations / Failures)
- Node 3: execute_sector_specialists (DRACO [α], DR. SAPELLI [β], CALLISTA [γ] synthesis)
- Node 4: reflexion_grounding_verifier (citation grounding audit + one self-correction pass)

Terminology note: the tools in Node 2 are selected by policy, not chosen live by the model, and
Node 4 keeps a per-run critique trace with a single rewrite budget. This is ReAct-style and
Reflexion-style, not a full episodic-memory Reflexion loop. Do not overclaim either in docs.
"""

import html
import os
import pathlib
import re
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple, TypedDict

from dotenv import load_dotenv
from langgraph.graph import END, StateGraph
import litellm
from litellm import completion, embedding
import psycopg2
from psycopg2.extras import RealDictCursor
import requests as req

litellm.suppress_debug_info = True

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

load_dotenv(PROJECT_ROOT / ".env")

# Distinct Cold War Agent Personas + Institutional Color Classifications
SECTOR_PERSONAS: Dict[str, Dict[str, str]] = {
    "ALPHA": {
        "codename": "AGENT ALPHA // DRACO [USAF FTD AEROSPACE & RADAR TELEMETRY]",
        "theme_class": "tone-alpha",
        "clearance": "CLEARANCE: TOP SECRET // SAR-ALPHA // RADAR-KINEMATICS",
        "persona_brief": (
            "DRACO (Male, former USAF Foreign Technology Division aerospace & radar forensics engineer at "
            "Wright-Patterson AFB). Speaks in clipped, mathematical military precision. Analyzes craft geometry, "
            "flight kinematics, Mach/mph speeds, radar-visual corroboration, electromagnetic avionics jamming, "
            "physical landing traces, occupant observations, and PostGIS coordinates."
        ),
    },
    "BETA": {
        "codename": "AGENT BETA // DR. SAPELLI [SRI COGNITIVE & PSYCHOMETRIC OPS]",
        "theme_class": "tone-beta",
        "clearance": "CLEARANCE: TOP SECRET // SAP-BETA // NEURO-PSYCHOMETRICS",
        "persona_brief": (
            "DR. SAPELLI (Female, clinical Cold War neuropsychiatrist & parapsychology researcher formerly attached "
            "to Project MKULTRA, ARTICHOKE, and DIA Project STARGATE at SRI International). Speaks with cool, eerie "
            "clinical detachment. Analyzes psychoactive compounds (LSD-25, Mescaline, Pentothal, BZ), coordinate "
            "remote viewing (CRV) target coordinates, hypnotic regression / missing-time amnesia, and witness "
            "linguistic stress scores (1-10)."
        ),
    },
    "GAMMA": {
        "codename": "AGENT GAMMA // CALLISTA [COUNTERINTELLIGENCE & REDACTION FORENSICS]",
        "theme_class": "tone-gamma",
        "clearance": "CLEARANCE: TOP SECRET // UMBRA-GAMMA // COUNTERINTEL-FOIA",
        "persona_brief": (
            "CALLISTA (Female, cynical counterintelligence archivist and FOIA investigator). Distrusts official "
            "government cover stories ('swamp gas', 'weather balloons', 'Venus'). Analyzes bureaucratic routing "
            "chains (CIA OSI, NSC, DIA, ATIC, FBI), institutional debunking directives (1953 Robertson Panel), "
            "chain-of-custody anomalies, and censorship redaction fingerprints (black marker, white-out, page scrubs)."
        ),
    },
}


class InterrogationState(TypedDict):
    """Shared state dictionary passed across nodes in the R.E.A.P.E.R. [MOD-0] cyclic LangGraph workflow."""
    query: str
    sector_mode: str
    active_sectors: List[str]
    vault_cases: List[Dict[str, Any]]
    rag_lore: List[Dict[str, Any]]
    react_observations: List[str]
    react_tool_failures: List[str]
    reflexion_critique: str
    reflexion_iteration: int
    reflexion_history: List[str]
    reflexion_unresolved: bool
    reaper_header: str
    agent_outputs: List[Dict[str, str]]
    final_response: str


# nomic-embed-text is asymmetric: documents are stored as "search_document: …"
# (see src/ingestion/reference_rag_loader.py) and queries must carry the matching
# "search_query: " prefix, or the two are compared across different subspaces.
# Duplicated rather than imported so the agent process does not pull the PDF stack.
NOMIC_QUERY_PREFIX = "search_query: "


def get_db_connection():
    """Opens a connection to Supabase via Transaction Pooler (Port 6543)."""
    pooler_url = os.getenv("SUPABASE_POOLER_URL")
    if not pooler_url:
        raise ValueError("Missing SUPABASE_POOLER_URL in .env file.")
    return psycopg2.connect(pooler_url)


def embed_query_text(query: str) -> List[float]:
    """3-Tier embedding cascade (274 MB nomic-embed-text -> native SQL fallback).

    The query is prefixed with "search_query: " to match the "search_document: "
    convention every stored vector uses. Without it, similarity is computed across
    two different embedding subspaces: no error, just quietly worse ranking.
    """
    # OLLAMA_BASE_URL is the docker service name in the pipeline ("http://ollama:11434"),
    # which does not resolve on the host. The old guard appended localhost only when
    # "11434" was absent from the URL, so the docker name suppressed the only working
    # fallback and this returned [] with no error. Always keep localhost on the list.
    primary_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    candidate_urls = [primary_url]
    for extra in ("http://localhost:11434", "http://localhost:11435"):
        if extra not in candidate_urls:
            candidate_urls.append(extra)

    for url in candidate_urls:
        try:
            resp = embedding(
                model="ollama/nomic-embed-text",
                input=[NOMIC_QUERY_PREFIX + query],
                api_base=url,
                timeout=3,
            )
            return resp.data[0]["embedding"]
        except Exception:
            continue
    return []


# Reasoning models wrap their scratchpad in tags that must not reach the
# caller. Delimiters are assembled from fragments on purpose.
REASONING_TAG_RE = "<" + "think" + ">.*?<" + "/think" + ">"

PREFERRED_GROQ_MODELS = [
    # Non-reasoning first: it answers in ~20 tokens instead of spending 600+
    # on hidden reasoning, and it is a model this account actually still has.
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "allam-2-7b",
    # Kept for accounts that still expose them; skipped automatically when not.
    "llama-3.3-70b-versatile",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "qwen/qwen3-32b",
]


def get_groq_candidates(groq_key: str) -> List[str]:
    """Every usable model on the account, best first."""
    try:
        resp = req.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {groq_key}"},
            timeout=10,
        )
        if resp.status_code == 200:
            available_ids = {m["id"] for m in resp.json().get("data", [])}
            ordered = [c for c in PREFERRED_GROQ_MODELS if c in available_ids]
            if ordered:
                return ordered
    except Exception:
        pass
    return ["openai/gpt-oss-120b"]


def get_active_groq_model(groq_key: str) -> str:
    """Selects the best English instruction/reasoning model enabled on the Groq account."""
    return f"groq/{get_groq_candidates(groq_key)[0]}"


def call_interrogation_llm(system_prompt: str, user_prompt: str) -> str:
    """Multi-agent inference on Groq LPU, walking down the model chain."""
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if not groq_key or groq_key == "gsk_your_groq_api_key_here":
        raise ValueError("Missing valid GROQ_API_KEY in .env file.")

    candidates = get_groq_candidates(groq_key)
    last_error: object = None

    for name in candidates:
        target_model = f"groq/{name}"
        for attempt in range(1, 4):
            try:
                resp = completion(
                    model=target_model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.2,
                    max_tokens=4096,
                )
                content = resp.choices[0].message.content or ""
                content = re.sub(REASONING_TAG_RE, "", content, flags=re.DOTALL).strip()
                if content:
                    return content
                # Empty content means this model spent the budget on hidden
                # reasoning: move to the next candidate, do not ask it again.
                break
            except Exception as exc:
                err_str = str(exc)
                if "rate_limit" in err_str.lower() or "429" in err_str:
                    last_error = exc
                    time.sleep(12 * attempt)
                    continue
                raise

    raise RuntimeError(
        "Groq API returned no content from any candidate model "
        f"({', '.join(candidates)}). Last error: {last_error}"
    )


def build_reaper_tactical_hud(
    active_sectors: List[str],
    vault_cases: List[Dict[str, Any]],
    rag_lore: List[Dict[str, Any]],
    reflexion_status: str = "REACT+REFLEXION LOCKED",
) -> str:
    """
    Renders the R.E.A.P.E.R. [MOD-0] Mechanical Tactical Grid HUD with stamped industrial cells,
    crosshair corner anchors, and glowing phosphor-green entity lock indicators.
    """
    top_case = vault_cases[0] if vault_cases else {}
    top_id = str(top_case.get("nara_id", "NONE"))
    top_sim = top_case.get("similarity", 0.0)
    top_lat = top_case.get("latitude", 0.0)
    top_lon = top_case.get("longitude", 0.0)
    agent_names = {"ALPHA": "DRACO [α]", "BETA": "SAPELLI [β]", "GAMMA": "CALLISTA [γ]"}
    routed_str = " // ".join(agent_names[s] for s in active_sectors)

    return f"""
    <div class="tactical-hud-chassis">
        <div class="tactical-hud-topbar">
            <span class="hud-corner">[+]</span>
            <span class="hud-sys-title">R.E.A.P.E.R. [MOD-0] // ENTITY RESOLUTION ARRAY</span>
            <span class="hud-lock-lamp"><span class="led-green"></span> {reflexion_status}</span>
            <span class="hud-corner">[+]</span>
        </div>
        <div class="tactical-grid-matrix">
            <div class="tactical-cell">
                <div class="cell-index">01 // PRIMARY DOSSIER LOCK</div>
                <div class="cell-value cell-crimson">{top_id}</div>
            </div>
            <div class="tactical-cell">
                <div class="cell-index">02 // ENTITY CORRELATION</div>
                <div class="cell-value">{top_sim} ({len(vault_cases)} REELS + {len(rag_lore)} MONOGRAPHS)</div>
            </div>
            <div class="tactical-cell">
                <div class="cell-index">03 // GEODETIC SRID-4326</div>
                <div class="cell-value">LAT {top_lat} // LON {top_lon}</div>
            </div>
            <div class="tactical-cell">
                <div class="cell-index">04 // DISPATCHED AGENT BUS</div>
                <div class="cell-value cell-phosphor">{routed_str}</div>
            </div>
        </div>
    </div>
    """


def build_or_tsquery_string(query: str) -> str:
    """Converts a natural-language question into an OR-joined websearch_to_tsquery string."""
    stop_words = {"the", "and", "in", "of", "to", "how", "what", "compare", "cases", "case", "with", "for", "on"}
    words = [w for w in re.findall(r"[a-zA-Z0-9]{3,}", query.lower()) if w not in stop_words]
    return " OR ".join(words[:12]) if words else query


def fetch_lore_text_mode(cursor, or_query: str, limit: int = 6) -> List[Dict[str, Any]]:
    """
    Lexical fallback for the private vault when Ollama is unreachable.

    The previous version returned the first `limit` chunks ordered by chunk_id with a
    hardcoded 0.850 similarity — text unrelated to the question, which the reranker
    then ranked above genuine matches. This returns lexical overlap or nothing:
    invented relevance is worse than an empty lore list.
    """
    cursor.execute(
        """
        SELECT
            source_title, author, publication_year, sector_domain,
            chunk_text, metadata,
            ROUND(
                ts_rank_cd(
                    to_tsvector('english', coalesce(chunk_text, '')),
                    websearch_to_tsquery('english', %s)
                )::numeric, 3
            ) AS similarity
        FROM raw.reference_knowledge_chunks
        WHERE to_tsvector('english', coalesce(chunk_text, ''))
              @@ websearch_to_tsquery('english', %s)
        ORDER BY similarity DESC, chunk_id ASC
        LIMIT %s;
        """,
        (or_query, or_query, limit),
    )
    return [dict(r) for r in cursor.fetchall()]


def hybrid_rerank_and_expand(
    query: str,
    candidate_cases: List[Dict[str, Any]],
    candidate_lore: List[Dict[str, Any]],
    top_k_cases: int = 6,
    top_k_lore: int = 3,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Hybrid rerank + window expansion, deliberately dependency-free.

    1. Cases: fuse vector similarity with query-keyword density and telemetry richness.
    2. Lore: expand each chunk from its focal passage to the stored context window
       (metadata.window, written by reference_rag_loader) and rerank by keyword hits.
    """
    q_terms = [w for w in re.findall(r"[a-zA-Z0-9]{3,}", query.lower()) if w not in {"the", "and", "compare", "with"}]

    # Stage 1: rerank primary forensic vault candidates (wide pool -> top_k_cases)
    scored_cases: List[tuple[float, Dict[str, Any]]] = []
    for row in candidate_cases:
        base_sim = float(row.get("similarity") or 0.0)
        haystack = f"{row.get('nara_id', '')} {row.get('document_title', '')} {row.get('transcript_excerpt', '')}".lower()
        keyword_hits = sum(1 for term in q_terms if term in haystack)
        lexical_boost = min(0.25, keyword_hits * 0.05)
        telemetry_boost = 0.08 if str(row.get("occupant_type", "none observed")) != "none observed" else 0.0

        hybrid_score = round(min(0.999, base_sim + lexical_boost + telemetry_boost), 3)
        row_copy = dict(row)
        row_copy["similarity"] = hybrid_score
        scored_cases.append((hybrid_score, row_copy))

    scored_cases.sort(key=lambda x: x[0], reverse=True)
    reranked_cases = [item for _, item in scored_cases[:top_k_cases]]

    # Stage 2: expand private RAG chunks to their stored window, then rerank.
    # A missing window key means "focal passage is all there is".
    scored_lore: List[tuple[float, Dict[str, Any]]] = []
    for lore in candidate_lore:
        meta = lore.get("metadata") if isinstance(lore.get("metadata"), dict) else {}
        focal = str(lore.get("chunk_text", ""))
        expanded = str(meta["window"]) if "window" in meta else focal

        base_score = float(lore.get("similarity") or 0.5)
        lore_hits = sum(1 for term in q_terms if term in focal.lower())
        final_lore_score = round(min(0.999, base_score + (lore_hits * 0.04)), 3)

        lore_copy = dict(lore)
        lore_copy["chunk_text"] = expanded
        lore_copy["similarity"] = final_lore_score
        scored_lore.append((final_lore_score, lore_copy))

    scored_lore.sort(key=lambda x: x[0], reverse=True)
    reranked_lore = [item for _, item in scored_lore[:top_k_lore]]

    return reranked_cases, reranked_lore


def retrieve_dual_vault_node(state: InterrogationState) -> InterrogationState:
    """
    Node 1 (R.E.A.P.E.R. [MOD-0] Retrieval, window expansion + hybrid reranker):
    Fetches a wide candidate pool (LIMIT 12) from Supabase and reranks to the Top 6.
    """
    query = state["query"]
    mode = state.get("sector_mode", "AUTO").upper()

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        query_vec = embed_query_text(query)

        if query_vec:
            cursor.execute(
                """
                SELECT
                    nara_id, source_archive, document_title, historical_era,
                    craft_type, occupant_type, reported_speed_mph, sighting_duration,
                    linguistic_stress_score, redaction_fingerprint,
                    bureaucratic_routing_json, psychoactive_compounds_json,
                    cognitive_target_coordinates, latitude, longitude,
                    left(pristine_transcript, 1450) AS transcript_excerpt,
                    ROUND((1 - (embedding <=> %s::vector))::numeric, 3) AS similarity
                FROM marts.mart_forensic_matrix
                ORDER BY embedding <=> %s::vector
                LIMIT 12;
                """,
                (query_vec, query_vec),
            )
            raw_cases = [dict(r) for r in cursor.fetchall()]

            cursor.execute(
                """
                SELECT
                    source_title, author, publication_year, sector_domain,
                    chunk_text, metadata,
                    ROUND((1 - (embedding <=> %s::vector))::numeric, 3) AS similarity
                FROM raw.reference_knowledge_chunks
                ORDER BY embedding <=> %s::vector
                LIMIT 6;
                """,
                (query_vec, query_vec),
            )
            raw_lore = [dict(r) for r in cursor.fetchall()]
        else:
            or_query = build_or_tsquery_string(query)
            cursor.execute(
                """
                SELECT
                    nara_id, source_archive, document_title, historical_era,
                    craft_type, occupant_type, reported_speed_mph, sighting_duration,
                    linguistic_stress_score, redaction_fingerprint,
                    bureaucratic_routing_json, psychoactive_compounds_json,
                    cognitive_target_coordinates, latitude, longitude,
                    left(pristine_transcript, 1450) AS transcript_excerpt,
                    ROUND(
                        ts_rank_cd(
                            to_tsvector('english', coalesce(document_title, '') || ' ' || coalesce(pristine_transcript, '')),
                            websearch_to_tsquery('english', %s)
                        )::numeric, 3
                    ) AS similarity
                FROM marts.mart_forensic_matrix
                ORDER BY similarity DESC, ingested_at DESC
                LIMIT 12;
                """,
                (or_query,),
            )
            raw_cases = [dict(r) for r in cursor.fetchall()]
            raw_lore = fetch_lore_text_mode(cursor, or_query)
    finally:
        cursor.close()
        conn.close()

    vault_cases, rag_lore = hybrid_rerank_and_expand(
        query=query,
        candidate_cases=raw_cases,
        candidate_lore=raw_lore,
        top_k_cases=6,
        top_k_lore=3,
    )

    q_lower = query.lower()
    if mode in ("WAR_ROOM", "ALL") or "war room" in q_lower:
        active = ["ALPHA", "BETA", "GAMMA"]
    elif mode in ("ALPHA", "BETA", "GAMMA"):
        active = [mode]
    else:
        active = []
        if any(w in q_lower for w in ("radar", "speed", "craft", "disc", "sphere", "flight", "crash", "roswell", "socorro", "mantell", "lubbock", "tehran", "rendlesham", "occupant", "map", "where", "draco")):
            active.append("ALPHA")
        if any(w in q_lower for w in ("mkultra", "lsd", "drug", "chemical", "stargate", "remote viewing", "grill flame", "sun streak", "artichoke", "bluebird", "hypnosis", "stress", "hill", "mind", "psych", "sapelli")):
            active.append("BETA")
        if any(w in q_lower for w in ("redact", "cover", "censor", "robertson", "routing", "cia", "fbi", "agency", "deception", "majestic", "classify", "stamp", "callista")):
            active.append("GAMMA")
        if not active:
            active = ["ALPHA", "BETA", "GAMMA"]

    reaper_banner = build_reaper_tactical_hud(active, vault_cases, rag_lore)

    return {
        **state,
        "vault_cases": vault_cases,
        "rag_lore": rag_lore,
        "active_sectors": active,
        "react_observations": [],
        "react_tool_failures": [],
        "reflexion_critique": "",
        "reflexion_iteration": 0,
        "reflexion_history": [],
        "reflexion_unresolved": False,
        "reaper_header": reaper_banner,
        "agent_outputs": [],
    }


def _tool_postgis_spatial_proximity(
    anchor_id: str, lat: float, lon: float, radius_km: float = 650.0
) -> Tuple[bool, str]:
    """
    ReAct Tool 1 (PostGIS SRID-4326 Spatial Radar Sweep):
    Calculates exact geodesic distances (ST_Distance / ST_DWithin) from the primary locked
    dossier to uncover geographically correlated anomalies in Supabase.

    Returns (ok, message). A failed tool returns ok=False so the caller can record it as a
    failure instead of letting the model read an exception string as evidence.
    """
    conn = None
    cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            """
            SELECT
                nara_id,
                document_title,
                craft_type,
                ROUND(
                    (ST_Distance(
                        geom,
                        ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography
                    ) / 1000.0)::numeric, 1
                ) AS distance_km
            FROM marts.mart_forensic_matrix
            WHERE nara_id != %s
              AND ST_DWithin(
                  geom,
                  ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography,
                  %s
              )
            ORDER BY distance_km ASC
            LIMIT 4;
            """,
            (lon, lat, anchor_id, lon, lat, radius_km * 1000.0),
        )
        neighbors = cursor.fetchall()
        if not neighbors:
            return True, f"PostGIS Radar Sweep ({lat:.3f}, {lon:.3f} @ {radius_km:.0f}km): Isolated geodetic sector; zero adjacent sites within radius."
        formatted = ", ".join(
            f"[{r['nara_id']}] ({r['distance_km']} km away, craft={r['craft_type']})"
            for r in neighbors
        )
        return True, f"PostGIS Radar Sweep from [{anchor_id}] ({lat:.3f}, {lon:.3f}): Correlated sites within {radius_km:.0f}km -> {formatted}."
    except Exception as exc:
        return False, f"PostGIS spatial proximity tool failed for [{anchor_id}]: {exc}"
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None:
            conn.close()


def _tool_jsonb_forensic_cross_audit(vault_cases: List[Dict[str, Any]]) -> Tuple[bool, str]:
    """
    ReAct Tool 2 (Cross-Case JSONB Psychotronic & Bureaucratic Lineage Auditor):
    Extracts shared biochemical compounds, CRV target locks, and overlapping routing agencies.
    Pure in-memory audit over already-retrieved rows; returns (ok, observation).
    """
    compounds_found: List[str] = []
    crv_locks: List[str] = []
    redaction_tallies: Dict[str, int] = {}

    for c in vault_cases:
        cid = str(c.get("nara_id", ""))
        comp = str(c.get("psychoactive_compounds_json", "[]"))
        if comp not in ("[]", "None", "N/A", ""):
            compounds_found.append(f"[{cid}]: {comp}")
        crv = str(c.get("cognitive_target_coordinates", "None"))
        if crv not in ("None", "N/A", "null", ""):
            crv_locks.append(f"[{cid}] -> CRV {crv}")
        red = str(c.get("redaction_fingerprint", "none"))
        redaction_tallies[red] = redaction_tallies.get(red, 0) + 1

    obs_parts = []
    if compounds_found:
        obs_parts.append("Bio-Compounds Logged: " + "; ".join(compounds_found))
    if crv_locks:
        obs_parts.append("Active CRV Coordinates: " + "; ".join(crv_locks))
    obs_parts.append("Censorship Distribution: " + ", ".join(f"{k}={v}" for k, v in redaction_tallies.items()))
    return True, "JSONB Forensic Cross-Audit Observation -> " + " | ".join(obs_parts)


def _coerce_coord(value: Any, limit: float) -> Optional[float]:
    """
    Returns a validated coordinate, or None when the record has no usable geodetic anchor.

    Deliberately does NOT substitute a default location: a dossier with no coordinates must
    read as unanchored, never as "somewhere near the Pentagon". 0.0 is a legal latitude
    (equator) and survives; only the (0, 0) null island pair is treated as unanchored by
    the caller.
    """
    if value is None or value == "":
        return None
    try:
        coord = float(value)
    except (TypeError, ValueError):
        return None
    if coord != coord or not -limit <= coord <= limit:  # NaN guard + range check
        return None
    return coord


def react_forensic_tool_loop_node(state: InterrogationState) -> InterrogationState:
    """
    Node 2 (IBM Module 2 ReAct-style tool pass: Think -> Act -> Observe):
    Dispatches the PostGIS spatial sweep and the JSONB cross-dossier audit against already
    retrieved rows. Tool selection is policy-driven here, not model-driven: the observations
    still steer the specialists, but no live tool-choice loop exists.
    Failures are recorded separately and are never presented as evidence.
    """
    cases = state.get("vault_cases", [])
    observations: List[str] = []
    failures: List[str] = []

    if cases:
        anchor = cases[0]
        anchor_id = str(anchor.get("nara_id", "UNKNOWN"))
        lat = _coerce_coord(anchor.get("latitude"), 90.0)
        lon = _coerce_coord(anchor.get("longitude"), 180.0)

        if lat is None or lon is None or (lat == 0.0 and lon == 0.0):
            failures.append(
                f"PostGIS spatial sweep skipped for [{anchor_id}]: no valid geodetic anchor "
                f"(lat={anchor.get('latitude')!r}, lon={anchor.get('longitude')!r}). "
                f"Location is UNKNOWN — do not infer one."
            )
        else:
            ok, message = _tool_postgis_spatial_proximity(
                anchor_id=anchor_id, lat=lat, lon=lon, radius_km=750.0
            )
            (observations if ok else failures).append(message)

        ok, message = _tool_jsonb_forensic_cross_audit(vault_cases=cases)
        (observations if ok else failures).append(message)

    return {
        **state,
        "react_observations": observations,
        "react_tool_failures": failures,
    }


def format_evidence_context(state: InterrogationState) -> str:
    """Formats retrieved Supabase cases, ReAct tool observations, and Private RAG chunks into a dossier prompt."""
    lines = ["=== PRIMARY DECLASSIFIED VAULT RECORDS (SUPABASE pgvector + PostGIS) ==="]
    for c in state["vault_cases"]:
        lines.append(
            f"- ID: [{c['nara_id']}] | Title: {c['document_title']} | Era: {c['historical_era']} | "
            f"Lock: {c['similarity']}\n"
            f"  Alpha Telemetry: Craft={c['craft_type']}, Occupants={c['occupant_type']}, "
            f"Speed={c['reported_speed_mph']} mph, Duration={c['sighting_duration']}, "
            f"Coords=({c['latitude']}, {c['longitude']})\n"
            f"  Beta Psychometrics: Stress={c['linguistic_stress_score']}/10, "
            f"Compounds={c['psychoactive_compounds_json']}, CRV_Target={c['cognitive_target_coordinates']}\n"
            f"  Gamma Lineage: Routing={c['bureaucratic_routing_json']}, Redaction={c['redaction_fingerprint']}\n"
            f"  Transcript Excerpt: {c['transcript_excerpt']}"
        )

    if state.get("react_tool_failures"):
        lines.append("\n=== TOOL FAILURES (DO NOT INFER RESULTS FROM THESE ENTRIES) ===")
        for failure in state["react_tool_failures"]:
            lines.append(f"- TOOL FAILURE: {failure}")

    if state.get("react_observations"):
        lines.append("\n=== LIVE ReAct TOOL OBSERVATIONS (POSTGIS RADAR & JSONB CROSS-AUDIT) ===")
        for obs in state["react_observations"]:
            lines.append(f"- {obs}")

    lines.append("\n=== PRIVATE DEEP-REFERENCE RAG LIBRARY (BOOKS & PEER-REVIEWED PAPERS) ===")
    for r in state["rag_lore"]:
        lines.append(
            f"- [{r['sector_domain']}] '{r['source_title']}' by {r['author']} ({r['publication_year']}): "
            f"{r['chunk_text']}"
        )
    return "\n".join(lines)


def highlight_case_citations(raw_text: str) -> str:
    """
    Regex Pass:
    Wraps bracketed archival case IDs (e.g. [USAF-BLUEBOOK-...], [NARA-...], [CIA-...])
    in a unique <span class="case-ref-tag"> tracking badge so citations stand out visually.
    """
    safe_text = html.escape(raw_text.strip())
    pattern = r"\[([A-Z0-9_\-\u2010\u2011\u2012\u2013\u2014]{8,})\]"
    return re.sub(
        pattern,
        r'<span class="case-ref-tag">[\1]</span>',
        safe_text,
    )


def execute_sector_specialists_node(state: InterrogationState) -> InterrogationState:
    """
    Node 3 (R.E.A.P.E.R. [MOD-0] Multi-Agent Execution + Reflexion Self-Correction Receiver):
    Generates specialist reports, incorporates any episodic Reflexion critique on retry loops,
    and packages each agent with their unique institutional tone and regex-tagged [CASE-ID] citations.
    """
    evidence_block = format_evidence_context(state)
    active = state["active_sectors"]
    critique = state.get("reflexion_critique", "").strip()

    # Critique lines are tagged -SECTOR_<KEY>; route each one only to the sector it names so a
    # clean sector is never regenerated against another sector's defects.
    critique_by_sector: Dict[str, List[str]] = {}
    for line in critique.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"-SECTOR_([A-Z]+)", line)
        critique_by_sector.setdefault(match.group(1) if match else "*", []).append(line)

    persona_instructions = []
    for s_key in active:
        p = SECTOR_PERSONAS[s_key]
        sector_critique = critique_by_sector.get(s_key, []) + critique_by_sector.get("*", [])
        critique_block = ""
        if sector_critique:
            critique_block = (
                f"\nREFLEXION CRITIQUE FOR [[SECTOR_{s_key}]] (fix exactly these defects):\n"
                + "\n".join(sector_critique)
                + "\n"
            )
        persona_instructions.append(
            f"[[SECTOR_{s_key}]]\n"
            f"Agent Identity: {p['codename']}\n"
            f"Persona & Scope: {p['persona_brief']}\n"
            f"Write a complete, hard-hitting 130-170 word forensic briefing in this exact voice. "
            f"CRITICAL RULE: NEVER introduce yourself or state your name/role (NEVER start with 'I am Agent...', "
            f"'I am Draco...', or 'As a clinical neuropsychiatrist...'). Open immediately on Word 1 with hard forensic findings. "
            f"Cite exact bracketed [nara_id] keys from the evidence list (e.g., [USAF-BLUEBOOK-HILL-1961-CASE-7570-BETTY-BARNEY-HILL-PEASE-AFB]). "
            f"Do NOT include markdown ### headers inside your paragraph."
            f"{critique_block}"
        )

    system_prompt = (
        "You are R.E.A.P.E.R. [MOD-0] (Retrieval Engine for Autonomous Processing & Entity Resolution), "
        "the clandestine multi-agent synthesis core of THE BLACK-BUDGET CEMETERY. "
        "Output the requested agent reports in exact order. "
        "Begin each agent's section with its exact tag [[SECTOR_ALPHA]], [[SECTOR_BETA]], or [[SECTOR_GAMMA]]. "
        "Never write self-introductions ('I am Agent Alpha...'). Dive straight into the evidence and finish every sentence completely."
    )

    user_prompt = (
        f"R.E.A.P.E.R. [MOD-0] DIRECTIVE: {state['query']}\n\n"
        f"RETRIEVED DUAL-VAULT EVIDENCE & ReAct OBSERVATIONS:\n{evidence_block}\n\n"
        f"REQUIRED AGENT TRANSMISSIONS:\n\n" + "\n\n".join(persona_instructions)
    )

    raw_reply = call_interrogation_llm(system_prompt, user_prompt)

    structured_outputs: List[Dict[str, str]] = []
    for s_key in active:
        p = SECTOR_PERSONAS[s_key]
        pattern = rf"\[\[SECTOR_{s_key}\]\]\s*(.*?)(?=\[\[SECTOR_|\Z)"
        match = re.search(pattern, raw_reply, flags=re.DOTALL)
        body_text = match.group(1).strip() if match else raw_reply.strip()
        body_text = re.sub(r"^#+.*?\n", "", body_text).strip()
        body_text = re.sub(
            r"^(?:I am|This is|As)\s+(?:Agent\s+(?:Alpha|Beta|Gamma)|Draco|Dr\.?\s*Sapelli|Callista)[^.?!]*[.?!]\s*",
            "",
            body_text,
            flags=re.IGNORECASE,
        ).strip()

        structured_outputs.append(
            {
                "sector": s_key,
                "codename": p["codename"],
                "clearance": p["clearance"],
                "theme_class": p["theme_class"],
                "raw_body": body_text,
                "html_body": highlight_case_citations(body_text),
            }
        )

    return {
        **state,
        "agent_outputs": structured_outputs,
        "final_response": raw_reply,
    }


_MAX_REFLEXION_ITERATIONS = 1
_CITATION_MIN_CHARS = 16  # below this a truncated id cannot disambiguate "USAF-BLUEBOOK-*"
_CITATION_RE = re.compile(r"\[([A-Z0-9_\-\u2010\u2011\u2012\u2013\u2014]{8,})\]")


def _citation_grounds(cited_token: str, valid_ids: Set[str]) -> bool:
    """
    True only when a cited token resolves to exactly one retrieved key.

    Exact membership wins. A truncated citation is accepted only when it is long enough
    (>= 16 chars) AND prefixes exactly one retrieved id. The previous 12-char prefix test
    accepted any token starting "USAF-BLUEBOOK-", i.e. every hallucinated Blue Book citation.
    """
    token = cited_token.upper()
    if token in valid_ids:
        return True
    if len(token) < _CITATION_MIN_CHARS:
        return False
    return sum(1 for vid in valid_ids if vid.startswith(token)) == 1


def reflexion_grounding_verifier_node(state: InterrogationState) -> InterrogationState:
    """
    Node 4 (IBM Module 2 Reflection + Reflexion-style external grounding critic):
    Audits each sector's draft against the retrieved Supabase primary keys:
    1. Every active sector must cite at least one bracketed [nara_id].
    2. At least half of a sector's citations must resolve to retrieved keys (exact, or a
       truncated token that uniquely prefixes one key).
    3. Defects raise a per-sector 'reflexion_critique' that loops back once. If a rewrite is
       still defective, the output is marked REFLEXION UNRESOLVED — never "verified".
    """
    valid_ids = {str(c.get("nara_id", "")).upper() for c in state.get("vault_cases", [])}
    anchor_id = str(state["vault_cases"][0]["nara_id"]) if state.get("vault_cases") else "UNKNOWN"
    iteration = int(state.get("reflexion_iteration", 0))
    history = list(state.get("reflexion_history", []))
    critiques: List[str] = []

    for out in state.get("agent_outputs", []):
        sector = out.get("sector", "ALPHA")
        raw_body = out.get("raw_body", "")
        cited_ids = _CITATION_RE.findall(raw_body)

        if not cited_ids:
            critiques.append(
                f"-SECTOR_{sector} failed to cite any bracketed [nara_id] key. Must explicitly cite [{anchor_id}] or another locked vault ID."
            )
            continue

        if len(raw_body.split()) < 45:
            critiques.append(
                f"-SECTOR_{sector} transmission was too brief ({len(raw_body.split())} words). Expand forensic analysis to 130-170 words."
            )
            continue

        if not valid_ids:
            continue  # nothing retrieved: grounding cannot be assessed, do not invent a verdict

        grounded = [cid for cid in cited_ids if _citation_grounds(cid, valid_ids)]
        ungrounded = [cid for cid in cited_ids if not _citation_grounds(cid, valid_ids)]

        if not grounded:
            critiques.append(
                f"-SECTOR_{sector} cited no verifiable key; citations {cited_ids[:4]} do not resolve. "
                f"Use exact retrieved keys, e.g. {sorted(valid_ids)[:4]}."
            )
        elif len(grounded) * 2 < len(cited_ids):
            critiques.append(
                f"-SECTOR_{sector} majority of citations ungrounded ({len(grounded)}/{len(cited_ids)} resolved). "
                f"Remove or replace {ungrounded[:4]} with exact retrieved keys."
            )

    if critiques:
        history.append(" | ".join(critiques))  # episodic trace survives the rewrite pass

        if iteration < _MAX_REFLEXION_ITERATIONS:
            return {
                **state,
                "reflexion_critique": "\n".join(critiques),
                "reflexion_iteration": iteration + 1,
                "reflexion_history": history,
                "reflexion_unresolved": False,
            }

        # Rewrite budget exhausted and the audit still fails: report the failure, do not badge it.
        unresolved_outputs: List[Dict[str, str]] = []
        for out in state.get("agent_outputs", []):
            out_copy = dict(out)
            if "REFLEXION" not in out_copy.get("clearance", ""):
                out_copy["clearance"] = out_copy.get("clearance", "CLASSIFIED") + " // REFLEXION UNRESOLVED"
            unresolved_outputs.append(out_copy)

        return {
            **state,
            "agent_outputs": unresolved_outputs,
            "reflexion_critique": "",
            "reflexion_history": history,
            "reflexion_unresolved": True,
            "reaper_header": build_reaper_tactical_hud(
                state["active_sectors"],
                state["vault_cases"],
                state["rag_lore"],
                reflexion_status="GROUNDING FAILED — MANUAL REVIEW",
            ),
        }

    # Clean audit. A revised pass that now passes is the only thing that earns "verified".
    verified_outputs: List[Dict[str, str]] = []
    badge_suffix = " // REFLEXION-REVISED & VERIFIED" if iteration > 0 else " // REFLEXION-VERIFIED"
    for out in state.get("agent_outputs", []):
        out_copy = dict(out)
        if "REFLEXION" not in out_copy.get("clearance", ""):
            out_copy["clearance"] = out_copy.get("clearance", "CLASSIFIED") + badge_suffix
        verified_outputs.append(out_copy)

    hud_status = "REFLEXION REWRITE VERIFIED" if iteration > 0 else "REACT+REFLEXION VERIFIED"
    updated_hud = build_reaper_tactical_hud(
        state["active_sectors"],
        state["vault_cases"],
        state["rag_lore"],
        reflexion_status=hud_status,
    )

    return {
        **state,
        "agent_outputs": verified_outputs,
        "reflexion_critique": "",
        "reflexion_history": history,
        "reflexion_unresolved": False,
        "reaper_header": updated_hud,
    }


def should_continue_reflexion(state: InterrogationState) -> str:
    """
    Cyclic Conditional Edge Router:
    Loops backward to 'execute_sector_specialists' if 'reflexion_critique' is non-empty,
    otherwise completes the graph at END.
    """
    if state.get("reflexion_critique", "").strip():
        return "rewrite"
    return "verified"


def build_black_budget_graph():
    """
    Compiles the cyclic LangGraph StateGraph:
    retrieve_dual_vault -> react_forensic_tool_loop -> execute_sector_specialists <-> reflexion_grounding_verifier -> END
    """
    workflow = StateGraph(InterrogationState)
    workflow.add_node("retrieve_dual_vault", retrieve_dual_vault_node)
    workflow.add_node("react_forensic_tool_loop", react_forensic_tool_loop_node)
    workflow.add_node("execute_sector_specialists", execute_sector_specialists_node)
    workflow.add_node("reflexion_grounding_verifier", reflexion_grounding_verifier_node)

    workflow.set_entry_point("retrieve_dual_vault")
    workflow.add_edge("retrieve_dual_vault", "react_forensic_tool_loop")
    workflow.add_edge("react_forensic_tool_loop", "execute_sector_specialists")
    workflow.add_edge("execute_sector_specialists", "reflexion_grounding_verifier")

    # Cyclic Reflexion Edge: loops back to execute_sector_specialists if grounding check flags an anomaly
    workflow.add_conditional_edges(
        "reflexion_grounding_verifier",
        should_continue_reflexion,
        {
            "rewrite": "execute_sector_specialists",
            "verified": END,
        },
    )
    return workflow.compile()


def interrogate_cemetery(query: str, sector_mode: str = "AUTO") -> Dict[str, Any]:
    """Public entrypoint called by both CLI tests and the Gradio UI."""
    app_graph = build_black_budget_graph()
    initial_state: InterrogationState = {
        "query": query,
        "sector_mode": sector_mode,
        "active_sectors": [],
        "vault_cases": [],
        "rag_lore": [],
        "react_observations": [],
        "react_tool_failures": [],
        "reflexion_critique": "",
        "reflexion_iteration": 0,
        "reflexion_history": [],
        "reflexion_unresolved": False,
        "reaper_header": "",
        "agent_outputs": [],
        "final_response": "",
    }
    return app_graph.invoke(initial_state)