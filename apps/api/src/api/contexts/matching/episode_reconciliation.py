"""Reconcile a consistent snapshot of provider episode coverage."""

from collections import Counter
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .episode_coverage import apply_dated_release, discover_dated_releases
from .episode_sequences import apply_sequence_match, discover_sequences
from .episode_spans import apply_span_match, discover_spans


async def reconcile(
    session: AsyncSession, *, apply: bool, dated_releases_only: bool = False
) -> dict[str, Any]:
    isolation = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
    await session.execute(text(isolation if apply else f"{isolation}, READ ONLY"))
    await session.execute(text("SET LOCAL lock_timeout='5s'"))
    await session.execute(text("SET LOCAL statement_timeout='45s'"))
    releases = await discover_dated_releases(session)
    coverage, matches = ({}, []) if dated_releases_only else await discover_sequences(session)
    spans = [] if dated_releases_only else await discover_spans(session)

    dated_outcomes: Counter[str] = Counter()
    sequence_outcomes: Counter[str] = Counter()
    span_outcomes: Counter[str] = Counter()
    if apply:
        for release in releases:
            dated_outcomes[await apply_dated_release(session, release)] += 1
        for match in matches:
            sequence_outcomes[await apply_sequence_match(session, match)] += 1
        for span in spans:
            span_outcomes[await apply_span_match(session, span)] += 1

    return {
        "complete_dated_parts": coverage,
        "verified_runs": Counter(
            f"{len(match.anilist.parts)}:{len(match.bangumi.parts)}" for match in matches
        ),
        "verified_alignments": sum(len(match.overlaps) for match in matches),
        "sequence_outcomes": sequence_outcomes,
        "corroborated_release_spans": Counter(f"{len(span.parts)}:1" for span in spans),
        "release_span_outcomes": span_outcomes,
        "dated_releases": len(releases),
        "dated_release_outcomes": dated_outcomes,
    }
