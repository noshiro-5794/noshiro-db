"""Match current anime releases independently corroborated by a provider link."""

import json

from api.contexts.identity.roles import ROLE_ALIASES

STAFF_ROLES = json.dumps(
    {
        label: role
        for label, role in ROLE_ALIASES.items()
        if role
        in {
            "director",
            "series composition",
            "script",
            "character design",
            "art director",
            "music",
            "sound director",
        }
    }
)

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
    SELECT n.*,n.title AS variant,'title' AS variant_kind FROM names n
    UNION ALL
    SELECT n.*,regexp_replace(regexp_replace(n.title,
        '^(劇場版|剧场版|映画)[[:space:]・:.-]*',''),
        '[[:space:]・:.-]+(劇場版|剧场版|映画|movie)$',''),'movie_label'
    FROM names n WHERE n.original
    UNION ALL
    SELECT n.*,regexp_replace(n.title,'[~〜〈〉「」『』()\u2010\u2013\u2014-]','','g'),'staff'
    FROM names n
), titles AS MATERIALIZED (
    SELECT v.provider,v.entity_id,v.root,v.premiered_on,v.variant_kind,key.title_key,
           bool_or(v.original) AS original,bool_or(v.title<>v.variant) AS label_removed
    FROM title_variants v
    CROSS JOIN LATERAL (
        SELECT regexp_replace(v.variant,'[[:space:]・、,.。:「」『』?!''\u2019]','','g')
               AS title_key
    ) key
    WHERE char_length(regexp_replace(key.title_key,'[^[:alnum:]]','','g')) >=
        CASE WHEN v.variant_kind='title' THEN 5 ELSE 6 END
    GROUP BY 1,2,3,4,5,6
), unique_titles AS MATERIALIZED (
    SELECT premiered_on,title_key,variant_kind,bool_and(original) AS original
    FROM titles GROUP BY premiered_on,title_key,variant_kind
    HAVING count(*)=count(DISTINCT provider) AND count(DISTINCT root)=2
       AND bool_or(provider='bangumi')
       AND (bool_and(original) OR ((count(*)=3 OR variant_kind='staff') AND bool_or(original)))
       AND (variant_kind<>'movie_label' OR bool_or(label_removed))
), title_pairs AS MATERIALIZED (
    SELECT b.entity_id AS bangumi_id,other.root AS linked_root,b.premiered_on,b.title_key,
           b.variant_kind,shared.original,
           array_agg(other.provider ORDER BY other.provider) AS title_providers
    FROM unique_titles shared JOIN titles b USING(premiered_on,title_key,variant_kind)
    JOIN titles other USING(premiered_on,title_key,variant_kind)
    WHERE b.provider='bangumi' AND other.provider<>'bangumi' AND b.root<>other.root
      AND (b.variant_kind<>'staff' OR b.original)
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
SELECT DISTINCT ON (b.entity_id,a.entity_id,m.entity_id)
       b.entity_id AS bangumi_id,b.root AS bangumi_root,b.observation_id AS bangumi_observation,
       a.entity_id AS anilist_id,a.root AS anilist_root,a.observation_id AS anilist_observation,
       m.entity_id AS mal_id,m.observation_id AS mal_observation,
       jsonb_build_object('title_key',t.title_key,
                          'title_providers',array_prepend('bangumi',t.title_providers),
                          'premiere',t.premiered_on,'episode_count',b.episode_count,
                          'format',b.format,'mal_id',m.external_id)
         || CASE WHEN t.variant_kind='staff' THEN
                     jsonb_build_object('title_form','staff','staff',staff.matches)
                 WHEN t.variant_kind='movie_label' THEN
                     jsonb_build_object('title_form','movie_label')
                 WHEN NOT t.original THEN jsonb_build_object('title_form','official_variant')
                 ELSE '{}'::jsonb END AS linked_release
FROM title_pairs t JOIN attestations b ON b.entity_id=t.bangumi_id AND b.provider='bangumi'
JOIN attestations a ON a.root=t.linked_root AND a.provider='anilist'
  AND a.premiered_on=t.premiered_on AND a.episode_count=b.episode_count AND a.format=b.format
JOIN attestations m ON m.root=t.linked_root AND m.provider='mal'
  AND m.premiered_on=t.premiered_on AND m.episode_count=b.episode_count AND m.format=b.format
LEFT JOIN LATERAL (
    WITH roles AS (SELECT CAST(:linked_staff_roles AS jsonb) AS names),
    bangumi_staff AS (
        SELECT roles.names->>lower(normalize(btrim(field->>'key'),NFKC)) AS role,
               regexp_replace(lower(normalize(person,NFKC)),'[[:space:]]','','g') AS name
        FROM roles CROSS JOIN jsonb_path_query(b.payload,'$.infobox[*]') AS x(field)
        CROSS JOIN LATERAL jsonb_path_query(x.field,'$.value[*]') AS staff_value(item)
        CROSS JOIN LATERAL regexp_split_to_table(
            CASE jsonb_typeof(staff_value.item) WHEN 'object' THEN staff_value.item->>'v'
                 WHEN 'string' THEN staff_value.item #>> '{}' END,
            '[、\uff0c,\uff1b;]') AS names(person)
        WHERE t.variant_kind='staff'
    ), anilist_staff AS (
        SELECT roles.names->>lower(normalize(btrim(edge->>'role'),NFKC)) AS role,
               regexp_replace(lower(normalize(edge#>>'{node,name,native}',NFKC)),
                              '[[:space:]]','','g') AS name
        FROM roles CROSS JOIN jsonb_path_query(a.payload,'$.staff.edges[*]') AS entries(edge)
        WHERE t.variant_kind='staff'
    ), agreed AS (
        SELECT DISTINCT role,name FROM bangumi_staff JOIN anilist_staff USING(role,name)
        WHERE char_length(name)>=3
    )
    SELECT jsonb_agg(jsonb_build_object('role',role,'name',name) ORDER BY role,name) AS matches
    FROM agreed
    HAVING count(DISTINCT role)>=2 AND count(DISTINCT name)>=2 AND bool_or(role='director')
) staff ON t.variant_kind='staff'
WHERE b.root<>a.root AND b.premiered_on=t.premiered_on
  AND b.format IN ('TV','ONA','OVA','MOVIE','SPECIAL')
  AND (t.variant_kind<>'movie_label' OR b.format='MOVIE')
  AND (t.variant_kind<>'staff' OR staff.matches IS NOT NULL)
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
ORDER BY b.entity_id,a.entity_id,m.entity_id,(t.variant_kind='staff'),
         (t.variant_kind='movie_label'),t.original DESC,t.title_key
"""
