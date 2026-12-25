"""The job and call methods of the state store (LLD 3.5)."""

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from research_mcp.core.models import CallRecord
from research_mcp.platform.stores import (
    MIGRATIONS,
    Database,
    Job,
    JobNotFoundError,
    Migrator,
    StateStore,
)

START = datetime(2030, 1, 2, 3, 4, 5, 6, tzinfo=UTC)
JOB = Job(
    job_id="job-1",
    kind="crawl_site",
    state="running",
    params={"site": "docs", "pages": [1, 2], "deep": True, "note": None},
    progress=0.25,
    cursor="page-2",
    result={"fetched": 3},
    error_code="upstream_timeout",
    created_at=START,
    updated_at=START + timedelta(seconds=1),
)
OTHER = Job("job-2", "embed", "pending", {}, START - timedelta(days=1), START)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    async with Database(tmp_path / "state.db", Migrator(MIGRATIONS / "state")) as database:
        yield database


@pytest.fixture
def store(db: Database) -> StateStore:
    return StateStore(db)


def sql(db: Database, statement: str) -> list[tuple[object, ...]]:
    """Run one statement on a separate connection, as an outside observer."""
    with closing(sqlite3.connect(db.path)) as conn, conn:
        return conn.execute(statement).fetchall()


def call(source: str, ts: datetime = START) -> CallRecord:
    return CallRecord(
        ts=ts,
        source=source,
        op="search",
        status=429,
        error_code="rate_limited",
        latency_ms=12,
        bytes=345,
        rl_remaining="0",
        rl_reset="60",
        cred_expires_at="2031-01-01",
        correlation_id="abc",
        attempt=2,
    )


def written(db: Database) -> list[object]:
    return [row[0] for row in sql(db, "SELECT source FROM calls ORDER BY rowid")]


async def test_FR_PLAT_06_1_saved_job_is_returned_unchanged(db: Database) -> None:
    """AT-PLAT-74: a saved job comes back equal, also after the database is reopened."""
    zoned = replace(JOB, created_at=START.astimezone(timezone(timedelta(hours=5))))
    await StateStore(db).job_insert(zoned)
    await StateStore(db).job_insert(OTHER)
    await db.close()
    await db.open()

    assert await StateStore(db).job_get("job-1") == zoned
    assert await StateStore(db).job_get("job-2") == OTHER


async def test_FR_PLAT_06_2_unknown_job_is_none(store: StateStore) -> None:
    """AT-PLAT-74: asking for an ID that no job has returns nothing."""
    await store.job_insert(JOB)

    assert await store.job_get("job-9") is None


async def test_FR_PLAT_06_3_update_keeps_the_other_fields(store: StateStore) -> None:
    """AT-PLAT-74: only the named fields of the named job change."""
    await store.job_insert(JOB)
    await store.job_insert(OTHER)
    later = START + timedelta(minutes=1)

    await store.job_update("job-1", state="succeeded", progress=1.0, updated_at=later)

    changed = replace(JOB, state="succeeded", progress=1.0, updated_at=later)
    assert await store.job_get("job-1") == changed
    assert await store.job_get("job-2") == OTHER

    await store.job_update("job-1", cursor=None, result=None, error_code=None)

    cleared = replace(changed, cursor=None, result=None, error_code=None)
    assert await store.job_get("job-1") == cleared


@pytest.mark.parametrize("fields", [{"state": "failed"}, {}])
async def test_FR_PLAT_06_4_update_of_unknown_job_names_it(
    store: StateStore, fields: dict[str, object]
) -> None:
    """AT-PLAT-74: changing a job that does not exist fails and creates nothing."""
    await store.job_insert(JOB)

    with pytest.raises(JobNotFoundError, match="job-9"):
        await store.job_update("job-9", **fields)

    assert await store.job_list() == [JOB]


async def test_FR_PLAT_06_4_job_id_cannot_be_changed(store: StateStore) -> None:
    """AT-PLAT-74: an update cannot move a job to another ID."""
    await store.job_insert(JOB)

    with pytest.raises(TypeError):
        await store.job_update("job-1", **{"job_id": "job-3"})

    assert await store.job_list() == [JOB]


async def test_FR_PLAT_06_5_lists_all_jobs_or_one_state(store: StateStore) -> None:
    """AT-PLAT-74: the list holds every job, or only those in the asked state, oldest first."""
    third = replace(JOB, job_id="job-0", created_at=START + timedelta(days=1))
    for job in (third, JOB, OTHER):
        await store.job_insert(job)

    assert await store.job_list() == [OTHER, JOB, third]
    assert await store.job_list("running") == [JOB, third]
    assert await store.job_list("pending") == [OTHER]
    assert await store.job_list("cancelled") == []


async def test_FR_HLTH_01_1_flush_writes_every_waiting_call_once(
    db: Database, store: StateStore
) -> None:
    """AT-PLAT-39: recorded calls are buffered, then written in full by one flush."""
    store.record_call(call("arxiv", START.astimezone(timezone(timedelta(hours=-4)))))
    store.record_call(call("crossref"))
    store.record_call(call("core"))
    assert written(db) == []

    await asyncio.gather(store.flush(), store.flush())

    rest = ("search", 429, "rate_limited", 12, 345, "0", "60", "2031-01-01", "abc", 2)
    stamp = "2030-01-02T03:04:05.000006+00:00"
    assert sql(db, "SELECT * FROM calls ORDER BY rowid") == [
        (stamp, "arxiv", *rest),
        (stamp, "crossref", *rest),
        (stamp, "core", *rest),
    ]
    await store.flush()
    assert written(db) == ["arxiv", "crossref", "core"]


async def test_FR_HLTH_01_1_call_recorded_during_a_flush_is_not_lost(
    db: Database, store: StateStore
) -> None:
    """AT-PLAT-39: a call that arrives while a flush is waiting reaches the table."""
    store.record_call(call("first"))
    async with db.write():
        flushing = asyncio.create_task(store.flush())
        await asyncio.sleep(0.05)
        store.record_call(call("second"))
    await flushing
    await store.flush()

    assert written(db) == ["first", "second"]


async def test_FR_HLTH_01_2_failed_flush_keeps_the_calls(db: Database, store: StateStore) -> None:
    """AT-PLAT-39: after a failed write every waiting call is written by the next flush."""
    sql(
        db,
        "CREATE TRIGGER refuse BEFORE INSERT ON calls WHEN new.source = 'b' "
        "BEGIN SELECT RAISE(ABORT, 'refused'); END",
    )
    store.record_call(call("a"))
    store.record_call(call("b"))

    with pytest.raises(sqlite3.IntegrityError, match="refused"):
        await store.flush()
    assert written(db) == []

    store.record_call(call("c"))
    sql(db, "DROP TRIGGER refuse")
    await store.flush()

    assert written(db) == ["a", "b", "c"]


async def test_FR_HLTH_01_1_time_without_a_zone_is_refused(db: Database, store: StateStore) -> None:
    """AT-PLAT-39: a time with no zone is refused at once and does not block later flushes."""
    with pytest.raises(ValueError, match="time zone"):
        store.record_call(call("naive", START.replace(tzinfo=None)))
    store.record_call(call("aware"))
    await store.flush()

    assert written(db) == ["aware"]
