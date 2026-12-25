"""SQLite databases and their numbered migrations (LLD 3.5)."""

import asyncio
import json
import re
import sqlite3
from collections.abc import AsyncIterator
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
        # sdd: FR-PLAT-56.1
        for number, path in self._scripts():
            if number <= await _user_version(conn):
                continue
            try:
                await conn.execute("BEGIN IMMEDIATE")
                # Another process may have applied it while this one waited for the lock.
                if number > await _user_version(conn):
                    for statement in _statements(path.read_text(encoding="utf-8")):
                        await conn.execute(statement)
                    await conn.execute(f"PRAGMA user_version = {number}")
                await conn.execute("COMMIT")
            except BaseException as error:
                # sdd: FR-PLAT-56.2
                await conn.rollback()
                if not isinstance(error, Exception):
                    raise
                raise MigrationError(f"migration {path.name} failed: {error}") from error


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
        if self._connections:
            raise RuntimeError("database is already open")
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
            await self.close()
            raise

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


def _utc_text(moment: datetime) -> str:
    """Format a time as UTC ISO 8601 text, which sorts in time order."""
    if moment.utcoffset() is None:
        raise ValueError(f"a time zone is required: {moment.isoformat()}")
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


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
            TypeError: A name is not a field of ``Job``, or is ``job_id``.
        """
        if "job_id" in fields:
            raise TypeError("job_id cannot be changed")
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
        """Write the waiting calls in one transaction. On failure they stay waiting."""
        async with self._flush_lock:
            batch = self._calls[:]
            if not batch:
                return
            # sdd: FR-HLTH-01.1
            async with self.db.write() as conn:
                await conn.executemany(_INSERT_CALL, batch)
            # Reached only after the commit, so a failed write removes nothing.
            # sdd: FR-HLTH-01.2
            del self._calls[: len(batch)]
