"""The outbox methods of the cache store (LLD 3.5, table in 8.1)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from research_mcp.platform.stores import (
    MIGRATIONS,
    CacheStore,
    Database,
    Migrator,
    OutboxRow,
)

START = datetime(2030, 1, 2, 3, 4, 5, 6, tzinfo=UTC)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    async with Database(tmp_path / "cache.db", Migrator(MIGRATIONS / "cache")) as database:
        yield database


@pytest.fixture
def store(db: Database) -> CacheStore:
    return CacheStore(db)


def _event(outbox_id: int) -> OutboxRow:
    return OutboxRow(
        outbox_id=outbox_id,
        ts=START + timedelta(seconds=outbox_id),
        kind=f"kind-{outbox_id}",
        payload={"n": outbox_id},
    )


async def _add(db: Database, *outbox_ids: int) -> None:
    async with db.write() as conn:
        for outbox_id in outbox_ids:
            row = _event(outbox_id)
            await conn.execute(
                "INSERT INTO outbox (outbox_id, ts, kind, payload_json) VALUES (?,?,?,?)",
                (row.outbox_id, row.ts.isoformat(), row.kind, f'{{"n": {outbox_id}}}'),
            )


async def test_FR_CACHE_34_1_the_oldest_events_come_first_up_to_the_limit(
    db: Database, store: CacheStore
) -> None:
    """AT-CACHE-30: inserted out of order, the two oldest come back in order, whole."""
    await _add(db, 3, 1, 2)

    assert await store.outbox_drain(2) == [_event(1), _event(2)]


async def test_FR_CACHE_34_1_reading_keeps_the_events(db: Database, store: CacheStore) -> None:
    """AT-CACHE-30: a second read returns the same events, also after a reopen."""
    await _add(db, 1, 2)
    first = await store.outbox_drain(10)
    await db.close()
    await db.open()

    assert first == [_event(1), _event(2)]
    assert await store.outbox_drain(10) == first


async def test_FR_CACHE_34_1_nothing_is_returned_when_nothing_is_asked_or_waiting(
    db: Database, store: CacheStore
) -> None:
    """AT-CACHE-30: an empty outbox and a limit of zero both give an empty list."""
    assert await store.outbox_drain(10) == []
    await _add(db, 1)

    assert await store.outbox_drain(0) == []


async def test_FR_CACHE_34_1_a_negative_limit_is_refused(db: Database, store: CacheStore) -> None:
    """AT-CACHE-30: SQLite reads a negative limit as no limit, so it must not reach it."""
    await _add(db, 1)

    with pytest.raises(ValueError, match="limit"):
        await store.outbox_drain(-1)


async def test_FR_CACHE_34_2_only_the_confirmed_events_are_deleted(
    db: Database, store: CacheStore
) -> None:
    """AT-CACHE-30: the named events are gone after a reopen and every other one stays."""
    await _add(db, 1, 2, 3, 4)

    await store.outbox_delete([3, 1, 99])
    await db.close()
    await db.open()

    assert await store.outbox_drain(10) == [_event(2), _event(4)]


async def test_FR_CACHE_34_2_confirming_nothing_deletes_nothing(
    db: Database, store: CacheStore
) -> None:
    """AT-CACHE-30: an empty confirmation leaves the outbox alone."""
    await _add(db, 1, 2)

    await store.outbox_delete([])

    assert await store.outbox_drain(10) == [_event(1), _event(2)]
