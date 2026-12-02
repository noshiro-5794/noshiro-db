"""Reconcile complete TV runs with a one-day difference in release dates."""

SOURCES = """
WITH linked AS MATERIALIZED (
    SELECT a.entity_id AS anilist_id,a.observation_id AS anilist_observation,
           m.entity_id AS mal_id,m.observation_id AS mal_observation,
           m.provider_record_id AS mal_record_id,a.root,
           ap.premiered_on AS anilist_start,mp.premiered_on AS mal_start,
           ap.ended_on AS anilist_end,mp.ended_on AS mal_end,ap.episode_count
    FROM catalogue_current_sources a
    JOIN catalogue_current_sources m ON m.root=a.root AND m.provider='mal' AND m.work_type='anime'
    JOIN anime_profile ap ON ap.work_id=a.entity_id
    JOIN anime_profile mp ON mp.work_id=m.entity_id
    WHERE a.provider='anilist' AND a.work_type='anime'
      AND ap.format IN ('TV','TV_SHORT') AND mp.format IN ('TV','TV_SHORT')
      AND ap.episode_count=mp.episode_count AND ap.episode_count>1
      AND abs(ap.premiered_on-mp.premiered_on)=1
      AND ap.ended_on>ap.premiered_on AND mp.ended_on>mp.premiered_on
      AND ap.ended_on<CURRENT_DATE AND mp.ended_on<CURRENT_DATE
      AND ap.ended_on-mp.ended_on IN (0,ap.premiered_on-mp.premiered_on)
), corroborated AS MATERIALIZED (
    SELECT l.*,an.folded_title
    FROM linked l
    JOIN catalogue_original_names an
      ON an.entity_id=l.anilist_id AND an.observation_id=l.anilist_observation
    JOIN catalogue_original_names mn
      ON mn.entity_id=l.mal_id AND mn.observation_id=l.mal_observation
      AND mn.folded_title=an.folded_title
    JOIN provider_record mal_record ON mal_record.id=l.mal_record_id
    JOIN provider_observation ao ON ao.id=l.anilist_observation
    JOIN mapping_run am ON am.id=ao.mapping_run_id
    JOIN provider_revision ar ON ar.id=am.revision_id
    JOIN provider_observation mo ON mo.id=l.mal_observation
    JOIN mapping_run mm ON mm.id=mo.mapping_run_id
    JOIN provider_revision mr ON mr.id=mm.revision_id
    WHERE char_length(an.folded_title)>=6
      AND ar.payload->>'idMal'=mal_record.external_id
      AND ar.payload->>'status'='FINISHED' AND mr.payload->>'status'='finished_airing'
      AND ar.payload->>'episodes'=l.episode_count::text
      AND mr.payload->>'num_episodes'=l.episode_count::text
      AND ar.payload->'startDate' @> jsonb_build_object(
        'year',extract(year FROM l.anilist_start),'month',extract(month FROM l.anilist_start),
        'day',extract(day FROM l.anilist_start))
      AND ar.payload->'endDate' @> jsonb_build_object(
        'year',extract(year FROM l.anilist_end),'month',extract(month FROM l.anilist_end),
        'day',extract(day FROM l.anilist_end))
      AND mr.payload->>'start_date'=l.mal_start::text AND mr.payload->>'end_date'=l.mal_end::text
)
SELECT b.entity_id AS bangumi_id,b.root AS bangumi_root,b.observation_id AS bangumi_observation,
       l.anilist_id,l.root AS anilist_root,l.anilist_observation,l.mal_id,l.mal_observation,
       l.folded_title AS attested_title,
       jsonb_build_object('bangumi_start',profile.premiered_on,'anilist_start',l.anilist_start,
                          'anilist_end',l.anilist_end,'mal_start',l.mal_start,'mal_end',l.mal_end)
       AS release_window
FROM corroborated l
JOIN catalogue_original_names b ON b.provider='bangumi' AND b.work_type='anime'
  AND b.folded_title=l.folded_title AND b.root<>l.root
JOIN anime_profile profile ON profile.work_id=b.entity_id AND profile.episode_count=l.episode_count
  AND profile.premiered_on IN (l.anilist_start,l.mal_start)
JOIN provider_observation bo ON bo.id=b.observation_id
JOIN mapping_run bm ON bm.id=bo.mapping_run_id
JOIN provider_revision br ON br.id=bm.revision_id
WHERE br.payload->>'platform'='TV' AND br.payload->>'date'=profile.premiered_on::text
  AND (CASE WHEN br.payload->>'eps' ~ '^[1-9][0-9]*$' THEN br.payload->>'eps'
            ELSE br.payload->>'total_episodes' END)=l.episode_count::text
  AND NOT EXISTS (
    SELECT 1 FROM catalogue_original_names rival
    JOIN anime_profile detail ON detail.work_id=rival.entity_id
    WHERE rival.work_type='anime' AND rival.folded_title=l.folded_title
      AND rival.entity_id NOT IN (b.entity_id,l.anilist_id,l.mal_id)
      AND detail.premiered_on IN (l.anilist_start,l.mal_start)
  )
"""
