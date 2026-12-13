"""Load the trusted local T17 fixture without overwriting existing availability."""

import asyncio

from app.db.session import dispose_engine, get_sessionmaker
from app.services.scheduling import import_slots


async def main() -> None:
    try:
        async with get_sessionmaker()() as session, session.begin():
            await import_slots(session)
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
