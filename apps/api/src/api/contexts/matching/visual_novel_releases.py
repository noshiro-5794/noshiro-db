"""Corroborate visual novels using complete current release facts."""

SOURCES = """
WITH titles AS MATERIALIZED (
    SELECT DISTINCT entity_id,root,provider,observation_id,
           regexp_replace(normalize(title,NFKC),
                          '[[:space:]・、,。.:「」『』]','','g') AS title_key
    FROM catalogue_original_names
    WHERE work_type='galgame' AND char_length(folded_title)>=4
), shared_titles AS MATERIALIZED (
    SELECT title_key FROM titles GROUP BY title_key
    HAVING count(DISTINCT provider)=2 AND count(DISTINCT root)>1
), evidence AS MATERIALIZED (
    SELECT t.*,revision.payload,
           CASE t.provider WHEN 'bangumi' THEN revision.payload->>'date'
                           ELSE revision.payload->>'released' END AS release_date
    FROM titles t JOIN shared_titles USING(title_key)
    JOIN provider_observation observation ON observation.id=t.observation_id
    JOIN mapping_run mapping ON mapping.id=observation.mapping_run_id
    JOIN provider_revision revision ON revision.id=mapping.revision_id
), complete_dates AS MATERIALIZED (
    SELECT * FROM evidence
    WHERE release_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
      AND pg_input_is_valid(release_date,'date')
), unique_releases AS MATERIALIZED (
    SELECT title_key,release_date FROM complete_dates
    GROUP BY title_key,release_date
    HAVING count(DISTINCT provider)=2 AND count(DISTINCT entity_id)=2
       AND count(DISTINCT observation_id)=2 AND count(DISTINCT root)=2
), developers AS MATERIALIZED (
    SELECT DISTINCT record.entity_id,record.root,record.provider,record.observation_id,
           record.title_key,record.release_date,
           lower(regexp_replace(btrim(normalize(developer.name,NFKC)),
                               '[[:space:]]+',' ','g')) AS name
    FROM complete_dates record JOIN unique_releases USING(title_key,release_date)
    CROSS JOIN LATERAL (
        SELECT coalesce(nullif(item->>'original',''),item->>'name') AS name
        FROM jsonb_path_query(record.payload,'$.developers[*]') AS source(item)
        WHERE record.provider='vndb'
        UNION ALL
        SELECT CASE jsonb_typeof(item) WHEN 'object' THEN item->>'v' ELSE item #>> '{}' END
        FROM jsonb_path_query(record.payload,
            '$.infobox[*] ? (@.key == "开发" || @.key == "開発").value[*]') AS source(item)
        WHERE record.provider='bangumi'
    ) developer
    WHERE char_length(btrim(developer.name))>=3
)
SELECT b.entity_id AS bangumi_id,b.root AS bangumi_root,b.observation_id AS bangumi_observation,
       v.entity_id AS vndb_id,v.root AS vndb_root,v.observation_id AS vndb_observation,
       jsonb_build_object('title',b.title_key,'release_date',b.release_date,
                          'developer',b.name) AS visual_novel_release
FROM developers b JOIN developers v USING(title_key,release_date,name)
WHERE b.provider='bangumi' AND v.provider='vndb'
"""
