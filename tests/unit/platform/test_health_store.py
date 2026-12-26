"""The schedule and source health methods of the state store (LLD 3.5)."""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from research_mcp.platform.stores import (
    MIGRATIONS,
    Database,
    Migrator,
    ScheduleTimes,
    SourceHealth,
    StateStore,
)

START = datetime(2030, 1, 2, 3, 4, 5, 6, tzinfo=UTC)
LATER = START + timedelta(hours=1)
# Every field differs from its default, so a column that is dropped or swapped shows.
FULL = SourceHealth(
    source="arxiv",
    state="rate_limited",
    updated_at=START,
    reason="429 from the source",
    fix_hint="wait for the reset",
    last_probe_at=START + timedelta(seconds=1),
    last_probe_ok=False,
    consecutive_failures=2,
    rate_limited_until=START + timedelta(seconds=2),
    budget_reset_at=START + timedelta(seconds=3),
    quota_remaining="7",
    quota_reset="60",
    quota_used=17,
    baseline_p95_ms=850,
    calls_today=41,
    api_version_seen="2030-01",
    enabled=False,
)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    async with Database(tmp_path / "state.db", Migrator(MIGRATIONS / "state")) as database:
        yield database


@pytest.fixture
def store(db: Database) -> StateStore:
    return StateStore(db)


async def test_FR_PLAT_01_1_new_times_replace_the_earlier_ones(db: Database) -> None:
    """AT-PLAT-53: the latest saved times of each job come back, also after a reopen."""
    store = StateStore(db)
    await store.schedule_set("backup", START, LATER)
    await store.schedule_set("digest", START, START)
    zoned = LATER.astimezone(timezone(timedelta(hours=5)))
    await store.schedule_set("backup", zoned, LATER + timedelta(days=1))
    await db.close()
    await db.open()

    assert await store.schedule_get("backup") == ScheduleTimes(LATER, LATER + timedelta(days=1))
    assert await store.schedule_get("digest") == ScheduleTimes(START, START)


async def test_FR_PLAT_01_1_a_job_that_has_not_run_has_no_last_run(store: StateStore) -> None:
    """AT-PLAT-53: a missing last run replaces an earlier one rather than keeping it."""
    await store.schedule_set("backup", START, LATER)
    await store.schedule_set("backup", None, START)

    assert await store.schedule_get("backup") == ScheduleTimes(None, START)


@pytest.mark.parametrize("position", [0, 1])
async def test_FR_PLAT_01_1_a_time_without_a_zone_is_refused(
    store: StateStore, position: int
) -> None:
    """AT-PLAT-53: a refused save leaves the earlier times."""
    await store.schedule_set("backup", START, LATER)
    times = [LATER, LATER]
    times[position] = LATER.replace(tzinfo=None)

    with pytest.raises(ValueError, match="time zone"):
        await store.schedule_set("backup", *times)

    assert await store.schedule_get("backup") == ScheduleTimes(START, LATER)


async def test_FR_PLAT_01_2_job_with_no_saved_times_is_none(store: StateStore) -> None:
    """AT-PLAT-53: another job's times are not returned."""
    await store.schedule_set("backup", START, LATER)

    assert await store.schedule_get("digest") is None


async def test_FR_HLTH_10_1_new_health_replaces_the_earlier_one(db: Database) -> None:
    """AT-PLAT-53: every field of the latest health comes back, also after a reopen."""
    store = StateStore(db)
    await store.source_health_put(FULL)
    assert await store.source_health_get("arxiv") == FULL

    # The optional fields are cleared, not carried over from the earlier row.
    recovered = SourceHealth("arxiv", "ok", LATER)
    await store.source_health_put(recovered)
    await db.close()
    await db.open()

    assert await store.source_health_get("arxiv") == recovered
    assert await store.source_health_list() == [recovered]


async def test_FR_HLTH_10_1_a_time_without_a_zone_is_refused(store: StateStore) -> None:
    """AT-PLAT-53: a refused save leaves the earlier health."""
    await store.source_health_put(FULL)

    with pytest.raises(ValueError, match="time zone"):
        await store.source_health_put(replace(FULL, budget_reset_at=START.replace(tzinfo=None)))

    assert await store.source_health_get("arxiv") == FULL


async def test_FR_HLTH_10_2_source_with_no_saved_health_is_none(store: StateStore) -> None:
    """AT-PLAT-53: another source's health is not returned."""
    await store.source_health_put(FULL)

    assert await store.source_health_get("openalex") is None


async def test_FR_HLTH_11_1_list_returns_every_source(store: StateStore) -> None:
    """AT-PLAT-53: nothing saved gives an empty list; otherwise every row, by source name."""
    assert await store.source_health_list() == []
    other = SourceHealth("openalex", "ok", LATER, last_probe_ok=True)
    third = SourceHealth("brave", "disabled", START, enabled=False)

    for row in (other, FULL, third):
        await store.source_health_put(row)

    assert await store.source_health_list() == [FULL, third, other]
