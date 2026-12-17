-- Singular test: no chunk may carry an unresolved rights label.
--
-- 'unknown' is the column default, so a row can only reach it one of two ways: a row
-- inserted by hand-written SQL, or a manifest entry that was scaffolded and never
-- filled in. Either way the provenance chain has a hole, and the whole point of the
-- vault is that every passage can answer "may this be quoted publicly?" from data.
--
-- Returns one row per offending source; dbt fails when count > 0.

select
    source_title,
    rights_status,
    count(*) as chunks
from raw.reference_knowledge_chunks
where rights_status = 'unknown'
group by 1, 2
order by 1
