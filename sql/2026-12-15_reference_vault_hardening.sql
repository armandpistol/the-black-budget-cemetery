-- Reference vault hardening — run in the Supabase SQL editor.
-- Order matters: indexes last, because the unique index needs existing rows to be coherent.
-- Every statement is idempotent; safe to re-run.

begin;

-- 1. Provenance columns. Without these, a public-domain FOIA release and a copyrighted
--    monograph are indistinguishable rows, and a retrieval hit cannot be defended.
alter table raw.reference_knowledge_chunks
    add column if not exists rights_status   text not null default 'unknown',
    add column if not exists source_sha256   text not null default '',
    add column if not exists page_start      int,
    add column if not exists page_end        int,
    add column if not exists library_path    text;

-- 2. Constrain rights_status so an unlisted value cannot slip in through ad-hoc SQL.
--    'own_summary' exists because the three seeded rows are hand-written abstracts,
--    not the source documents themselves.
alter table raw.reference_knowledge_chunks
    drop constraint if exists ref_chunks_rights_status_chk;
alter table raw.reference_knowledge_chunks
    add constraint ref_chunks_rights_status_chk check (
        rights_status in ('public_domain', 'gov_foia', 'copyrighted_personal_use', 'own_summary', 'unknown')
    );

-- 3. Backfill the three seeded monographs: the `text` fields are your own abstracts of
--    Ruppelt (1956), Targ/Puthoff (1976) and the Church Committee report (1977).
--    The underlying documents are public domain; the summaries are yours.
update raw.reference_knowledge_chunks
   set rights_status = 'own_summary'
 where rights_status = 'unknown'
   and publication_year in (1956, 1976, 1977);

-- 4. The loader's ON CONFLICT (source_title, chunk_index) requires a unique index.
--    Without it every insert dies with 42P10 and nothing is indexed.
create unique index if not exists ref_chunks_title_chunk_uniq
    on raw.reference_knowledge_chunks (source_title, chunk_index);

-- 5. HNSW for cosine similarity. Sequential scan is invisible at 3 rows and fatal at 50k.
create index if not exists ref_chunks_embedding_hnsw
    on raw.reference_knowledge_chunks using hnsw (embedding vector_cosine_ops)
    with (m = 16, ef_construction = 64);

-- 6. Hash lookups (drift detection: same file, changed contents).
create index if not exists ref_chunks_sha_idx
    on raw.reference_knowledge_chunks (source_sha256);

commit;

-- Verify after commit:
--   select rights_status, count(*) from raw.reference_knowledge_chunks group by 1;
--   select indexname, indexdef from pg_indexes
--    where schemaname = 'raw' and tablename = 'reference_knowledge_chunks';
