"""Match current anime releases independently corroborated by a provider link."""

SOURCES = """
WITH names AS MATERIALIZED (
    SELECT source.provider,source.entity_id,source.root,a.premiered_on,
           lower(normalize(btrim(n.text),NFKC)) AS title,
           (n.is_original OR n.kind='original') AS original
    FROM catalogue_current_sources source JOIN anime_profile a ON a.work_id=source.entity_id
    JOIN entity_name n ON n.entity_id=source.entity_id
      AND n.provider_record_id=source.provider_record_id AND n.observation_id=source.observation_id
    WHERE source.work_type='anime' AND a.premiered_on IS NOT NULL AND NOT n.is_machine_generated
      AND (n.is_original OR n.is_official OR n.kind IN ('original','official'))
), title_variants AS (
    SELECT n.*,n.title AS variant,false AS movie_label FROM names n
    UNION ALL
    SELECT n.*,regexp_replace(regexp_replace(n.title,
        '^(劇場版|剧场版|映画)[[:space:]・:.-]*',''),
        '[[:space:]・:.-]+(劇場版|剧场版|映画|movie)$',''),true
    FROM names n WHERE n.original
), titles AS MATERIALIZED (
    SELECT v.provider,v.entity_id,v.root,v.premiered_on,v.movie_label,key.title_key,
           bool_or(v.original) AS original,bool_or(v.title<>v.variant) AS label_removed
    FROM title_variants v
    CROSS JOIN LATERAL (
        SELECT regexp_replace(v.variant,'[[:space:]・、,.。:「」『』?!''\u2019]','','g')
               AS title_key
    ) key
    WHERE char_length(regexp_replace(key.title_key,'[^[:alnum:]]','','g')) >=
        CASE WHEN v.movie_label THEN 6 ELSE 5 END
    GROUP BY 1,2,3,4,5,6
), unique_titles AS MATERIALIZED (
    SELECT premiered_on,title_key,movie_label,bool_and(original) AS original
    FROM titles GROUP BY premiered_on,title_key,movie_label
    HAVING count(*)=count(DISTINCT provider) AND count(DISTINCT root)=2
       AND bool_or(provider='bangumi')
       AND (bool_and(original) OR (count(*)=3 AND bool_or(original)))
       AND (NOT movie_label OR bool_or(label_removed))
), title_pairs AS MATERIALIZED (
    SELECT b.entity_id AS bangumi_id,other.root AS linked_root,b.premiered_on,b.title_key,
           b.movie_label,shared.original,
           array_agg(other.provider ORDER BY other.provider) AS title_providers
    FROM unique_titles shared JOIN titles b USING(premiered_on,title_key,movie_label)
    JOIN titles other USING(premiered_on,title_key,movie_label)
    WHERE b.provider='bangumi' AND other.provider<>'bangumi' AND b.root<>other.root
    GROUP BY 1,2,3,4,5,6
), attestations AS MATERIALIZED (
    SELECT source.provider,source.entity_id,source.root,source.observation_id,record.external_id,
           anime.premiered_on,anime.episode_count,revision.payload,
           CASE WHEN source.provider='bangumi' THEN CASE upper(revision.payload->>'platform')
               WHEN 'WEB' THEN 'ONA' WHEN 'ONA' THEN 'ONA' WHEN 'OVA' THEN 'OVA'
               WHEN 'TV' THEN 'TV' WHEN 'SPECIAL' THEN 'SPECIAL' WHEN 'MOVIE' THEN 'MOVIE'
               WHEN '劇場版' THEN 'MOVIE' WHEN '剧场版' THEN 'MOVIE' END
             ELSE CASE anime.format WHEN 'TV_SHORT' THEN 'TV' WHEN 'TV_SPECIAL' THEN 'SPECIAL'
               ELSE anime.format END END AS format
    FROM catalogue_current_sources source
    JOIN provider_record record ON record.id=source.provider_record_id
    JOIN anime_profile anime ON anime.work_id=source.entity_id
    JOIN provider_observation observation ON observation.id=source.observation_id
    JOIN mapping_run mapping ON mapping.id=observation.mapping_run_id
    JOIN provider_revision revision ON revision.id=mapping.revision_id
    WHERE source.work_type='anime' AND anime.episode_count>0
      AND (source.entity_id IN (SELECT bangumi_id FROM title_pairs)
           OR source.root IN (SELECT linked_root FROM title_pairs))
)
SELECT b.entity_id AS bangumi_id,b.root AS bangumi_root,b.observation_id AS bangumi_observation,
       a.entity_id AS anilist_id,a.root AS anilist_root,a.observation_id AS anilist_observation,
       m.entity_id AS mal_id,m.observation_id AS mal_observation,
       jsonb_build_object('title_key',t.title_key,
                          'title_providers',array_prepend('bangumi',t.title_providers),
                          'premiere',t.premiered_on,'episode_count',b.episode_count,
                          'format',b.format,'mal_id',m.external_id)
         || CASE WHEN t.movie_label THEN jsonb_build_object('title_form','movie_label')
                 WHEN NOT t.original THEN jsonb_build_object('title_form','official_variant')
                 ELSE '{}'::jsonb END AS linked_release
FROM title_pairs t JOIN attestations b ON b.entity_id=t.bangumi_id AND b.provider='bangumi'
JOIN attestations a ON a.root=t.linked_root AND a.provider='anilist'
  AND a.premiered_on=t.premiered_on AND a.episode_count=b.episode_count AND a.format=b.format
JOIN attestations m ON m.root=t.linked_root AND m.provider='mal'
  AND m.premiered_on=t.premiered_on AND m.episode_count=b.episode_count AND m.format=b.format
WHERE b.root<>a.root AND b.premiered_on=t.premiered_on
  AND b.format IN ('TV','ONA','OVA','MOVIE','SPECIAL')
  AND (NOT t.movie_label OR b.format='MOVIE')
  AND a.payload->>'idMal'=m.external_id
  AND a.payload->>'episodes'=b.episode_count::text
  AND a.payload->'startDate' @> jsonb_build_object(
    'year',extract(year FROM t.premiered_on),'month',extract(month FROM t.premiered_on),
    'day',extract(day FROM t.premiered_on))
  AND m.payload->>'start_date'=t.premiered_on::text
  AND m.payload->>'num_episodes'=b.episode_count::text
  AND b.payload->>'date'=t.premiered_on::text
  AND (CASE WHEN b.payload->>'eps' ~ '^[1-9][0-9]*$' THEN b.payload->>'eps'
       ELSE b.payload->>'total_episodes' END)=b.episode_count::text
"""
