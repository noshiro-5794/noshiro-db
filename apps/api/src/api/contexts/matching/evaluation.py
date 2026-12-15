"""Identify the exact model and policy configuration covered by a validation run."""

from typing import Any, Literal

from api.config import settings
from api.contexts.matching.distinct_works import DISTINCT_RELATIONS
from api.contexts.matching.prompt import PROMPT_VERSION
from api.shared.inference import payload_hash

PROTOCOL = "catalogue-matching-holdout-v3"
type WorkFamily = Literal["anime", "visual-novel"]
WORK_FAMILIES: tuple[WorkFamily, ...] = ("anime", "visual-novel")


def work_family(left: str, right: str) -> WorkFamily | None:
    types = {left, right}
    if types == {"anime"}:
        return "anime"
    if types <= {"galgame", "game"}:
        return "visual-novel"
    return None


def policy_fingerprint(policy: Any) -> str:
    return payload_hash(
        {
            "protocol": PROTOCOL,
            "model": settings.ai_model,
            "prompt": PROMPT_VERSION,
            "candidate_policy": policy.policy_version,
            "minimum_score": str(policy.minimum_score),
            "minimum_model_confidence": str(policy.minimum_model_confidence),
            "minimum_margin": str(policy.minimum_margin),
            "minimum_evidence_types": policy.minimum_evidence_types,
            "required_precision": str(policy.required_evaluation_precision),
            "distinct_relations": sorted(DISTINCT_RELATIONS),
        }
    )
