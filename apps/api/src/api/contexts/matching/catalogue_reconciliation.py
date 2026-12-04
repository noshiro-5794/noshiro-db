"""Reconcile unique cross-provider entries backed by exact current source facts."""

import json
from string import ascii_letters, digits
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.index import resolution
from api.contexts.matching.distinct_works import explicitly_distinct
from api.contexts.matching.linked_releases import SOURCES as LINKED_RELEASE_SOURCES
from api.contexts.matching.linked_releases import STAFF_ROLES
from api.contexts.matching.regular_episodes import SOURCES as REGULAR_EPISODE_SOURCES
from api.contexts.matching.regular_episodes import coverage_parameters
from api.contexts.matching.release_windows import SOURCES as RELEASE_WINDOW_SOURCES
from api.contexts.matching.visual_novel_releases import SOURCES as VISUAL_NOVEL_RELEASE_SOURCES
from api.db import fetch

POLICY = "source-signature-v1"
SITE_POLICY = "official-site-signature-v1"
CONSENSUS_POLICY = "three-source-signature-v1"
BROADCAST_DATE_POLICY = "broadcast-date-signature-v1"
ATTESTED_TITLE_POLICY = "attested-title-signature-v1"
REGULAR_EPISODE_POLICY = "regular-episode-signature-v1"
RELEASE_WINDOW_POLICY = "release-window-signature-v1"
VISUAL_NOVEL_RELEASE_POLICY = "visual-novel-release-signature-v1"
LINKED_RELEASE_POLICY = "linked-anime-release-signature-v2"
STAFF_RELEASE_POLICY = "anime-staff-release-signature-v1"
REASON = (
    "Unique original title and exact date match across sources. "
    "Anime entries also have equal episode counts."
)
SITE_REASON = (
    "Current original titles, exact dates and a unique official website agree. "
    "Anime entries also have equal episode counts."
)
CONSENSUS_REASON = (
    "AniList, MyAnimeList and Bangumi agree on the normalized original title, "
    "exact premiere date and episode count. AniList and MyAnimeList share an existing identity."
)
BROADCAST_DATE_REASON = (
    "Three sources agree on the original title and episode count. AniList and MyAnimeList "
    "share an identity and an exact premiere date, and the MyAnimeList Tokyo broadcast "
    "starts after midnight on the calendar day after the Bangumi premiere date."
)
ATTESTED_TITLE_REASON = (
    "Current AniList, MyAnimeList and Bangumi records attest the same full title, "
    "premiere date and episode count with compatible media formats. AniList and MyAnimeList "
    "already share an identity."
)
REGULAR_EPISODE_REASON = (
    "Complete Bangumi episodes distinguish the regular run from specials. "
    "AniList and MyAnimeList share an identity and corroborate the full original title, "
    "regular episode count, and start and end dates with the same broadcast-date offset."
)
RELEASE_WINDOW_REASON = (
    "Three current sources agree on the original TV title and episode count. The officially "
    "linked AniList and MyAnimeList releases differ by one day at premiere and corroborate "
    "the finale. Bangumi agrees with one of those exact premiere dates."
)
VISUAL_NOVEL_RELEASE_REASON = (
    "Current Bangumi and VNDB records agree on the full normalized original title, exact "
    "release date and credited developer. Each source has a unique release for that title and date."
)
LINKED_RELEASE_REASON = (
    "AniList links directly to the MyAnimeList release. The three current records agree on "
    "the exact premiere, format and episode count. The noncompeting title is either a shared "
    "original title, a film title with a release label, or a title attested by all three sources."
)
STAFF_RELEASE_REASON = (
    "The linked AniList and MyAnimeList entries and Bangumi attest the same full title, "
    "premiere, format and episode count. Bangumi and AniList also credit the same director "
    "and another contributor in a different role."
)

_LATIN_TITLE_CHARS = digits + ascii_letters
_FULLWIDTH_TITLE_CHARS = "".join(chr(ord(char) + 0xFEE0) for char in _LATIN_TITLE_CHARS)
_FOLDED_TITLE = "regexp_replace(normalize(title,NFKC),'[^[:alnum:]]','','g')"

_ROOTS = """
WITH RECURSIVE membership(source_id,target_id) AS MATERIALIZED (
    SELECT source_entity_id,target_entity_id FROM entity_identity_membership WHERE is_active
), chain(member,root,depth) AS (
    SELECT source_id,target_id,1 FROM membership
    UNION ALL
    SELECT chain.member,m.target_id,chain.depth+1
    FROM chain JOIN membership m ON m.source_id=chain.root WHERE chain.depth<32
), canonical AS MATERIALIZED (
    SELECT DISTINCT ON (member) member,root FROM chain ORDER BY member,depth DESC
), saved AS MATERIALIZED (
    SELECT DISTINCT coalesce(c.root,l.entity_id) AS root
    FROM user_library_entry l LEFT JOIN canonical c ON c.member=l.entity_id
)
"""

_SOURCE_RECORDS = """
sources AS MATERIALIZED (
    SELECT CASE WHEN w.work_type='game' THEN 'galgame' ELSE w.work_type END AS work_type,
           e.entity_id, e.provider_record_id, p.slug AS provider,
           c.observation_id, coalesce(root.root,e.entity_id) AS root
    FROM entity_representation e
    JOIN work w ON w.entity_id=e.entity_id
    JOIN provider_record r ON r.id=e.provider_record_id AND r.status='active'
    JOIN provider_namespace n ON n.id=r.namespace_id
    JOIN provider p ON p.id=n.provider_id AND p.is_enabled
    JOIN provider_current_observation c ON c.provider_record_id=r.id AND c.schema_name='index.work'
    LEFT JOIN canonical root ON root.member=e.entity_id
    JOIN entity x ON x.id=coalesce(root.root,e.entity_id) AND x.lifecycle='active'
    WHERE e.is_active AND (
        (w.work_type='anime' AND (p.slug,n.slug) IN (
            ('bangumi','subject'),('mal','anime'),('anilist','anime')))
        OR (w.work_type IN ('galgame','game') AND (p.slug,n.slug) IN (
            ('bangumi','subject'),('vndb','vn')))
    )
)
"""

_ORIGINAL_NAMES = f"""
original_names AS MATERIALIZED (
    SELECT DISTINCT s.*, lower(btrim(regexp_replace(
        translate(normalize(n.text, NFC),
                  '{_FULLWIDTH_TITLE_CHARS}\u3000', '{_LATIN_TITLE_CHARS} '),
        '[[:space:]]+',' ','g'))) AS title
    FROM sources s JOIN entity_name n ON n.entity_id=s.entity_id
      AND n.provider_record_id=s.provider_record_id AND n.observation_id=s.observation_id
    WHERE (n.is_original OR n.kind='original') AND NOT n.is_machine_generated
      AND char_length(btrim(n.text))>=3
)
"""

_OFFICIAL_SITES = r"""
official_site_links AS MATERIALIZED (
    SELECT entity_id,provider_record_id,observation_id,url FROM external_link
    WHERE link_type IN ('official-site','official-website')
    UNION ALL
    SELECT f.entity_id,c.provider_record_id,c.observation_id,site.item #>> '{}'
    FROM predicate p JOIN fact f ON f.predicate_id=p.id AND f.status<>'rejected'
    JOIN fact_evidence evidence ON evidence.fact_id=f.id
    JOIN provider_current_observation c ON c.observation_id=evidence.observation_id
    CROSS JOIN LATERAL jsonb_path_query(f.value,'$[*] ? (@.key == "官方网站").value[*]') site(item)
    WHERE p.slug='provider-infobox' AND f.value @> '[{"key":"官方网站"}]'::jsonb
), official_site_owners AS MATERIALIZED (
    SELECT DISTINCT n.work_type,n.provider,n.entity_id,n.observation_id,
           lower(site.parts[1]) || rtrim(coalesce(site.parts[2],''),'/') AS site
    FROM sources n JOIN official_site_links link
      USING(entity_id,provider_record_id,observation_id)
    CROSS JOIN LATERAL regexp_matches(btrim(link.url),
        '^(?\:https?://)?(?\:www[.])?([a-z0-9][a-z0-9.-]*[.][a-z0-9]{2,63})(/[^?#[:space:]]*)?$',
        'i') site(parts)
), shared_sites AS MATERIALIZED (
    SELECT work_type,site FROM official_site_owners GROUP BY work_type,site
    HAVING count(DISTINCT provider)>1 AND count(*)=count(DISTINCT provider)
), exclusive_site_owners AS MATERIALIZED (
    SELECT owner.* FROM official_site_owners owner JOIN shared_sites USING(work_type,site)
)
"""

_SIGNATURES = """
source_facts AS MATERIALIZED (
    SELECT s.entity_id,s.observation_id,
        min(CASE WHEN p.slug='release-date' THEN f.value #>> '{}'
                 WHEN p.slug='release-period' AND f.value->>'precision'='day'
                 THEN f.value->>'start' END) AS release_date,
        min(f.value #>> '{}') FILTER(WHERE p.slug='episode-count') AS episodes,
        CASE WHEN count(DISTINCT f.value) FILTER(WHERE p.slug='platform')=1
          THEN min(f.value #>> '{}') FILTER(WHERE p.slug='platform') END AS platform,
        count(DISTINCT CASE WHEN p.slug='release-date' THEN f.value #>> '{}'
                           WHEN p.slug='release-period' AND f.value->>'precision'='day'
                           THEN f.value->>'start' END)>1
          OR count(DISTINCT f.value) FILTER(WHERE p.slug='episode-count')>1 AS ambiguous
    FROM (SELECT DISTINCT n.entity_id,n.observation_id FROM original_names n
          JOIN target_names t USING (work_type,title)) s
    JOIN fact f ON f.entity_id=s.entity_id AND f.status<>'rejected'
    JOIN predicate p ON p.id=f.predicate_id
      AND p.slug IN ('release-date','release-period','episode-count','platform')
    JOIN fact_evidence ev ON ev.fact_id=f.id AND ev.observation_id=s.observation_id
    GROUP BY s.entity_id,s.observation_id
), signatures AS MATERIALIZED (
    SELECT DISTINCT n.work_type,n.title,n.provider,n.entity_id,n.root,n.observation_id,
        coalesce(f.release_date,a.premiered_on::text) AS date,
        CASE WHEN n.work_type='anime' THEN coalesce(f.episodes,a.episode_count::text)
             ELSE '' END AS episodes,
        a.premiered_on,
        CASE WHEN n.provider='bangumi' THEN f.platform ELSE a.format END AS format,
        coalesce(n.provider='bangumi' AND n.work_type='anime'
            AND f.episodes=revision.payload->>'eps'
            AND revision.payload->>'total_episodes' ~ '^[1-9][0-9]*$'
            AND revision.payload->>'eps'<>revision.payload->>'total_episodes',false
        ) AS needs_episode_corroboration,
        n.folded_title
    FROM original_names n JOIN target_names t USING (work_type,title)
    LEFT JOIN source_facts f ON f.entity_id=n.entity_id AND f.observation_id=n.observation_id
    LEFT JOIN anime_profile a ON a.work_id=n.entity_id AND n.work_type='anime'
    LEFT JOIN provider_observation observation ON observation.id=n.observation_id
    LEFT JOIN mapping_run mapping ON mapping.id=observation.mapping_run_id
    LEFT JOIN provider_revision revision ON revision.id=mapping.revision_id
    WHERE (f.release_date IS NULL OR a.premiered_on IS NULL OR f.release_date=a.premiered_on::text)
      AND (f.episodes IS NULL OR coalesce(a.episode_count,0)=0 OR f.episodes=a.episode_count::text)
      AND NOT coalesce(f.ambiguous,false)
      AND (n.provider<>'anilist' OR (
          a.premiered_on IS NOT NULL
          AND revision.payload->'startDate' @> jsonb_build_object(
            'year', extract(year FROM a.premiered_on),
            'month', extract(month FROM a.premiered_on),
            'day', extract(day FROM a.premiered_on)
          )
      ))
)
"""

_ATTESTED_MATCHES = """
WITH title_keys AS MATERIALIZED (
    SELECT source.provider,source.entity_id,source.root,source.observation_id,
        profile.premiered_on,profile.episode_count,profile.format,variant.title,
        bool_or(name.is_original OR name.kind='original') AS original,
        bool_and(variant.movie_label_removed) AS movie_label_removed
    FROM catalogue_current_sources source
    JOIN anime_profile profile ON profile.work_id=source.entity_id
      AND profile.premiered_on IS NOT NULL
    JOIN entity_name name ON name.entity_id=source.entity_id
      AND name.provider_record_id=source.provider_record_id
      AND name.observation_id=source.observation_id
      AND NOT name.is_machine_generated
    CROSS JOIN LATERAL (SELECT lower(normalize(btrim(name.text),NFKC)) AS title) normalized
    CROSS JOIN LATERAL (
        SELECT nullif(regexp_replace(normalized.title,
            '^(劇場版|映画)[[:space:][:punct:]「『]*',''),normalized.title) AS title
    ) without_label
    CROSS JOIN LATERAL (
        VALUES (regexp_replace(normalized.title,'[^[:alnum:]]','','g'),false),
               (regexp_replace(without_label.title,'[^[:alnum:]]','','g'),true)
    ) variant(title,movie_label_removed)
    WHERE source.work_type='anime' AND char_length(variant.title)>=6
    GROUP BY 1,2,3,4,5,6,7,8
), shared AS MATERIALIZED (
    SELECT title,premiered_on FROM title_keys GROUP BY title,premiered_on
    HAVING count(DISTINCT provider)=3 AND count(DISTINCT (provider,entity_id))=3
       AND count(DISTINCT observation_id)=3 AND count(DISTINCT root)=2 AND bool_or(original)
), evidence AS MATERIALIZED (
    SELECT key.*,revision.payload,
           CASE format WHEN 'TV_SHORT' THEN 'TV' WHEN 'TV_SPECIAL' THEN 'SPECIAL'
                       ELSE format END AS media_format,
           CASE upper(revision.payload->>'platform')
               WHEN '劇場版' THEN 'MOVIE' WHEN '剧场版' THEN 'MOVIE' WHEN 'MOVIE' THEN 'MOVIE'
               WHEN 'WEB' THEN 'ONA' WHEN 'OVA' THEN 'OVA' WHEN 'TV' THEN 'TV'
           END AS bangumi_format
    FROM shared JOIN title_keys key USING(title,premiered_on)
    JOIN provider_observation observation ON observation.id=key.observation_id
    JOIN mapping_run mapping ON mapping.id=observation.mapping_run_id
    JOIN provider_revision revision ON revision.id=mapping.revision_id
    WHERE key.episode_count>0
)
SELECT b.entity_id AS bangumi_id,b.root AS bangumi_root,b.observation_id AS bangumi_observation,
       a.entity_id AS anilist_id,a.root AS anilist_root,a.observation_id AS anilist_observation,
       m.entity_id AS mal_id,m.observation_id AS mal_observation,b.title AS attested_title
FROM evidence b
JOIN evidence a USING(title,premiered_on,episode_count)
JOIN evidence m USING(title,premiered_on,episode_count)
WHERE b.provider='bangumi' AND a.provider='anilist' AND m.provider='mal'
  AND a.root=m.root AND b.root<>a.root
  AND a.media_format=m.media_format AND a.media_format IN ('MOVIE','TV','ONA','OVA','SPECIAL')
  AND (b.bangumi_format IS NULL OR b.bangumi_format=a.media_format)
  AND (NOT (b.movie_label_removed OR a.movie_label_removed OR m.movie_label_removed)
       OR (a.media_format='MOVIE' AND b.bangumi_format='MOVIE'))
  AND b.payload->>'date'=b.premiered_on::text
  AND (CASE WHEN b.payload->>'eps' ~ '^[1-9][0-9]*$' THEN b.payload->>'eps'
             ELSE b.payload->>'total_episodes' END)=b.episode_count::text
  AND m.payload->>'start_date'=m.premiered_on::text
  AND m.payload->>'num_episodes'=m.episode_count::text
  AND a.payload->>'episodes'=a.episode_count::text
  AND a.payload->'startDate' @> jsonb_build_object(
      'year',extract(year FROM a.premiered_on),'month',extract(month FROM a.premiered_on),
      'day',extract(day FROM a.premiered_on)
  )
"""

_PAIRS = """
match_keys AS (
    SELECT work_type,title,provider,entity_id,root,observation_id,date,episodes,
           needs_episode_corroboration,''::text AS site FROM signatures
    UNION ALL
    SELECT signature.work_type,signature.folded_title AS title,
           signature.provider,signature.entity_id,signature.root,signature.observation_id,
           signature.date,signature.episodes,signature.needs_episode_corroboration,owner.site
    FROM signatures signature JOIN exclusive_site_owners owner
      USING(work_type,provider,entity_id,observation_id)
), deduplicated_keys AS (
    SELECT DISTINCT * FROM match_keys
),
unique_signatures AS MATERIALIZED (
    SELECT work_type,title,date,episodes,site,provider,
           (array_agg(entity_id ORDER BY entity_id))[1] AS entity_id,
           (array_agg(root ORDER BY entity_id))[1] AS root,
           (array_agg(observation_id ORDER BY entity_id))[1] AS observation_id,
           bool_or(needs_episode_corroboration) AS needs_episode_corroboration
    FROM deduplicated_keys
    WHERE char_length(title)>=3 AND date ~ '^\\d{4}-\\d{2}-\\d{2}$'
      AND (work_type='galgame' OR episodes ~ '^[1-9][0-9]*$')
    GROUP BY work_type,title,date,episodes,site,provider HAVING count(*)=1
), corroborated AS MATERIALIZED (
    SELECT folded_title,date,episodes FROM signatures
    WHERE work_type='anime' AND char_length(folded_title)>=6
      AND date ~ '^\\d{4}-\\d{2}-\\d{2}$' AND episodes ~ '^[1-9][0-9]*$'
    GROUP BY folded_title,date,episodes
    HAVING count(DISTINCT provider)=3 AND count(DISTINCT (provider,entity_id))=3
       AND count(DISTINCT observation_id)=3 AND count(DISTINCT root)=2
), overnight_broadcasts AS MATERIALIZED (
    SELECT b.entity_id AS bangumi_id,b.root AS bangumi_root,b.observation_id AS bangumi_observation,
           a.entity_id AS anilist_id,a.root AS anilist_root,a.observation_id AS anilist_observation,
           m.entity_id AS mal_id,m.observation_id AS mal_observation
    FROM signatures m
    JOIN signatures a ON a.folded_title=m.folded_title AND a.episodes=m.episodes
      AND a.premiered_on=m.premiered_on AND a.date=m.date AND a.root=m.root AND a.provider='anilist'
    JOIN signatures b ON b.folded_title=m.folded_title AND b.episodes=m.episodes
      AND b.premiered_on=m.premiered_on-1 AND b.root<>m.root AND b.provider='bangumi'
    JOIN provider_observation observation ON observation.id=m.observation_id
    JOIN mapping_run mapping ON mapping.id=observation.mapping_run_id
    JOIN provider_revision revision ON revision.id=mapping.revision_id
    WHERE m.provider='mal' AND (m.work_type,a.work_type,b.work_type)=('anime','anime','anime')
      AND m.format='TV' AND a.format IN ('TV','TV_SHORT') AND b.format='TV'
      AND char_length(m.folded_title)>=6 AND m.episodes ~ '^[1-9][0-9]*$' AND m.episodes<>'1'
      AND m.date=m.premiered_on::text AND b.date=b.premiered_on::text
      AND revision.payload->>'start_date'=m.date
      AND revision.payload#>>'{broadcast,start_time}' ~ '^0[0-5]:[0-5][0-9]$'
      AND lower(revision.payload#>>'{broadcast,day_of_the_week}')
          =lower(to_char(m.premiered_on,'FMDay'))
      AND NOT EXISTS (
          SELECT 1 FROM signatures competitor
          WHERE competitor.work_type='anime' AND competitor.folded_title=m.folded_title
            AND competitor.premiered_on BETWEEN b.premiered_on AND m.premiered_on
            AND competitor.entity_id NOT IN (b.entity_id,a.entity_id,m.entity_id)
      )
), source_pairs AS MATERIALIZED (
    SELECT a.entity_id AS a_id,b.entity_id AS b_id,a.root AS a_root,b.root AS b_root,
           a.observation_id AS a_observation,b.observation_id AS b_observation,
           a.provider AS a_provider,b.provider AS b_provider,
           nullif(a.site,'') AS official_site,
           NULL::uuid AS corroborating_entity,NULL::uuid AS corroborating_observation,
           false AS overnight_broadcast,NULL::text AS attested_title,
           NULL::uuid AS episode_observation,NULL::integer AS regular_count,
           NULL::integer AS date_offset,NULL::jsonb AS release_window,
           NULL::jsonb AS visual_novel_release,NULL::jsonb AS linked_release
    FROM unique_signatures a JOIN unique_signatures b USING(work_type,title,date,episodes,site)
    WHERE a.provider<>b.provider AND a.entity_id<b.entity_id AND a.root<>b.root
      AND NOT (a.needs_episode_corroboration OR b.needs_episode_corroboration)
    UNION
    SELECT a.entity_id,b.entity_id,a.root,b.root,a.observation_id,b.observation_id,
           a.provider,b.provider,NULL,m.entity_id,m.observation_id,false,NULL,NULL,NULL,NULL,NULL,
           NULL,NULL
    FROM corroborated c JOIN signatures a USING(folded_title,date,episodes)
    JOIN signatures b USING(folded_title,date,episodes)
    JOIN signatures m USING(folded_title,date,episodes)
    WHERE a.provider='bangumi' AND b.provider='anilist' AND m.provider='mal'
      AND a.work_type='anime' AND b.work_type='anime' AND m.work_type='anime'
      AND b.root=m.root AND a.root<>b.root
    UNION
    SELECT bangumi_id,anilist_id,bangumi_root,anilist_root,bangumi_observation,anilist_observation,
           'bangumi','anilist',NULL,mal_id,mal_observation,true,NULL,NULL,NULL,-1,NULL,NULL,NULL
    FROM overnight_broadcasts
    UNION
    SELECT bangumi_id,anilist_id,bangumi_root,anilist_root,bangumi_observation,anilist_observation,
           'bangumi','anilist',NULL,mal_id,mal_observation,false,attested_title,NULL,NULL,NULL,
           NULL,NULL,NULL
    FROM catalogue_attested_matches
    UNION
    SELECT bangumi_id,anilist_id,bangumi_root,anilist_root,bangumi_observation,anilist_observation,
           'bangumi','anilist',NULL,mal_id,mal_observation,false,attested_title,
           episode_observation,regular_count,date_offset,NULL,NULL,NULL
    FROM regular_episode_matches
    UNION
    SELECT bangumi_id,anilist_id,bangumi_root,anilist_root,bangumi_observation,anilist_observation,
           'bangumi','anilist',NULL,mal_id,mal_observation,false,attested_title,
           NULL,NULL,NULL,release_window,NULL,NULL
    FROM release_window_matches
    UNION
    SELECT bangumi_id,vndb_id,bangumi_root,vndb_root,bangumi_observation,vndb_observation,
           'bangumi','vndb',NULL,NULL,NULL,false,NULL,NULL,NULL,NULL,NULL,visual_novel_release,NULL
    FROM visual_novel_release_matches
    UNION
    SELECT bangumi_id,anilist_id,bangumi_root,anilist_root,bangumi_observation,anilist_observation,
           'bangumi','anilist',NULL,mal_id,mal_observation,false,NULL,NULL,NULL,NULL,NULL,NULL,
           linked_release
    FROM linked_release_matches
), candidate_roots(root) AS MATERIALIZED (
    SELECT a_root FROM source_pairs
    UNION
    SELECT b_root FROM source_pairs
), candidate_members(root,entity_id) AS (
    SELECT root,root FROM candidate_roots
    UNION ALL
    SELECT c.root,c.member FROM canonical c JOIN candidate_roots USING(root)
), cluster_providers AS MATERIALIZED (
    SELECT DISTINCT member.root,source.provider_id
    FROM candidate_members member CROSS JOIN LATERAL (
        SELECT n.provider_id
        FROM entity_representation e
        JOIN provider_record r ON r.id=e.provider_record_id AND r.status='active'
        JOIN provider_namespace n ON n.id=r.namespace_id
        WHERE e.entity_id=member.entity_id AND e.is_active OFFSET 0
    ) source
), pairs AS MATERIALIZED (
    SELECT p.* FROM source_pairs p
    WHERE NOT EXISTS (
        SELECT 1 FROM cluster_providers a JOIN cluster_providers b USING(provider_id)
        WHERE a.root=p.a_root AND b.root=p.b_root
    )
), choices AS MATERIALIZED (
    SELECT a_root AS source_root,b_root AS target_root,b_provider AS target_provider FROM pairs
    UNION
    SELECT b_root,a_root,a_provider FROM pairs
), ambiguous AS MATERIALIZED (
    SELECT source_root,target_provider FROM choices
    GROUP BY source_root,target_provider HAVING count(DISTINCT target_root)>1
)
SELECT DISTINCT ON (least(a_root,b_root),greatest(a_root,b_root))
    least(a_id,b_id) AS left_id,greatest(a_id,b_id) AS right_id,
    CASE WHEN a_id<b_id THEN a_observation ELSE b_observation END AS left_observation,
    CASE WHEN a_id<b_id THEN b_observation ELSE a_observation END AS right_observation,
    (a_root IN (SELECT root FROM saved) OR b_root IN (SELECT root FROM saved)) AS saved,
    official_site,corroborating_entity,corroborating_observation,overnight_broadcast,attested_title,
    episode_observation,regular_count,date_offset,release_window,visual_novel_release,linked_release,
    b_id AS corroborating_partner
FROM pairs
WHERE (NOT :saved_only OR a_root IN (SELECT root FROM saved) OR b_root IN (SELECT root FROM saved))
  AND NOT EXISTS (SELECT 1 FROM ambiguous WHERE source_root=a_root AND target_provider=b_provider)
  AND NOT EXISTS (SELECT 1 FROM ambiguous WHERE source_root=b_root AND target_provider=a_provider)
ORDER BY least(a_root,b_root),greatest(a_root,b_root),
         linked_release NULLS FIRST,visual_novel_release NULLS FIRST,
         release_window NULLS FIRST,episode_observation NULLS FIRST,
         attested_title NULLS FIRST,overnight_broadcast,
         (corroborating_observation IS NOT NULL) DESC,official_site NULLS LAST,
         left_id,right_id,left_observation,right_observation
"""


async def discover(session: AsyncSession, *, saved_only: bool) -> list[Any]:
    await session.execute(text("SET LOCAL statement_timeout='120s'"))
    # The large cross-source query has many branches with few matches. Compiling
    # every branch costs more than executing it against the staged evidence.
    await session.execute(text("SET LOCAL jit=off"))

    # Give PostgreSQL real cardinality estimates before joining the full census
    # of source names and facts. The staging tables live only for this transaction.
    await session.execute(
        text(
            "CREATE TEMP TABLE catalogue_current_sources ON COMMIT DROP AS "
            f"{_ROOTS}, {_SOURCE_RECORDS} SELECT * FROM sources"
        )
    )
    await session.execute(text("ANALYZE catalogue_current_sources"))
    await session.execute(
        text("CREATE TEMP TABLE catalogue_attested_matches ON COMMIT DROP AS " + _ATTESTED_MATCHES)
    )
    await session.execute(text("ANALYZE catalogue_attested_matches"))
    await session.execute(
        text(
            "CREATE TEMP TABLE catalogue_original_names ON COMMIT DROP AS "
            "WITH sources AS NOT MATERIALIZED (SELECT * FROM catalogue_current_sources), "
            f"{_ORIGINAL_NAMES} SELECT *,{_FOLDED_TITLE} AS folded_title FROM original_names"
        )
    )
    await session.execute(text("ANALYZE catalogue_original_names"))
    await session.execute(text("CREATE INDEX ON catalogue_original_names (folded_title,provider)"))
    await session.execute(
        text(
            "CREATE TEMP TABLE catalogue_site_owners ON COMMIT DROP AS "
            "WITH sources AS NOT MATERIALIZED (SELECT * FROM catalogue_current_sources), "
            f"{_OFFICIAL_SITES} SELECT * FROM exclusive_site_owners"
        )
    )
    await session.execute(text("ANALYZE catalogue_site_owners"))
    await session.execute(
        text(
            "CREATE TEMP TABLE catalogue_signatures ON COMMIT DROP AS "
            "WITH original_names AS NOT MATERIALIZED (SELECT * FROM catalogue_original_names), "
            "folded_names AS (SELECT folded_title FROM original_names WHERE work_type='anime' "
            "GROUP BY folded_title HAVING count(DISTINCT provider)=3), "
            "target_names AS (SELECT work_type,title FROM original_names "
            "GROUP BY work_type,title HAVING count(DISTINCT provider)>1 "
            "UNION SELECT work_type,title FROM original_names "
            "JOIN catalogue_site_owners USING(work_type,provider,entity_id,observation_id) "
            "UNION SELECT work_type,title FROM original_names "
            "JOIN folded_names USING(folded_title) "
            "WHERE work_type='anime'), "
            f"{_SIGNATURES} SELECT * FROM signatures"
        )
    )
    await session.execute(text("ANALYZE catalogue_signatures"))
    await session.execute(
        text(
            "CREATE INDEX ON catalogue_signatures (provider,folded_title,episodes,premiered_on)"
            " WHERE work_type='anime'"
        )
    )
    rows = await fetch(
        session,
        f"{_ROOTS}, signatures AS NOT MATERIALIZED (SELECT * FROM catalogue_signatures), "
        "exclusive_site_owners AS NOT MATERIALIZED (SELECT * FROM catalogue_site_owners), "
        f"regular_episode_matches AS MATERIALIZED ({REGULAR_EPISODE_SOURCES}), "
        f"release_window_matches AS MATERIALIZED ({RELEASE_WINDOW_SOURCES}), "
        f"visual_novel_release_matches AS MATERIALIZED ({VISUAL_NOVEL_RELEASE_SOURCES}), "
        f"linked_release_matches AS MATERIALIZED ({LINKED_RELEASE_SOURCES}), "
        f"{_PAIRS}",
        {
            "saved_only": saved_only,
            "coverage": await coverage_parameters(session),
            "linked_staff_roles": STAFF_ROLES,
        },
    )
    return sorted(rows, key=lambda row: not row.saved)


async def apply_match(session: AsyncSession, row: Any) -> str:
    left, right = [await resolution.resolve(session, item) for item in (row.left_id, row.right_id)]
    if left == right:
        return "already_bound"
    await fetch(
        session,
        "SELECT id FROM entity WHERE id=ANY(:ids) ORDER BY id FOR UPDATE",
        {"ids": [left, right]},
    )
    if left != await resolution.resolve(session, row.left_id) or right != await resolution.resolve(
        session, row.right_id
    ):
        return "changed"
    left_ids, right_ids = [
        list(await resolution.cluster_ids(session, root)) for root in (left, right)
    ]
    observations = [row.left_observation, row.right_observation]
    policy, reason = (SITE_POLICY, SITE_REASON) if row.official_site else (POLICY, REASON)
    if row.visual_novel_release:
        policy, reason = VISUAL_NOVEL_RELEASE_POLICY, VISUAL_NOVEL_RELEASE_REASON
    if row.corroborating_observation:
        partner_ids = left_ids if row.corroborating_partner == row.left_id else right_ids
        if row.corroborating_entity not in partner_ids:
            return "changed"
        observations.append(row.corroborating_observation)
        policy, reason = CONSENSUS_POLICY, CONSENSUS_REASON
        if row.overnight_broadcast:
            policy, reason = BROADCAST_DATE_POLICY, BROADCAST_DATE_REASON
        if row.attested_title:
            policy, reason = ATTESTED_TITLE_POLICY, ATTESTED_TITLE_REASON
        if row.episode_observation:
            observations.append(row.episode_observation)
            policy, reason = REGULAR_EPISODE_POLICY, REGULAR_EPISODE_REASON
        if row.release_window:
            policy, reason = RELEASE_WINDOW_POLICY, RELEASE_WINDOW_REASON
        if row.linked_release:
            policy, reason = LINKED_RELEASE_POLICY, LINKED_RELEASE_REASON
            if row.linked_release.get("title_form") == "staff":
                policy, reason = STAFF_RELEASE_POLICY, STAFF_RELEASE_REASON
    checks = await fetch(
        session,
        """
        WITH current_evidence AS MATERIALIZED (
          SELECT current.observation_id FROM provider_current_observation current
          JOIN provider_record record ON record.id=current.provider_record_id
            AND record.status='active'
          JOIN provider_namespace namespace ON namespace.id=record.namespace_id
          JOIN provider provider ON provider.id=namespace.provider_id AND provider.is_enabled
          WHERE current.observation_id=ANY(:observations)
          ORDER BY current.observation_id FOR SHARE OF current
        ), sources AS (
          SELECT DISTINCT n.provider_id, e.entity_id=ANY(:left) AS lhs
          FROM entity_representation e JOIN provider_record r ON r.id=e.provider_record_id
          JOIN provider_namespace n ON n.id=r.namespace_id
          WHERE (e.entity_id=ANY(:left) OR e.entity_id=ANY(:right))
            AND e.is_active AND r.status='active'
        )
        SELECT (SELECT count(*) FROM current_evidence)<>:observation_count OR EXISTS (
            SELECT 1 FROM sources GROUP BY provider_id HAVING count(*)>1
        ) OR EXISTS (
            SELECT 1 FROM match_candidate c JOIN candidate_decision d ON d.candidate_id=c.id
            WHERE d.outcome IN ('reject','group')
              AND ((c.left_entity_id=ANY(:left) AND c.right_entity_id=ANY(:right))
                OR (c.left_entity_id=ANY(:right) AND c.right_entity_id=ANY(:left)))
        ) AS blocked
        """,
        {
            "left": left_ids,
            "right": right_ids,
            "observations": observations,
            "observation_count": len(observations),
        },
    )
    if checks[0].blocked or await explicitly_distinct(
        session, left=set(left_ids), right=set(right_ids)
    ):
        return "conflict"
    try:
        async with session.begin_nested():
            candidates = await fetch(
                session,
                """
                INSERT INTO match_candidate (id,left_entity_id,right_entity_id,policy_version,
                    score,runner_up_margin,status,hard_conflicts,created_at,updated_at)
                VALUES (gen_random_uuid(),:left,:right,:policy,1,1,'pending','[]',now(),now())
                ON CONFLICT (left_entity_id,right_entity_id,policy_version) DO NOTHING
                RETURNING id
                """,
                {"left": row.left_id, "right": row.right_id, "policy": policy},
            )
            if not candidates:
                return "decided"
            await fetch(
                session,
                """
                INSERT INTO match_evidence
                    (candidate_id,evidence_type,value,weight,created_at,updated_at)
                VALUES (:candidate,'source_signature',
                    jsonb_strip_nulls(jsonb_build_object('left_observation',CAST(:left AS uuid),
                        'right_observation',CAST(:right AS uuid),
                        'official_site',CAST(:site AS text),
                        'corroborating_observation',CAST(:corroboration AS uuid),
                        'attested_title',CAST(:title AS text),
                        'episode_observation',CAST(:episode_observation AS uuid),
                        'regular_episode_count',CAST(:regular_count AS integer),
                        'release_window',CAST(:release_window AS jsonb),
                        'visual_novel_release',CAST(:visual_novel_release AS jsonb),
                        'linked_release',CAST(:linked_release AS jsonb),
                        'bangumi_date_offset_days',CAST(:date_offset AS integer))),1,now(),now())
                RETURNING id
                """,
                {
                    "candidate": candidates[0].id,
                    "left": row.left_observation,
                    "right": row.right_observation,
                    "site": row.official_site,
                    "corroboration": row.corroborating_observation,
                    "title": row.attested_title,
                    "episode_observation": row.episode_observation,
                    "regular_count": row.regular_count,
                    "release_window": json.dumps(row.release_window)
                    if row.release_window
                    else None,
                    "visual_novel_release": json.dumps(row.visual_novel_release)
                    if row.visual_novel_release
                    else None,
                    "linked_release": json.dumps(row.linked_release)
                    if row.linked_release
                    else None,
                    "date_offset": row.date_offset,
                },
            )
            await resolution.decide(
                session,
                candidate_id=candidates[0].id,
                outcome="bind",
                reason=reason,
                decided_by="source_signature",
            )
            await fetch(
                session,
                """
                UPDATE catalogue_change SET available_at=now(),updated_at=now()
                WHERE entity_id=ANY(:entities) AND phase='match' AND available_at>now()
                  AND (lease_until IS NULL OR lease_until<=now()) RETURNING id
                """,
                {"entities": left_ids + right_ids},
            )
    except resolution.ResolutionError:
        return "conflict"
    return "bound"
