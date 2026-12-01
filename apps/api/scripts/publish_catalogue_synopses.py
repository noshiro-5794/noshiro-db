"""Revalidate and publish archived synopsis drafts, prioritizing saved works."""

import argparse
import asyncio
import json
from collections import Counter

from api.contexts.presentation.synopsis_publication import pending, revalidate
from api.worker.session import session_scope


async def run(*, limit: int, apply: bool) -> None:
    async with session_scope() as session:
        drafts = await pending(session, limit=limit)
    print(json.dumps({"status": "running", "selected": len(drafts), "apply": apply}), flush=True)
    outcomes: Counter[str] = Counter()
    for position, row in enumerate(drafts, start=1):
        async with session_scope() as session:
            outcome = await revalidate(
                session,
                entity_id=row.entity_id,
                language=row.language,
                revision_id=row.id,
                apply=apply,
            )
        outcomes[outcome] += 1
        if position % 100 == 0:
            print(json.dumps({"status": "running", "checked": position, **outcomes}), flush=True)
    print(json.dumps({"status": "complete", "checked": len(drafts), **outcomes}), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=15_600)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    asyncio.run(run(limit=args.limit, apply=args.apply))


if __name__ == "__main__":
    main()
