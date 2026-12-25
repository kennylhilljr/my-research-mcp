"""SQLite databases and their numbered migrations (LLD 3.5)."""

import asyncio
import re
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Self

import aiosqlite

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
