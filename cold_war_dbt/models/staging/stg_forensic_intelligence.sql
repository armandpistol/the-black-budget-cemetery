-- noinspection SqlNoDataSourceInspectionForFile,SqlResolveForFile
-- stg_forensic_intelligence.sql
-- Unpacks Sector Alpha/Beta/Gamma JSONB structures, stitches multi-page microfilm transcripts,
-- forward-fills missing coordinates, and enforces a Western-Hemisphere sign guardrail.

with source as (
    select * from {{ source('raw', 'forensic_intelligence') }}
    where nara_id != 'NARA-595466-09204-001'
),

grouped as (
    select
        nara_id,
        -- Group multi-page scans (e.g. NARA-595466-09257-2005-001-A..004-A -> NARA-595466-09257-2005)
        -- so continuation pages inherit header metadata and stitch their transcripts together
        regexp_replace(nara_id, '-[0-9]{3}-[A-Z]$', '') as case_group_id,
        case
            when nara_id ~ '-[0-9]{3}-[A-Z]$' then 'MICROFILM_PAGE_JPG'
            else 'COMPILED_CASE_PDF'
        end as record_granularity,
        trim(document_title) as raw_document_title,
        trim(pristine_transcript) as page_transcript,

        -- Scalar & JSONB unpacked fields (Sector Alpha)
        nullif(lower(trim(craft_type)), 'unknown') as raw_craft_type,
        -- Clean human observer titles out of craft occupant_type
        case
            when lower(sector_alpha->>'occupant_type') in ('unknown', 'pilot', 'witness role', 'none', '')
            then 'none observed'
            else sector_alpha->>'occupant_type'
        end as occupant_type,
        sector_alpha->'telemetry_matrix'->>'speed_mph' as reported_speed_mph,
        coalesce(
            sector_alpha->'telemetry_matrix'->>'total_sighting_duration',
            sector_alpha->'telemetry_matrix'->>'duration'
        ) as sighting_duration,
        latitude,
        longitude,

        -- Sector Beta JSONB unpacking
        sector_beta->>'cognitive_target_coordinates' as cognitive_target_coordinates,
        sector_beta->'psychoactive_compounds'        as psychoactive_compounds_json,
        linguistic_stress_score,

        -- Sector Gamma JSONB unpacking
        sector_gamma->'bureaucratic_routing'         as bureaucratic_routing_json,
        lower(trim(redaction_fingerprint))           as redaction_fingerprint,
        trim(historical_era)                         as historical_era,

        embedding,
        ingested_at
    from source
),

healed as (
    select
        nara_id,
        case_group_id,
        record_granularity,
        raw_document_title as document_title,

        -- Multi-Page Microfilm Stitcher: Combines Page 1 (001-A cover) + Page 2 (002-A) + Page 3 (003-A) + Page 4 (004-A)
        -- into one unified archival transcript so 001-A never shows a bare 10-word cover sheet!
        string_agg(page_transcript, E'\n\n--- [ARCHIVAL MICROFILM CONTINUATION PAGE] ---\n\n')
            over (
                partition by case_group_id
                order by nara_id
                rows between unbounded preceding and unbounded following
            ) as pristine_transcript,

        length(
            string_agg(page_transcript, E'\n\n')
            over (
                partition by case_group_id
                order by nara_id
                rows between unbounded preceding and unbounded following
            )
        ) as transcript_char_length,

        -- Heal 'unknown' craft_type on administrative continuation pages using the case group or fallback
        coalesce(
            raw_craft_type,
            max(raw_craft_type) over (partition by case_group_id),
            'radar / administrative memo'
        ) as craft_type,

        occupant_type,
        coalesce(
            reported_speed_mph,
            max(reported_speed_mph) over (partition by case_group_id)
        ) as reported_speed_mph,
        coalesce(
            sighting_duration,
            max(sighting_duration) over (partition by case_group_id)
        ) as sighting_duration,

        -- Window Forward-Fill: Continuation pages inherit Page 1 coordinates;
        -- National HQ assessments without a field city default to Pentagon/ODNI HQ (38.8719, -77.0563)
        coalesce(
            latitude,
            max(latitude) over (partition by case_group_id),
            38.8719
        ) as healed_latitude,

        -- Western-Hemisphere Longitude Guardrail:
        -- If a North American record accidentally drops its '-' sign (landing between +66° and +125° East in China)
        -- and is NOT an explicit Soviet/Asian target (e.g. Semipalatinsk), automatically flip it to West (-).
        case
            when coalesce(longitude, max(longitude) over (partition by case_group_id), -77.0563) between 66.0 and 125.0
                 and not (upper(nara_id || ' ' || coalesce(raw_document_title, '')) ~ '(SEMIPALATINSK|SOVIET|USSR|KAZAKH|RUSSIA|CHINA|TEHRAN|IRAN)')
            then -1.0 * coalesce(longitude, max(longitude) over (partition by case_group_id), -77.0563)
            else coalesce(longitude, max(longitude) over (partition by case_group_id), -77.0563)
        end as healed_longitude,

        cognitive_target_coordinates,
        psychoactive_compounds_json,
        linguistic_stress_score,
        bureaucratic_routing_json,
        redaction_fingerprint,
        historical_era,
        embedding,
        ingested_at
    from grouped
)

select * from healed