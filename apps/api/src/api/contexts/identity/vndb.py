"""Reconcile explicit Bangumi-to-VNDB identifiers through auditable decisions."""

import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.index import resolution
from api.contexts.matching.distinct_works import explicitly_distinct
from api.db import fetch

POLICY = "official-cross-id-v1"


def _reference_query(condition: str) -> str:
    # Filter by predicate and identifiers before joining the observation history.
    return f"""
    SELECT DISTINCT f.entity_id, current.observation_id, f.value #>> '{{}}' AS vndb_id
    FROM (
        SELECT id,entity_id,value FROM fact
        WHERE predicate_id=(SELECT id FROM predicate WHERE slug='external-id-vndb')
          AND status<>'rejected' AND NOT is_machine_generated AND ({condition})
        OFFSET 0
    ) f
    JOIN fact_evidence ev ON ev.fact_id=f.id
    JOIN provider_current_observation current ON current.observation_id=ev.observation_id
    JOIN provider_record r ON r.id=current.provider_record_id AND r.status='active'
    JOIN entity_representation rep ON rep.provider_record_id=r.id AND rep.entity_id=f.entity_id
      AND rep.is_active
    JOIN provider_namespace n ON n.id=r.namespace_id AND n.slug='subject'
    JOIN provider src ON src.id=n.provider_id AND src.slug='bangumi'
    WHERE current.schema_name='index.work'
"""


CURRENT_REFERENCES = _reference_query("true")
_REFERENCES_BY_ID = _reference_query("value=CAST(:value AS jsonb)")
_REFERENCES_BY_PAIR = _reference_query("entity_id=:source OR value=CAST(:value AS jsonb)")


async def reconcile(session: AsyncSession, entity_id: Any, vndb_id: str) -> Any:
    rows = await fetch(
        session,
        _REFERENCES_BY_ID,
        {"value": json.dumps(vndb_id.lower())},
    )
    if len(rows) == 1:
        row = rows[0]
        await bind_pair(session, row.entity_id, entity_id, row.observation_id, vndb_id.lower())
    return await resolution.resolve(session, entity_id)


async def unique_reference(
    session: AsyncSession, bangumi_id: Any, vndb_id: Any, observation_id: Any, external_id: str
) -> bool:
    """Require a single current reference and disjoint provider coverage."""
    references = await fetch(
        session,
        _REFERENCES_BY_PAIR,
        {"source": bangumi_id, "value": json.dumps(external_id)},
    )
    if len(references) != 1 or tuple(references[0]) != (bangumi_id, observation_id, external_id):
        return False
    left = await resolution.cluster_ids(session, bangumi_id)
    right = await resolution.cluster_ids(session, vndb_id)
    if left & right or await explicitly_distinct(session, left=left, right=right):
        return False
    conflicts = await fetch(
        session,
        """
        SELECT 1 FROM entity_representation rep
        JOIN provider_record r ON r.id=rep.provider_record_id AND r.status='active'
        JOIN provider_namespace n ON n.id=r.namespace_id
        WHERE rep.is_active AND rep.entity_id=ANY(:members)
        GROUP BY n.provider_id HAVING count(DISTINCT r.id)>1 LIMIT 1
        """,
        {"members": list(left | right)},
    )
    return not conflicts


async def bind_pair(
    session: AsyncSession, bangumi_id: Any, vndb_id: Any, observation_id: Any, external_id: str
) -> None:
    bangumi_root = await resolution.resolve(session, bangumi_id)
    vndb_root = await resolution.resolve(session, vndb_id)
    if bangumi_root == vndb_root:
        return
    entities = await fetch(
        session,
        "SELECT e.id, e.kind, w.work_type FROM entity e LEFT JOIN work w ON w.entity_id=e.id"
        " WHERE e.id=ANY(:ids) ORDER BY e.id FOR UPDATE OF e",
        {"ids": [bangumi_root, vndb_root]},
    )
    by_id = {row.id: row for row in entities}
    left, right = by_id[bangumi_root], by_id[vndb_root]
    compatible = (
        left.kind == right.kind == "work"
        and left.work_type in {"galgame", "game"}
        and right.work_type == "galgame"
    )
    if compatible and not await unique_reference(
        session, bangumi_id, vndb_id, observation_id, external_id
    ):
        return
    a, b = sorted((bangumi_root, vndb_root), key=str)
    candidate = (
        await fetch(
            session,
            """
        INSERT INTO match_candidate
          (id, left_entity_id, right_entity_id, score, runner_up_margin, policy_version,
           status, hard_conflicts, created_at, updated_at)
        VALUES (gen_random_uuid(), :a, :b, 1, 1, :policy, 'pending',
                CAST(:conflicts AS jsonb), now(), now())
        ON CONFLICT (left_entity_id, right_entity_id, policy_version)
        DO UPDATE SET policy_version=EXCLUDED.policy_version RETURNING id, status
        """,
            {
                "a": a,
                "b": b,
                "policy": POLICY,
                "conflicts": json.dumps([] if compatible else ["entity_type"]),
            },
        )
    )[0]
    await fetch(
        session,
        """
        INSERT INTO match_evidence
          (candidate_id, evidence_type, observation_id, value, weight, created_at, updated_at)
        VALUES (:candidate, 'official_external_id', :observation, CAST(:value AS jsonb),
                1, now(), now()) ON CONFLICT DO NOTHING RETURNING id
        """,
        {
            "candidate": candidate.id,
            "observation": observation_id,
            "value": json.dumps({"provider": "vndb", "external_id": external_id}),
        },
    )
    if candidate.status != "pending":
        return
    if not compatible:
        await resolution.decide(
            session,
            candidate_id=candidate.id,
            outcome="abstain",
            decided_by="official_external_id",
            reason="Official identifier conflicts with canonical entity types.",
        )
        return
    try:
        await resolution.decide(
            session,
            candidate_id=candidate.id,
            outcome="bind",
            decided_by="official_external_id",
            reason=f"Bangumi explicitly references VNDB {external_id}.",
        )
    except resolution.ResolutionError as error:
        await resolution.decide(
            session,
            candidate_id=candidate.id,
            outcome="abstain",
            decided_by="official_external_id",
            reason=f"Verified identifier could not be bound safely: {error}",
        )


VNDB_ID = re.compile(r"^v[1-9][0-9]*$", re.IGNORECASE)


def extract_ids(
    value: Any, *, pointer: str = "", vndb_context: bool = False
) -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        local_context = vndb_context or any(
            "vndb" in str(value.get(key, "")).lower() for key in ("key", "label", "name")
        )
        for key, child in value.items():
            escaped = str(key).replace("~", "~0").replace("/", "~1")
            yield from extract_ids(
                child,
                pointer=f"{pointer}/{escaped}",
                vndb_context=local_context or "vndb" in str(key).lower(),
            )
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from extract_ids(child, pointer=f"{pointer}/{index}", vndb_context=vndb_context)
    elif isinstance(value, str):
        text = value.strip()
        if vndb_context and VNDB_ID.fullmatch(text):
            yield text.lower(), pointer or "/"
        elif text.startswith(("http://", "https://")):
            try:
                parsed = urlparse(text)
            except ValueError:
                return
            if parsed.hostname not in {"vndb.org", "www.vndb.org"}:
                return
            candidate = parsed.path.strip("/").split("/", 1)[0]
            if VNDB_ID.fullmatch(candidate):
                yield candidate.lower(), pointer or "/"


async def observe_bangumi(
    session: AsyncSession, entity_id: Any, observation_id: Any, payload: dict[str, Any]
) -> Any:
    from api.contexts.ingestion.facts import record_fact

    references = sorted(set(extract_ids(payload)))
    for external_id, pointer in references:
        await record_fact(
            session,
            entity_id=entity_id,
            observation_id=observation_id,
            slug="external-id-vndb",
            name="VNDB identifier",
            value=external_id,
            value_type="string",
            json_pointer=pointer,
        )
    identifiers = {value for value, _ in references}
    if len(identifiers) == 1:
        (external_id,) = identifiers
        matches = await fetch(
            session,
            """
            SELECT r.entity_id FROM entity_representation AS r
            JOIN provider_record AS p ON p.id=r.provider_record_id
            JOIN provider_namespace AS ns ON ns.id=p.namespace_id
            JOIN provider AS source ON source.id=ns.provider_id
            WHERE source.slug='vndb' AND ns.slug='vn' AND p.external_id=:id
              AND p.status='active' AND r.is_active LIMIT 2
            """,
            {"id": external_id},
        )
        if len(matches) == 1:
            await bind_pair(session, entity_id, matches[0].entity_id, observation_id, external_id)
    return await resolution.resolve(session, entity_id)


async def compatible_references(session: AsyncSession, left: UUID, right: UUID) -> bool:
    """Veto a conflicting or non-unique cross-reference, never infer a bind from one."""
    providers = await fetch(
        session,
        """
        SELECT DISTINCT e.entity_id,p.slug,r.external_id
        FROM entity_representation e JOIN provider_record r ON r.id=e.provider_record_id
        JOIN provider_namespace n ON n.id=r.namespace_id JOIN provider p ON p.id=n.provider_id
        WHERE e.entity_id=ANY(:ids) AND e.is_active AND r.status='active'
          AND (p.slug,n.slug) IN (('vndb','vn'),('bangumi','subject'))
    """,
        {"ids": [left, right]},
    )
    records = {row.slug: row for row in providers}
    if len(providers) != 2 or records.keys() != {"vndb", "bangumi"}:
        return False
    bangumi = records["bangumi"].entity_id
    external = records["vndb"].external_id
    if records["vndb"].entity_id == bangumi:
        return False
    links = await fetch(
        session,
        _REFERENCES_BY_PAIR,
        {"source": bangumi, "value": json.dumps(external)},
    )
    return not links or (
        len(links) == 1 and links[0].entity_id == bangumi and links[0].vndb_id == external
    )
