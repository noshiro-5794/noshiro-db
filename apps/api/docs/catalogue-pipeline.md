# Catalogue pipeline design

The catalogue uses PostgreSQL for source identity, structured observations,
entity membership, and published metadata. Celery runs fetching, matching, and
metadata generation. Generated synopsis publication remains a separate step. Raw responses and
ranking signals have independent lifecycles.

## Source documents and mapping

The worker commits each eligible response body to `ingest.source_document`
before JSON decoding. Document bytes are deduplicated per provider. Separate
fetch events record the endpoint path, HTTP method, status, media type, time,
and a request fingerprint. Credentials, request bodies, and URL query values
stay outside the archive. `ingest.revision_source` traces each parsed revision
to the relevant response and JSON location.

Catalogue fetches and complete manual Bangumi syncs retain a batch identifier.
Replay runs the provider parser and mapper with archived responses, including
paginated follow-ups. It previews projections in a rolled-back transaction by
default. Applying a batch requires current, active source revisions. Historical
records created before original-response retention retain their parsed input.

Mapper runs reference a parsed revision and its versioned observation. Typed
tables hold names, people, episodes, credits, and work relationships. A
current-observation pointer identifies the selected projection. When the
observation is identical to its parsed revision, the mapping run references
that revision's payload. Only distinct projection data is stored on the
observation.

Bangumi redirects confirmed by the source response are stored with the original
and target records and HTTP status. The record links to the archived fetch
when the source policy permits raw response storage. A resolved redirect keeps
the old entity URL and library references and excludes its superseded source
record from current reconciliation. A redirect alone is insufficient for
collection eligibility. Existing independently sourced identities and
conflicting library entries stay available for further reconciliation.

## Identity and relationship read models

An entity has a stable public UUID. Source identities retain their own stable
keys and observation history. A same-entity decision changes an effective
membership record and publishes an audit event. Compatibility checks run before
activation, including entity type, granularity, conflicting verified identifiers
and visibility. Ending a membership rebuilds the affected published outputs.
User records keep their original targets and review history, including records
created while a match was active. Public aliases provide address continuity.

Candidate discovery only records evidence and advances its source cursor.
Matching dispatch considers one candidate per current pair of canonical works,
skipping hard conflicts, existing proposals, and recent failures. A model
proposal can become an automatic decision only under the enabled policy for
its candidate version and a passing evaluation.

Episode lists use one eligible provider per work, including that provider's
titles, ordering, and episode fields. A complete collection takes precedence
over an unknown or partial one. Within the same coverage level, the configured
provider order applies. Credits fall back by normalized role and deduplicate contributors by
canonical identity. Related work edges prefer higher-priority evidence for the
same canonical target and relation type. Distinct edges can come from multiple
providers. Provider policy and current observation checks run before selection.
Grouping two distinct works creates a same-season relation. The episode
partition reconciler can recognize a run with different boundaries from
complete, matching chronological episode evidence and a shared series title.
Each edge records the covered episode range on each side, preserving source
entries, calendars, and library progress.
Published collection slugs retain their existing navigation targets.

Credit roles and relationship types have stable vocabulary keys. The credit
read model localizes known roles in Chinese, Japanese, and English and retains
the source wording for unknown roles. The Web app localizes relationship keys.
Raw credits and relationship evidence remain available for replay and review.
Scoped `taxonomy_alias` entries support reviewed AI vocabulary normalization.
Model proposals enter the claim audit trail before review. The source mapper
preserves platform text, original role text, and source field labels.

## Entity metadata and publication

Only the subject entity is in the metadata generation scope. Related episodes,
credits, characters and works use deterministic catalogue read models. Names
from sources remain available separately from the name chosen for publication.
Campaign enrichment selects settled identity groups with at least two sources
enabled for AI use. Remaining cross-group match candidates defer enrichment
while a supported source is missing from the identity.

| Record | Responsibility |
| --- | --- |
| `entity_metadata_revision` | Candidate or approved title, synopsis, and cover per work and language. Stores the exact chosen title, references to the source name and asset, the evidence fingerprint, generator/model versions, and the reviewer. |
| `entity_metadata_citation` | Ordered references to the source descriptions used by a revision, with a content digest for each excerpt. |
| `entity_metadata_field_choice` | Reviewed labels and references to eligible work field evidence for animation and visual novels. |
| `entity_metadata_publication` | One current revision per work and language. A composite foreign key enforces the publication scope. |
| `agent_step` and `ai_run` | Generation status, model, usage, and outcome. Worker-generated revisions reference their generating step. |

Approval checks the evidence fingerprint and current identity within the publication
transaction. The previous approved revision remains available for review. Each
public read rechecks current source evidence and policy before serving a revision.
Title choices reference current observations owned by the work's source record.
Backfill can retain the text and citations of an approved synopsis with an
outdated title reference by publishing a new revision with a current title.
It rechecks each citation against the current source by content digest, including
evidence outside the description list selected for new model requests.
The site uses deterministic name, description, and cover selection when a published
value becomes ineligible.

A new library entry requires an active merged work and a current publication.
Users can continue to manage entries created before this rule.

## Catalogue backfill

The backfill prioritizes saved works. It reconciles unique cross-provider original
titles with an exact release date and checks episode counts for anime. It then
checks verified cross-provider episode ranges for differently split seasons and
publishes current source-backed profiles in Simplified Chinese, Japanese and
English, preserving existing eligible publications. Model-generated synopses
continue through the metadata harness.

For an overnight TV premiere, Bangumi may use the previous evening's date.
The reconciler accepts that offset when AniList and MyAnimeList already share
an identity and exact premiere day, all three works agree on original title
and episode count, and the MyAnimeList Tokyo broadcast confirms the day and
an after-midnight start. A competing title on either day prevents the match.

An established AniList and MyAnimeList identity can also accept a Bangumi
counterpart when all three sources attest the same full title or alias,
exact premiere day and episode count. The format must agree where known.
Japanese movie labels may be folded when all three records identify a film.
Competing works with the same title and premiere keep the pair open even
when their episode counts differ.

For a completed TV run, AniList and MyAnimeList may report adjacent premiere
dates. Reconciliation accepts Bangumi's exact date from that window when all
three share the original title and episode count and AniList's current
MyAnimeList ID confirms the existing identity. The finales must agree or
show the same one-day shift. A competing current title on either premiere
date keeps the comparison open. The decision records the dates and the three
source observations.

Bangumi anime projections prefer the declared episode count in `eps`, with
`total_episodes` as a fallback when no count is declared. The fact records
which field supplied the value. When the two counts disagree, an exact-source
bind uses corroborating counts from both AniList and MyAnimeList.
When a complete Bangumi collection identifies specials included in the declared
count, reconciliation can use its regular episodes. It requires an established
AniList–MyAnimeList identity with the same original title, regular episode
count, media format and premiere-to-finale dates. A one-day shift at both ends
requires an after-midnight broadcast on the corroborating MyAnimeList entry.
The identity decision references the episode collection and three current work
observations.
Run `uv run python -m scripts.reproject_bangumi_episode_counts` to preview
repairs from current stored revisions. Add `--apply` to run the current mapper
against those revisions and preserve the original source timestamps.

```sh
uv run python -m scripts.process_catalogue --saved-only --apply
uv run python -m scripts.process_catalogue --apply
```

The full-catalogue workflow finishes in stages. Current source observations
and provider IDs establish exact identities first. Candidate ranking works
on canonical pairs. It prioritizes saved works and anime present at AniList and
MAL that still need a Bangumi counterpart. Cloud comparison receives derived
signals only. Known release dates, comparable formats, episode ranges and
independently verified work relationships distinguish remakes, sequels and
split seasons. Cross-provider identity and episode overlap are separate
operations. Uncertain pairs remain available for later evidence.

The daily MAL reconciliation checks for two-installment releases with current
cross-source IDs, independent release dates, and a unique direct sequel in
AniList. It records the corresponding episode range for each part. Historical
MAL ID merges can be reversed automatically when the original membership and
both source works are unambiguous and the cluster has no library entries.

The same daily task compares complete episode collections from AniList and
Bangumi. It follows current sequel links with a shared source title, then
checks the full dated episode sequence across different season boundaries.
Each partial overlap records ranges in both directions and retains the
observations for the two runs. The grouping preserves individual work
identities and their source records.

When AniList and MyAnimeList agree on the dates and episode count of each
explicitly named part, Bangumi's complete numbered collection can establish
the episode ranges. Each range must match the part's first and last airdate
and episode count. The ranges must cover the collection exactly once.
Episodes airing together can share a date inside a range. A range cannot
split an airdate shared by neighboring episodes.

The model evaluation must measure false merges on distinct works as well as
recall on known pairs. Keep the sample independent of model predictions. Hold
uncalibrated predictions in the inference audit. Reuse a model result when the
input fingerprint matches. Apply an identity decision only against current
source evidence and an unchanged identity group.
Current sequel, recap, alternate-version, parent-story and fan-disc links
distinguish work identities. The same relationship types supply labelled
distinct works for evaluation.

Run `uv run python -m scripts.audit_matching_policy` to compare saved model
proposals against independently attested same-work and distinct-work pairs.
The audit reports each candidate policy, prompt and model separately. It
deduplicates by independently linked identities, keeps unlabelled pairs
visible, and reports the numerical filter separately from the model vote.
This diagnostic sample does not certify a production policy.

Use `--prepare-holdout FILE` to select reproducible examples before inference.
The inventory counts source-attested same and distinct pairs that pass the
current candidate thresholds, alongside unlabelled pairs. The manifest
deduplicates independently linked identities and excludes previously
evaluated pairs. Source replays made without a stored candidate also reserve
the corresponding pair. Standalone diagnostic requests never qualify a policy. To cover pairs
that official ID imports resolved before candidate generation, pass
`--source-pairs FILE` when preparing a manifest. The JSON array contains
only `source` and `target` UUIDs. The evaluator derives labels from the
current source graph and replays the production ranker in read-only mode.
It records both IDs to exclude those pairs from future samples. The
manifest records the candidate, label and input fingerprint for
each example using the current candidate
version, prompt, model and policy thresholds. Preparing a manifest does not
call the model or enable automatic binding.
The same manifest contains a separate set of source-confirmed distinct works
that fall below the binding score or margin threshold. These related works
test the model's tendency to confuse sequels, alternate releases and split
seasons. Evaluate them separately from candidates eligible for automatic
binding. Use `--work-family anime` or `--work-family visual-novel` to freeze a
holdout for one work family.

Run `uv run python -m scripts.review_catalogue_backfill` for a read-only
inventory of unresolved work pairs blocking metadata. With
`--max-model-calls N`, the script records shadow proposals across candidates
with comparable dates or episode counts. It uses the normal model input
fingerprint and reuses eligible runs. Applying proposals uses the separate
calibrated matching policy.

Run `uv run python -m scripts.evaluate_matching_holdout FILE` to verify a
manifest against current source labels, provider permissions and inference
inputs without calling the model. With `--max-model-calls N`, the evaluator
submits at most that many unscored cases and resumes previously completed
results from the audit records. It reports threshold and related-work cases
separately. Add `--record` to store the evaluated manifest and its metrics in
PostgreSQL. A catalogue-wide pass requires a complete holdout and qualifying
same-work and distinct-work examples in both work families. Each family must
meet the configured precision after the same release checks used by the
worker. The report retains model votes and numerical results separately.
Automatic binding requires a shared full title and consistent dates. Animation
also requires a matching episode count, compatible known formats and release
dates at most a day apart. Visual novels require the same release day. A
conflicting or ambiguous VNDB reference vetoes the bind. Neither the expected
label nor prior identity membership supplies the release checks.
A verified policy allows established multi-source works to proceed to display
when a third source lacks sufficient evidence or the current model abstains.
Single-source works remain ineligible. The worker checks the evaluation against its
model, prompt, candidate policy and thresholds. Anime with conflicting episode
coverage is held for source reconciliation. The evaluator leaves the production
policy and work identities unchanged.

Bangumi references to VNDB qualify as identity evidence only when the current
records identify one work in each direction. Multiple versions may point to
the same VNDB entry. Keep all their references and withhold new bindings when
a reference is ambiguous. A source-backed original-version relationship also
distinguishes works. Existing memberships remain available for separate review.

Candidate similarity (`minimum_score`) controls retrieval eligibility. Model
confidence (`minimum_model_confidence`) applies to the proposed bind. The
migration preserves both cutoffs at their original values. Changing either
invalidates prior qualification. Older manifests replay with their original
shared cutoff. To inspect cached votes at a different confidence floor, run
`uv run python -m scripts.evaluate_matching_holdout FILE --probe-confidence 0.95`.
A probe cannot call the model or record a pass. Use a fresh independent
holdout to qualify a policy after calibration.

Holdout preparation removes comparisons blocked by current source facts before
sampling. The manifest counts excluded candidate rows in each cohort. During a
replay, `current_conflict` indicates a binding guard and `input_changed`
indicates that the frozen evidence no longer matches.

Discovery updates a pending candidate in place when the evidence changes.
The matcher claims a run for the candidate, prompt, model and input fingerprint,
then releases the database transaction before inference. A late result retains
its usage and audit record. It may create a proposal only while the evidence
still matches the claimed input and source permissions allow AI use. Model
inputs read names, exact dates, episode counts and links from current
observations. The original candidate ranking remains available for audit, and
its stored metadata snapshots stay out of the model input.
Batch application checks the current model, prompt, source permissions, and
input fingerprint after locking the candidate. A stale proposal is closed
without deciding the candidate, so new source evidence can be evaluated.

For an established work, validate archived AI synopsis citations before
considering another model call. Generate missing localized metadata from the
current eligible sources, check the evidence again at publication, and switch
the revision pointer in the same transaction. Preserve the original title.
Each model request numbers its field candidates locally. Publication resolves
those numbers back to the original fact and observation links. Invalid JSON
or reply fields consume a validation attempt and retain reported usage. One
repair attempt is available for the same evidence, prompt and model.
Credit, release and episode details continue to come from source observations.
The public synopsis carries an AI label. Citation and source audit records live
with the revision.
MyAnimeList synopsis text stays in the source archive. AI evidence and public
synopsis reads exclude it, including when checking citations on older drafts.
When no eligible synopsis is available, the metadata harness can still publish
the work's title and supported display fields. The synopsis stays empty.

```sh
uv run python -m scripts.screen_catalogue_matches
uv run python -m scripts.screen_catalogue_matches --bangumi-only --max-model-calls 300
uv run python -m scripts.publish_catalogue_synopses --apply
uv run python -m scripts.generate_catalogue_synopses --saved-only --limit 30
```

Pass the same `--run-key` and catalogue scope to continue a backfill after a
batch or a worker restart. The run stores the original work order and the last
completed work. A retry checks already-published languages and current evidence
before using the model. Use `--until-complete` to continue automatically through
each batch and resume at the same checkpoint after a transient model outage.
Published synopses retain their original citations for audit. They stay visible
when a newer observation of the same provider record supports the same title
and cited text under the current source policy.
An identity event reuses current publications created after that event. It
generates only the languages whose titles or citations need to be refreshed.
Cached drafts can be published without a model request. The backfill can also
publish an archived synopsis if its title and cited source text are still
current. Languages that require inference retain their checkpoint during a
model outage.
Use `--parallel-locales` to generate the supported languages together for each
work. Workers claim a given metadata input once across the backfill and daily
queues. Competing jobs wait for that claim and reuse the published revision.
Advancing past a work with unresolved identity or changed evidence also
enqueues it in the durable catalogue queue. Deferred works wait for the
same publication checks as the original backfill. The queue revisits them
without purchasing another comparison or rebuilding the scanned snapshot.
Use `uv run python -m scripts.requeue_catalogue_metadata --run-id <uuid>`
to report recoverable work from earlier checkpoints. Add `--apply` to enqueue it.

A first rejected reply leaves a durable display task. The next attempt asks for
a short rewrite with stricter formatting, while keeping the same source and
publication checks. Two rejected replies exhaust generation for the same
evidence, locale, prompt and model. The catalogue leaves that display task
pending and checks it again after a day. An unchanged input reuses the rejection
record without a model request. Changed evidence, a new prompt or model, and a
valid draft can resume publication. A provider outage remains retryable. The
audit includes usage reported for rejected replies.
Cloud reply field choices are resolved to eligible source rows before
validation. A repeated field key keeps the first eligible choice. An unknown
title falls back to the source title selection, and an unknown cover is
dropped. Synopsis citations remain subject to the normal publication checks.
Japanese AI synopses must contain kana. A legacy revision that fails this
check cannot fill the Japanese publication slot or satisfy draft reuse.

Synopsis placeholders such as punctuation-only descriptions and `N/A` stay in
the source archive. The display generator and citation checks treat them as missing.
Works with other eligible metadata can still publish a profile.

Use `--work-family visual-novel` for a snapshot limited to visual novels.
An identity backed by a current VNDB work remains in this scope when Bangumi
labels its canonical record as a general game. A resumed run keeps its
original snapshot and selection options.

## Daily catalogue changes

| Trigger | Scope | Downstream work |
| --- | --- | --- |
| New source record | Each source's own cursor or update feed | Archive and map, find cross-source candidates, then generate metadata when identity is settled. |
| Active quarter | Union of the quarter listing, premiere window and continuing airing works | Refresh provider details, episodes and changed covers. Recompute identity only when matching evidence changes. |
| Work leaves the active quarter | Previous quarter membership minus works still in scope | Refresh final episode counts, dates and cover, then rerun identity and metadata with the final evidence. Keep a work that continues airing on the next refresh list. |

A daily snapshot should isolate fetch failures by provider. Each imported
work commits its new revision and `catalogue_change` event together. A quarterly
board rebuild compares the preceding quarter with the new board and enqueues
only works that left the refreshed set. The unique event key makes a repeated
import or board rebuild safe.

The daily source reconciliation checks unique original titles and current
release dates across providers. Title comparison folds case, whitespace and
full-width Latin letters and digits. Anime also requires equal episode counts.
The same scheduled task checks dated episode coverage and records verified
overlaps when providers divide a run differently.
The source scheduler also submits bounded episode refreshes for completed anime
with unresolved AniList and Bangumi comparisons and a disputed episode count.
It selects up to twelve works per provider per day and gives attempted records
a thirty-day interval before another refresh. The daily verification uses the
resulting observations through its normal identity checks.
It checks source overlap across the current identity groups before ranking
alternatives and retains the best evidence for each pair of groups. A
binding decision still rechecks current evidence and membership.
AniList dates must include the actual day in the observation's source revision. When
that evidence settles a match, the catalogue releases waiting work for another
identity check and metadata publication. Refreshed works that left a quarter
get priority within the matching and publication queues.

For a visual novel, the daily reconciliation can match Bangumi and VNDB when
their current original titles differ only in formatting. Both sources must
agree on a complete release date and a credited developer, and each must have
a unique record for that title and date. Edition markers remain part of the
title. The decision retains both observations, the shared date, and the
developer credit.

Daily quarter refreshes freeze the board's record IDs into one campaign per
provider. Each item commits its observations and progress together, and a
provider's rate limit pauses only its own campaign. The next scheduled check
can resume a campaign if its worker or broker continuation stops. A new active
quarter supersedes unfinished fetch campaigns for the previous board.
Bangumi commits work details before fetching the associated episode
collection. Episode retries resume from that checkpoint and preserve the
previous complete collection while the provider is unavailable.
AniList quarter refresh combines related follow-up pages of the same work
into one GraphQL request per page number. Each connection is still read
through its final page. A provider retry or reset header is handed directly
to campaign scheduling. After a cooldown, unattempted work in the same shard
can proceed ahead of items that previously reached the rate limit.
AniList uses a short-lived pagination checkpoint for active quarter work
and for the final refresh when work leaves that quarter.
On retry it checks the work's source revision and continues at the next page.
A changed revision starts a fresh read. The worker keeps capture references
for eligible responses and clears the checkpoint after the projected work
commits. Interrupted checkpoints expire automatically.
Daily AniList refresh can reuse complete stored cast and staff lists if the
source work version and their first pages still agree. It fetches the full
airing schedule and current work fields on each refresh. A weekly refresh
also reloads all cast and staff pages. Archived-source imports preserve
their full capture lineage by fetching all pages.

The final refresh checkpoints each source in the same transaction as its
projection. A retry resumes the remaining sources and retains confirmed
redirects or missing records for this event. The worker honors the
reported cooldown for rate limits and clears its progress when the event
advances to identity matching.
For punctuation differences in original titles, the same exact date and episode
checks still apply. This comparison also requires a matching official website
that each provider assigns to exactly one work in the same catalogue family.
The decision records both source observations and the corroborating website.
An existing AniList and MyAnimeList identity can also attach a Bangumi entry
when all three current observations agree on the normalized original title,
exact premiere date and episode count. The evidence keeps all three
observations, and writes recheck that the additional record still belongs to
the existing identity.
When AniList currently identifies the matching MyAnimeList entry, Bangumi can
share its full original title with either linked record. All three source
releases must attest the same exact premiere, media format and episode count.
The same check accepts a title attested by all three records when at least one
lists it as original and the others list it as original or official. Film
titles may differ by an explicit release label such as `劇場版`, `剧场版` or
`Movie` when all three records identify the release as a film. Installment
markers remain part of the title.
The same release evidence can use a full title with typographic differences
when the current Bangumi and AniList records credit the same director and
another contributor in a different role. The decision retains those credits.
Competing records for the title and premiere keep the match open. The identity
decision retains the explicit MyAnimeList ID and all three observations.

Candidate discovery compares the titles in each provider's current record and
tracks search coverage per provider pair. Alternative titles on one record
share a single candidate slot. Only the strongest candidate receives the gap
to its runner-up.

Every identity merge or split enqueues a display update in the same database
transaction. Each update records the identity event that triggered it. The
worker resolves the current identity again before publishing, and reuses valid
drafts when their evidence still matches.

AniList checks a fixed range ending at the newest anime ID returned by the API.
If AniList reports another page, discovery advances only when every requested ID
is already present in that response.
MyAnimeList checks through the most recent confirmed ID from its scheduled probe.
Both revisit recent IDs for entries that appeared late, including older works
newly added to a source. Each campaign can resume from its last discovery page.
The next campaign advances its starting point only after a complete import.
Bangumi's incremental windows also revisit a bounded set of older failed records
after the forward pass. Recovery keeps the forward cursor and job progress
separate. A successful projection or confirmed missing record clears its retry.

The work-change task claims due events with expiring leases. Quarter exits first
refresh provider records and available episode collections. Cast and staff
profiles follow their own sync tasks. A verified redirect preserves the
original record and lets the other providers finish. Rate limits and transient
failures defer the affected refresh using the provider's retry interval when
supplied. All events then search for cross-provider identities for the affected
work and wait when a plausible match still needs a decision.
The first slot in each display batch picks up a new work or recent merge when
one is due. The remaining slots process older work in queue order.
A scheduled display batch claims up to eighteen works. The languages of one
work can run concurrently, and each publication independently verifies its
lease and source evidence.
The backfill uses the same check. It re-resolves both sides of pending comparisons
and ignores candidates within a single identity, candidates with incompatible
source coverage, explicit distinct-work relationships and weak title matches.
Each scheduled matching batch prioritizes an incremental or quarter-exit event
in its first slot, then takes the oldest due events across all triggers.
Unresolved incremental work backs off from one to six hours. Historical work
backs off to one day. This keeps repeated discovery from starving the backfill.

An enabled policy can collect shadow proposals before it qualifies for binding.
Historical comparisons require current titles on both sides, sufficient evidence
types and comparable dates or episode counts. Each historical event can request
one new comparison per retry. Shadow proposals never change identities. Once
the evaluation passes and shadow mode ends, workers reconsider current cached
proposals against the active thresholds, even during provider downtime. It rechecks the current input,
identity groups, and user library conflicts before binding the records.
An uncertain model result keeps the comparison open for future evidence.
The display phase rechecks the identity and evidence before publishing each
locale. Full and incremental generation both require one settled identity with
at least two eligible providers. Single-source works stay available to browse.
A later merge enqueues a new display update automatically. Evidence fingerprints
let retries reuse completed model results.
Refreshes that change only ratings or popularity do not invalidate display
metadata.

Store downloaded quarter covers in MinIO by content digest. Retain the provider
URL as provenance and serve the cached object when present. Validate content
type and size before writing the object. A failed download can be retried
without refetching or discarding the source record.

## Harness and tools

The internal MCP tools `get_metadata_evidence` and `submit_metadata_draft` use
the same scope and validation as the campaign worker. Model inputs contain
eligible names, source descriptions, cover options, and display field evidence for one work. The campaign
worker records proposals as drafts. Curators inspect proposals and publish an immutable draft revision. Publication
verifies that its evidence fingerprint is still current.

```sh
uv run python -m scripts.work_metadata show ENTITY_UUID --language en
uv run python -m scripts.work_metadata publish ENTITY_UUID REVISION_ID --language en
```

Public API and MCP read the same publication. The model never receives third-party
rating or popularity values, user tags, episode records, character records, or related works. Source infobox credit text can appear as a cited work field.

[Work metadata fields and refresh coverage](work-metadata-fields.md)

## Ranking and migration

The ranking schema holds external engagement observations and derived ordering.
Catalogue listings and the weekly calendar use internal ordering. Their public
responses serialize the catalogue data and omit raw signals and derived rank.
The active broadcast board uses provider observations and rule-based selection.
When migrating, validate fresh installs, populated upgrades, replay, split
without data loss, publication rollback, and signal exclusion at every public
surface. Remove replaced storage and compatibility code after the corresponding
reader and writer switch.
