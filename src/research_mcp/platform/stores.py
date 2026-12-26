"""SQLite databases and their numbered migrations (LLD 3.5)."""

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Self

import aiosqlite

from research_mcp.core.models import CallRecord, JsonValue

MIGRATIONS = Path(__file__).parent / "migrations"
MIN_SQLITE = (3, 37, 0)
READERS = 2
_SCRIPT_NAME = re.compile(r"(\d{4})_.*\.sql")
_log = logging.getLogger(__name__)


class MigrationError(RuntimeError):
    """A database cannot be opened or brought up to the schema the code expects."""


async def _user_version(conn: aiosqlite.Connection) -> int:
    async with conn.execute("PRAGMA user_version") as cursor:
        row = await cursor.fetchone()
    return int(row[0]) if row else 0


def _statements(script: str) -> list[str]:
    """Split a script into statements, keeping trigger bodies and quoted semicolons whole."""
    *pieces, tail = script.split(";")
    statements: list[str] = []
    buffer = ""
    for piece in pieces:
        buffer += piece + ";"
        if sqlite3.complete_statement(buffer):
            statements.append(buffer)
            buffer = ""
    rest = buffer + tail  # a last statement may lack its semicolon
    return [*statements, rest] if rest.strip() else statements


@dataclass(frozen=True)
class Migrator:
    """Applies the ``NNNN_*.sql`` scripts of one directory in number order."""

    directory: Path

    def _scripts(self) -> list[tuple[int, Path]]:
        scripts = sorted(
            (int(match[1]), path)
            for path in self.directory.glob("*.sql")
            if (match := _SCRIPT_NAME.fullmatch(path.name))
        )
        if len(scripts) != len({number for number, _ in scripts}):
            raise MigrationError(f"two migrations share a number in {self.directory}")
        return scripts

    async def check_version(self, conn: aiosqlite.Connection) -> None:
        """Refuse a database written by newer code, before anything changes it."""
        newest = max((number for number, _ in self._scripts()), default=0)
        # sdd: FR-PLAT-56.3
        if (found := await _user_version(conn)) > newest:
            raise MigrationError(
                f"database is at version {found} but the newest migration is version {newest}"
            )

    async def apply(self, conn: aiosqlite.Connection) -> None:
        """Run each missing script in its own transaction, on an autocommit connection."""
        # Off, or a table rebuild would delete the rows that point to the table. The pragma does
        # nothing inside a transaction, so it is set here.
        # sdd: FR-PLAT-56.1
        await conn.execute("PRAGMA foreign_keys = OFF")
        try:
            for number, path in self._scripts():
                if number <= await _user_version(conn):
                    continue
                try:
                    await conn.execute("BEGIN IMMEDIATE")
                    # Another process may have applied it while this one waited for the lock.
                    if number > await _user_version(conn):
                        for statement in _statements(path.read_text(encoding="utf-8")):
                            await conn.execute(statement)
                        await self._check_foreign_keys(conn)
                        await conn.execute(f"PRAGMA user_version = {number}")
                    await conn.execute("COMMIT")
                except BaseException as error:
                    # sdd: FR-PLAT-56.2
                    await conn.rollback()
                    if not isinstance(error, Exception):
                        raise
                    raise MigrationError(f"migration {path.name} failed: {error}") from error
        finally:
            await conn.execute("PRAGMA foreign_keys = ON")

    async def _check_foreign_keys(self, conn: aiosqlite.Connection) -> None:
        # sdd: FR-PLAT-56.2
        async with conn.execute("PRAGMA foreign_key_check") as cursor:
            broken = sorted({str(row[0]) async for row in cursor})
        if broken:
            raise MigrationError(f"broken foreign keys in table {', '.join(broken)}")


class Database:
    """One writing connection, serialized by a lock, and a small pool for reading."""

    def __init__(self, path: Path, migrator: Migrator) -> None:
        self.path = path
        self.migrator = migrator
        self._lock = asyncio.Lock()
        self._writer: aiosqlite.Connection | None = None
        self._readers: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue()
        self._connections: list[aiosqlite.Connection] = []

    async def open(self) -> None:
        """Migrate the database and open its connections."""
        # Checked before the lock too, so that open() inside write() fails and does not hang.
        self._refuse_if_open()
        async with self._lock:
            # Another open() may have finished while this one waited.
            self._refuse_if_open()
            # sdd: FR-PLAT-56.4
            if sqlite3.sqlite_version_info < MIN_SQLITE:
                found = ".".join(map(str, sqlite3.sqlite_version_info))
                raise MigrationError(f"SQLite 3.37.0 or newer is required, found {found}")
            try:
                writer = await self._connect()
                await self.migrator.check_version(writer)
                await self._configure(writer)
                await self.migrator.apply(writer)
                for _ in range(READERS):
                    reader = await self._connect()
                    await self._configure(reader)
                    await reader.execute("PRAGMA query_only = ON")
                    self._readers.put_nowait(reader)
                self._writer = writer
            except BaseException:
                await self._close_connections()
                raise

    def _refuse_if_open(self) -> None:
        if self._writer is not None:
            raise RuntimeError("database is already open")

    async def _connect(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.path, isolation_level=None)
        self._connections.append(conn)
        await conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    async def _configure(self, conn: aiosqlite.Connection) -> None:
        # sdd: FR-PLAT-05.1
        await conn.execute("PRAGMA journal_mode = WAL")
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.execute("PRAGMA synchronous = NORMAL")
        # Without this, INSERT OR REPLACE skips the delete triggers that keep the text index right.
        await conn.execute("PRAGMA recursive_triggers = ON")

    async def close(self) -> None:
        """Close every connection, after any running write has finished."""
        async with self._lock:
            await self._close_connections()

    async def _close_connections(self) -> None:
        self._writer = None
        self._readers = asyncio.Queue()
        while self._connections:
            await self._connections.pop().close()

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    @asynccontextmanager
    async def write(self) -> AsyncIterator[aiosqlite.Connection]:
        """Yield the writer in a transaction that commits on success. Not reentrant."""
        # sdd: FR-PLAT-05.2
        async with self._lock:
            conn = self._writer
            if conn is None:
                raise RuntimeError("database is not open")
            try:
                await conn.execute("BEGIN IMMEDIATE")
                yield conn
                await conn.execute("COMMIT")
            except BaseException:
                await conn.rollback()
                raise

    @asynccontextmanager
    async def read(self) -> AsyncIterator[aiosqlite.Connection]:
        """Yield a read-only connection from the pool."""
        if self._writer is None:
            raise RuntimeError("database is not open")
        readers = self._readers
        conn = await readers.get()
        try:
            yield conn
        finally:
            readers.put_nowait(conn)


JobState = Literal["pending", "running", "succeeded", "failed", "cancelled"]


@dataclass(frozen=True)
class Job:
    """One row of the ``jobs`` table. Times must carry a time zone."""

    job_id: str
    kind: str
    state: JobState
    params: dict[str, JsonValue]
    created_at: datetime
    updated_at: datetime
    progress: float = 0.0
    cursor: str | None = None
    result: JsonValue = None
    error_code: str | None = None


class JobNotFoundError(LookupError):
    """No job has the requested ID."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"no job has the ID {job_id}")
        self.job_id = job_id


@dataclass(frozen=True)
class ScheduleTimes:
    """When a scheduled job last ran, if it has, and when it is next due."""

    last_run_at: datetime | None
    next_due_at: datetime


@dataclass(frozen=True)
class SourceHealth:
    """One row of the ``source_health`` table. Times must carry a time zone."""

    source: str
    state: str
    updated_at: datetime
    reason: str | None = None
    fix_hint: str | None = None
    last_probe_at: datetime | None = None
    last_probe_ok: bool | None = None
    consecutive_failures: int = 0
    rate_limited_until: datetime | None = None
    budget_reset_at: datetime | None = None
    quota_remaining: str | None = None
    quota_reset: str | None = None
    quota_used: int = 0
    baseline_p95_ms: int | None = None
    calls_today: int = 0
    api_version_seen: str | None = None
    enabled: bool = True


_JOB_COLUMNS = (
    "job_id, kind, state, params_json, progress, cursor, result_json, "
    "error_code, created_at, updated_at"
)
_SELECT_JOBS = f"SELECT {_JOB_COLUMNS} FROM jobs"  # noqa: S608 (constant column names)
_INSERT_JOB = f"INSERT INTO jobs ({_JOB_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?)"  # noqa: S608
_REPLACE_JOB = f"UPDATE jobs SET ({_JOB_COLUMNS}) = (?,?,?,?,?,?,?,?,?,?) WHERE job_id = ?"  # noqa: S608
_INSERT_CALL = (
    "INSERT INTO calls (ts, source, op, status, error_code, latency_ms, bytes, rl_remaining, "
    "rl_reset, cred_expires_at, correlation_id, attempt) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
)


_HEALTH_COLUMNS = (
    "source, state, updated_at, reason, fix_hint, last_probe_at, last_probe_ok, "
    "consecutive_failures, rate_limited_until, budget_reset_at, quota_remaining, quota_reset, "
    "quota_used, baseline_p95_ms, calls_today, api_version_seen, enabled"
)
_SELECT_HEALTH = f"SELECT {_HEALTH_COLUMNS} FROM source_health"  # noqa: S608
_PUT_HEALTH = (
    f"INSERT OR REPLACE INTO source_health ({_HEALTH_COLUMNS}) "  # noqa: S608
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


def _utc_text(moment: datetime) -> str:
    """Format a time as UTC ISO 8601 text, which sorts in time order."""
    if moment.utcoffset() is None:
        raise ValueError(f"a time zone is required: {moment.isoformat()}")
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _optional_text(moment: datetime | None) -> str | None:
    return None if moment is None else _utc_text(moment)


def _optional_time(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


def _health_values(row: SourceHealth) -> tuple[object, ...]:
    return (
        row.source,
        row.state,
        _utc_text(row.updated_at),
        row.reason,
        row.fix_hint,
        _optional_text(row.last_probe_at),
        row.last_probe_ok,
        row.consecutive_failures,
        _optional_text(row.rate_limited_until),
        _optional_text(row.budget_reset_at),
        row.quota_remaining,
        row.quota_reset,
        row.quota_used,
        row.baseline_p95_ms,
        row.calls_today,
        row.api_version_seen,
        row.enabled,
    )


def _health(row: Any) -> SourceHealth:
    (
        source,
        state,
        updated_at,
        reason,
        fix_hint,
        last_probe_at,
        last_probe_ok,
        consecutive_failures,
        rate_limited_until,
        budget_reset_at,
        quota_remaining,
        quota_reset,
        quota_used,
        baseline_p95_ms,
        calls_today,
        api_version_seen,
        enabled,
    ) = row
    return SourceHealth(
        source=source,
        state=state,
        updated_at=datetime.fromisoformat(updated_at),
        reason=reason,
        fix_hint=fix_hint,
        last_probe_at=_optional_time(last_probe_at),
        last_probe_ok=None if last_probe_ok is None else bool(last_probe_ok),
        consecutive_failures=consecutive_failures,
        rate_limited_until=_optional_time(rate_limited_until),
        budget_reset_at=_optional_time(budget_reset_at),
        quota_remaining=quota_remaining,
        quota_reset=quota_reset,
        quota_used=quota_used,
        baseline_p95_ms=baseline_p95_ms,
        calls_today=calls_today,
        api_version_seen=api_version_seen,
        enabled=bool(enabled),
    )


def _job_values(job: Job) -> tuple[object, ...]:
    return (
        job.job_id,
        job.kind,
        job.state,
        json.dumps(job.params, allow_nan=False),
        job.progress,
        job.cursor,
        None if job.result is None else json.dumps(job.result, allow_nan=False),
        job.error_code,
        _utc_text(job.created_at),
        _utc_text(job.updated_at),
    )


def _job(row: Any) -> Job:
    job_id, kind, state, params, progress, cursor, result, error_code, created, updated = row
    return Job(
        job_id=job_id,
        kind=kind,
        state=state,
        params=json.loads(params),
        progress=progress,
        cursor=cursor,
        result=None if result is None else json.loads(result),
        error_code=error_code,
        created_at=datetime.fromisoformat(created),
        updated_at=datetime.fromisoformat(updated),
    )


class StateStore:
    """Typed access to ``state.db``."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._calls: list[tuple[object, ...]] = []
        self._flush_lock = asyncio.Lock()

    async def job_insert(self, job: Job) -> None:
        """Save a new job. An ID that is already taken raises ``sqlite3.IntegrityError``."""
        # sdd: FR-PLAT-06.1
        async with self.db.write() as conn:
            await conn.execute(_INSERT_JOB, _job_values(job))

    async def job_get(self, job_id: str) -> Job | None:
        """Return the job with this ID, or None if there is none."""
        async with self.db.read() as conn:
            rows = list(await conn.execute_fetchall(f"{_SELECT_JOBS} WHERE job_id = ?", (job_id,)))
        # sdd: FR-PLAT-06.2
        return _job(rows[0]) if rows else None

    async def job_update(self, job_id: str, **fields: object) -> None:
        """Change the named fields of a job. ``updated_at`` changes only if it is named.

        Raises:
            JobNotFoundError: No job has this ID.
            TypeError: A name is not a field of ``Job``, or is ``job_id``, which Python
                refuses because it is already an argument.
        """
        # One transaction, so no other write can land between the read and the replacement.
        async with self.db.write() as conn:
            rows = list(await conn.execute_fetchall(f"{_SELECT_JOBS} WHERE job_id = ?", (job_id,)))
            # sdd: FR-PLAT-06.4
            if not rows:
                raise JobNotFoundError(job_id)
            # sdd: FR-PLAT-06.3
            job = replace(_job(rows[0]), **fields)  # type: ignore[arg-type]
            await conn.execute(_REPLACE_JOB, (*_job_values(job), job_id))

    async def job_list(self, state: JobState | None = None) -> list[Job]:
        """Return the jobs, oldest first, optionally only those in one state."""
        # sdd: FR-PLAT-06.5
        where = "" if state is None else " WHERE state = ?"
        async with self.db.read() as conn:
            rows = await conn.execute_fetchall(
                f"{_SELECT_JOBS}{where} ORDER BY created_at, job_id",
                () if state is None else (state,),
            )
        return [_job(row) for row in rows]

    async def schedule_get(self, job: str) -> ScheduleTimes | None:
        """Return the saved times of a scheduled job, or None if it has none."""
        async with self.db.read() as conn:
            rows = list(
                await conn.execute_fetchall(
                    "SELECT last_run_at, next_due_at FROM schedule_runs WHERE job = ?", (job,)
                )
            )
        # sdd: FR-PLAT-01.2
        if not rows:
            return None
        last_run_at, next_due_at = rows[0]
        return ScheduleTimes(_optional_time(last_run_at), datetime.fromisoformat(next_due_at))

    async def schedule_set(
        self, job: str, last_run_at: datetime | None, next_due_at: datetime
    ) -> None:
        """Replace the times of a scheduled job. A time with no zone raises ``ValueError``."""
        async with self.db.write() as conn:
            # sdd: FR-PLAT-01.1
            await conn.execute(
                "INSERT OR REPLACE INTO schedule_runs (job, last_run_at, next_due_at) "
                "VALUES (?,?,?)",
                (job, _optional_text(last_run_at), _utc_text(next_due_at)),
            )

    async def source_health_get(self, source: str) -> SourceHealth | None:
        """Return the saved health of a source, or None if it has none."""
        async with self.db.read() as conn:
            rows = list(
                await conn.execute_fetchall(f"{_SELECT_HEALTH} WHERE source = ?", (source,))
            )
        # sdd: FR-HLTH-10.2
        return _health(rows[0]) if rows else None

    async def source_health_list(self) -> list[SourceHealth]:
        """Return the saved health of every source, ordered by source name."""
        async with self.db.read() as conn:
            # sdd: FR-HLTH-11.1
            rows = await conn.execute_fetchall(f"{_SELECT_HEALTH} ORDER BY source")
        return [_health(row) for row in rows]

    async def source_health_put(self, row: SourceHealth) -> None:
        """Replace the whole health row of a source. A time with no zone raises ``ValueError``."""
        async with self.db.write() as conn:
            # sdd: FR-HLTH-10.1
            await conn.execute(_PUT_HEALTH, _health_values(row))

    def record_call(self, call: CallRecord) -> None:
        """Buffer one call until the next flush. A time with no zone raises ``ValueError``."""
        self._calls.append(
            (
                _utc_text(call.ts),
                call.source,
                call.op,
                call.status,
                call.error_code,
                call.latency_ms,
                call.bytes,
                call.rl_remaining,
                call.rl_reset,
                call.cred_expires_at,
                call.correlation_id,
                call.attempt,
            )
        )

    async def flush(self) -> None:
        """Write the waiting calls in one transaction. On failure they stay waiting.

        Cancelling stops a flush that is still waiting for the database. One that has started
        writing finishes first and then raises ``CancelledError``; if its write failed, the
        failure is logged.
        """
        async with self._flush_lock:
            batch = self._calls[:]
            if not batch:
                return
            started = False

            async def write() -> None:
                nonlocal started
                # sdd: FR-HLTH-01.1
                async with self.db.write() as conn:
                    started = True
                    await conn.executemany(_INSERT_CALL, batch)
                # Reached only after the commit, so a failed write removes nothing.
                # sdd: FR-HLTH-01.2
                del self._calls[: len(batch)]

            # A task of its own, so that a cancellation cannot come between COMMIT and removal.
            writing = asyncio.create_task(write())
            cancelled: asyncio.CancelledError | None = None
            while not writing.done():
                try:
                    await asyncio.wait([writing])  # does not cancel the task when cancelled
                except asyncio.CancelledError as error:
                    cancelled = error
                    # sdd: FR-HLTH-01.1
                    if not started:
                        writing.cancel()
            if cancelled is None:
                writing.result()
                return
            if not writing.cancelled() and (failure := writing.exception()):
                _log.error("writing calls failed during a cancellation", exc_info=failure)
            raise cancelled


@dataclass(frozen=True)
class OutboxRow:
    """One review event waiting in ``cache.db`` to be copied to ``state.db``."""

    outbox_id: int
    ts: datetime
    kind: str
    payload: JsonValue


class CacheStore:
    """Typed access to ``cache.db``."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def outbox_drain(self, limit: int) -> list[OutboxRow]:
        """Return the oldest waiting events. They stay until ``outbox_delete`` removes them.

        Args:
            limit: The most events to return.

        Returns:
            The events in the order they were written.

        Raises:
            ValueError: The limit is negative.
        """
        if limit < 0:
            raise ValueError(f"limit must not be negative, got {limit}")
        async with self.db.read() as conn:
            # sdd: FR-CACHE-60.1
            rows = await conn.execute_fetchall(
                "SELECT outbox_id, ts, kind, payload_json FROM outbox ORDER BY outbox_id LIMIT ?",
                (limit,),
            )
        return [
            OutboxRow(outbox_id, datetime.fromisoformat(ts), kind, json.loads(payload))
            for outbox_id, ts, kind, payload in rows
        ]

    async def outbox_delete(self, outbox_ids: Sequence[int]) -> None:
        """Delete copied events in one transaction. An ID that is not there is ignored.

        Args:
            outbox_ids: The IDs of the events that were copied.
        """
        async with self.db.write() as conn:
            # sdd: FR-CACHE-60.2
            await conn.executemany(
                "DELETE FROM outbox WHERE outbox_id = ?",
                [(outbox_id,) for outbox_id in outbox_ids],
            )
