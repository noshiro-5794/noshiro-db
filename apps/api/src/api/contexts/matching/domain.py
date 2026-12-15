"""Validated model proposals and automatic binding criteria."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal
from unicodedata import normalize

from pydantic import BaseModel, Field, field_validator

from api.contexts.identity.work_families import are_bindable


class MatchProposal(BaseModel):
    decision: Literal["bind", "group", "reject", "abstain"]
    confidence: Decimal = Field(ge=0, le=1, allow_inf_nan=False)
    reason: str

    @field_validator("confidence", mode="before")
    @classmethod
    def reject_boolean_confidence(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("Confidence must be numeric.")
        return value

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Reason must not be empty.")
        return value.strip()[:2000]


def structured_sides(left_id: Any, evidence: list[dict[str, Any]]) -> dict[str, Any]:
    row = next((item for item in evidence if item["evidence_type"] == "work_attributes"), None)
    if row is None or not isinstance(row.get("value"), dict):
        return {}
    value = row["value"]
    source, target = value.get("source"), value.get("target")
    if value.get("target_entity_id") and str(value["target_entity_id"]) == str(left_id):
        source, target = target, source
    return {"left": source, "right": target, "comparison": value.get("comparison")}


def bind_allowed(
    *,
    proposal: MatchProposal,
    candidate: Any,
    policy: Any,
    evidence_types: int,
    left_kind: str,
    right_kind: str,
    left_types: set[str],
    right_types: set[str],
    library_conflict: bool,
) -> bool:
    return all(
        (
            proposal.decision == "bind",
            proposal.confidence >= policy.minimum_model_confidence,
            candidate.score >= policy.minimum_score,
            candidate.runner_up_margin >= policy.minimum_margin,
            evidence_types >= policy.minimum_evidence_types,
            left_kind == right_kind,
            are_bindable(left_types, right_types),
            not candidate.hard_conflicts,
            not library_conflict,
        )
    )


def corroborated_release(left: dict[str, Any], right: dict[str, Any], work_type: str) -> bool:
    """A matching translation or franchise title alone cannot identify a release."""

    def title_keys(work: dict[str, Any]) -> set[str]:
        return {
            " ".join(normalize("NFKC", title).casefold().split())
            for title in work["names"]
            if title.strip()
        }

    if not title_keys(left) & title_keys(right):
        return False
    if not left["release_date"] or not right["release_date"]:
        return False
    try:
        delta = abs(
            (
                date.fromisoformat(left["release_date"]) - date.fromisoformat(right["release_date"])
            ).days
        )
    except ValueError:
        return False
    if work_type in {"game", "galgame"}:
        return delta == 0
    if (
        work_type != "anime"
        or not left["episode_count"]
        or left["episode_count"] != right["episode_count"]
    ):
        return False
    formats = {"ONA": "WEB", "剧场版": "MOVIE", "TV_SHORT": "TV"}
    first, second = (str(item.get("platform") or "").upper() for item in (left, right))
    if first and second and formats.get(first, first) != formats.get(second, second):
        return False
    return delta <= 1
