"""Reconcile differently partitioned anime runs using dated episode coverage."""

import argparse
import asyncio
import json

from api.contexts.matching.episode_reconciliation import reconcile
from api.worker.session import session_scope


async def run(*, apply: bool, dated_releases_only: bool = False) -> None:
    async with session_scope() as session:
        report = await reconcile(session, apply=apply, dated_releases_only=dated_releases_only)
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dated-releases-only", action="store_true")
    options = parser.parse_args()
    asyncio.run(run(apply=options.apply, dated_releases_only=options.dated_releases_only))
