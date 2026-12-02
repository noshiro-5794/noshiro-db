"""Reconcile source identities, then publish display metadata for resolved works."""

import argparse
import asyncio
import json
from collections import Counter
from typing import Any

from api.contexts.matching.catalogue_reconciliation import apply_match, discover
from api.contexts.presentation.catalogue_refresh import refresh_work, selected_works
from api.worker.session import session_scope
from scripts.reconcile_episode_partitions import run as reconcile_partitions


def report(phase: str, **values: Any) -> None:
    print(json.dumps({"phase": phase, **values}), flush=True)


async def process(*, saved_only: bool, apply: bool) -> None:
    async with session_scope() as session:
        pairs = await discover(session, saved_only=saved_only)
    report("matching", candidates=len(pairs), apply=apply)
    if not apply:
        return
    matches: Counter[str] = Counter()
    for index, pair in enumerate(pairs, start=1):
        async with session_scope() as session:
            outcome = await apply_match(session, pair)
        matches[outcome] += 1
        if index % 50 == 0:
            report("matching", checked=index, results=matches)
    report("matching", checked=len(pairs), results=matches, finished=True)

    if not saved_only:
        report("episode_partitions", status="running")
        await reconcile_partitions(apply=True)

    async with session_scope() as session:
        works = await selected_works(session, saved_only=saved_only)
    report("display", works=len(works))
    count = 0
    for index, entity_id in enumerate(works, start=1):
        async with session_scope() as session:
            count += await refresh_work(session, entity_id)
        if index % 100 == 0:
            report("display", checked=index, publications=count)
    report("display", checked=len(works), publications=count, finished=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--saved-only", action="store_true")
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args()
    asyncio.run(process(saved_only=arguments.saved_only, apply=arguments.apply))


if __name__ == "__main__":
    main()
