"""Reconstruct ranked candidates skipped by earlier source-ID matching."""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.contexts.matching.evaluation import work_family
from api.contexts.matching.service import (
    current_work_attributes,
    matching_payload,
    sources_allow_ai,
)
from api.db import fetch
from api.worker.candidates import POLICY_VERSION, ProviderCandidateService, candidate_evidence


class SourcePair(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    source: UUID
    target: UUID

    @property
    def id(self) -> UUID:
        left, right = sorted((self.source, self.target))
        return uuid5(NAMESPACE_URL, f"noshiro:source-replay:{left}:{right}")


@dataclass(frozen=True)
class RankedPair:
    id: UUID
    left_entity_id: UUID
    right_entity_id: UUID
    left_type: str
    right_type: str
    score: Decimal
    runner_up_margin: Decimal
    policy_version: str = POLICY_VERSION
    hard_conflicts: list[dict[str, Any]] = field(default_factory=list)


async def replay(
    session: AsyncSession, pair: SourcePair
) -> tuple[RankedPair, dict[str, Any], int] | None:
    rows = await fetch(
        session,
        """
        SELECT DISTINCT e.entity_id,w.work_type,p.slug AS provider,n.slug AS namespace
        FROM entity_representation e JOIN work w ON w.entity_id=e.entity_id
        JOIN provider_record r ON r.id=e.provider_record_id AND r.status='active'
        JOIN provider_namespace n ON n.id=r.namespace_id
        JOIN provider p ON p.id=n.provider_id AND p.is_enabled AND p.ai_usage_policy='allowed'
        WHERE e.entity_id=ANY(:ids) AND e.is_active
        """,
        {"ids": [pair.source, pair.target]},
    )
    by_id = {row.entity_id: row for row in rows}
    if len(rows) != 2 or len(by_id) != 2:
        return None
    source, target = by_id[pair.source], by_id[pair.target]
    family = work_family(source.work_type, target.work_type)
    if not family or source.provider == target.provider:
        return None
    types = ("anime",) if family == "anime" else ("game", "galgame")
    service = ProviderCandidateService(session)
    results = await service.generate_candidates(
        source_provider=source.provider,
        source_namespace=source.namespace,
        target_provider=target.provider,
        target_namespace=target.namespace,
        source_work_types=types,
        target_work_types=types,
        source_entity_ids=(pair.source,),
        create=False,
        skip_processed=False,
    )
    match = next(
        (row for row in results["pairs"] if row["target_entity"] == str(pair.target)), None
    )
    if not match or match["hard_conflicts"]:
        return None
    left, right = sorted((pair.source, pair.target))
    candidate = RankedPair(
        pair.id,
        left,
        right,
        by_id[left].work_type,
        by_id[right].work_type,
        Decimal(f"{match['similarity']:.4f}"),
        Decimal(f"{match['margin']:.4f}"),
    )
    if not await sources_allow_ai(session, candidate):
        return None
    a, b = str(pair.source), str(pair.target)
    attributes = await current_work_attributes(session, [a, b])
    comparison, _ = service._compare(source=attributes[a], target=attributes[b])
    evidence = candidate_evidence(
        source_entity_id=a,
        target_entity_id=b,
        source_attributes=attributes[a],
        target_attributes=attributes[b],
        source_text=match["source_text"],
        target_text=match["target_text"],
        similarity=match["similarity"],
        provider_pair=f"{source.provider}:{target.provider}",
        comparison=comparison,
    )
    payload, count = matching_payload(
        candidate,
        attributes,
        [
            {"evidence_type": kind, "value": value, "weight": str(weight)}
            for kind, value, weight in evidence
        ],
    )
    return candidate, payload, count
