"""Reconcile differently partitioned anime runs using dated episode coverage."""

import argparse
import asyncio
import json
from collections import Counter

from sqlalchemy import text

from api.contexts.matching.episode_coverage import apply_dated_release, discover_dated_releases
from api.contexts.matching.episode_sequences import apply_sequence_match, discover_sequences
from api.contexts.matching.episode_spans import apply_span_match, discover_spans
from api.worker.session import session_scope


async def run(*, apply: bool, dated_releases_only: bool = False) -> None:
    dated_outcomes: Counter[str] = Counter()
    sequence_outcomes: Counter[str] = Counter()
    span_outcomes: Counter[str] = Counter()
    async with session_scope() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        if not apply:
            await session.execute(text("SET TRANSACTION READ ONLY"))
        await session.execute(text("SET LOCAL lock_timeout='5s'"))
        await session.execute(text("SET LOCAL statement_timeout='45s'"))
        releases = await discover_dated_releases(session)
        coverage, matches = ({}, []) if dated_releases_only else await discover_sequences(session)
        spans = [] if dated_releases_only else await discover_spans(session)
        if apply:
            for release in releases:
                dated_outcomes[await apply_dated_release(session, release)] += 1
            for match in matches:
                sequence_outcomes[await apply_sequence_match(session, match)] += 1
            for span in spans:
                span_outcomes[await apply_span_match(session, span)] += 1
    shapes = Counter(f"{len(match.anilist.parts)}:{len(match.bangumi.parts)}" for match in matches)
    print(
        json.dumps(
            {
                "complete_dated_parts": coverage,
                "verified_runs": shapes,
                "verified_alignments": sum(len(match.overlaps) for match in matches),
                "sequence_outcomes": sequence_outcomes,
                "corroborated_release_spans": Counter(f"{len(span.parts)}:1" for span in spans),
                "release_span_outcomes": span_outcomes,
                "dated_releases": len(releases),
                "dated_release_outcomes": dated_outcomes,
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dated-releases-only", action="store_true")
    options = parser.parse_args()
    asyncio.run(run(apply=options.apply, dated_releases_only=options.dated_releases_only))
