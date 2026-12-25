"""Tests for opening databases and applying migrations."""

import asyncio
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from research_mcp.platform.stores import MIGRATIONS, Database, MigrationError, Migrator

LLD = Path(__file__).parents[3] / "docs" / "design" / "LLD-v4.md"
STATE = Migrator(MIGRATIONS / "state")


def database(tmp_path: Path, **scripts: str) -> Database:
    directory = tmp_path / "scripts"
    directory.mkdir(exist_ok=True)
    for name, sql in scripts.items():
        (directory / f"{name[1:]}_x.sql").write_text(sql, encoding="utf-8")
    return Database(tmp_path / "test.db", Migrator(directory))


def query(path: Path, sql: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


async def pragmas(db: Database, name: str) -> list[object]:
    values: list[object] = []
    async with db.write() as writer, db.read() as first, db.read() as second:
        assert len({writer, first, second}) == 3
        for conn in (writer, first, second):
            async with conn.execute(f"PRAGMA {name}") as cursor:
                values += [row[0] for row in await cursor.fetchall()]
    return values


async def test_FR_PLAT_56_1_applies_only_missing_scripts_in_number_order(tmp_path: Path) -> None:
    """AT-PLAT-50: missing scripts run in number order and user_version is the last number."""
    # A trigger, quoted and commented semicolons, and no semicolon at the end.
    first = """CREATE TABLE log (n); CREATE TABLE copy (v); -- a comment; with a semicolon
    CREATE TRIGGER t AFTER INSERT ON log BEGIN
      INSERT INTO copy VALUES (new.n); INSERT INTO copy VALUES (';'); END"""
    async with database(tmp_path, m0001=first):
        pass

    later = {
        f"m{n:04}": f"INSERT INTO log VALUES ({n});"  # noqa: S608 (n is a test integer)
        for n in (10, 3, 2)
    }
    async with database(tmp_path, **later):
        pass

    assert query(tmp_path / "test.db", "SELECT n FROM log ORDER BY rowid") == [(2,), (3,), (10,)]
    assert query(tmp_path / "test.db", "SELECT v FROM copy")[:2] == [(2,), (";",)]
    assert query(tmp_path / "test.db", "PRAGMA user_version") == [(10,)]


async def test_FR_PLAT_56_2_failing_script_is_undone_and_named(tmp_path: Path) -> None:
    """AT-PLAT-50: a failing script leaves no partial schema and keeps the earlier version."""
    db = database(
        tmp_path,
        m0001="CREATE TABLE kept (v);",
        m0002="CREATE TABLE partial (v); INSERT INTO kept VALUES (1); INSERT INTO nope VALUES (1);",
    )

    with pytest.raises(MigrationError, match=r"0002_x\.sql"):
        await db.open()

    assert query(tmp_path / "test.db", "SELECT name FROM sqlite_master") == [("kept",)]
    assert query(tmp_path / "test.db", "SELECT count(*) FROM kept") == [(0,)]
    assert query(tmp_path / "test.db", "PRAGMA user_version") == [(1,)]


async def test_FR_PLAT_56_3_newer_database_is_refused_untouched(tmp_path: Path) -> None:
    """AT-PLAT-51: a database newer than the code fails, naming both versions."""
    query(tmp_path / "test.db", "PRAGMA user_version = 7")
    before = (tmp_path / "test.db").read_bytes()

    with pytest.raises(MigrationError, match=r"version 7 .* version 2\b"):
        await database(tmp_path, m0002="CREATE TABLE t (v);").open()

    assert (tmp_path / "test.db").read_bytes() == before


async def test_FR_PLAT_56_4_old_sqlite_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AT-PLAT-50: SQLite older than 3.37.0 is refused, naming the version found."""
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 36, 9))

    with pytest.raises(MigrationError, match=r"3\.36\.9"):
        await database(tmp_path).open()
    assert not (tmp_path / "test.db").exists()

    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 37, 0))
    async with database(tmp_path):
        pass


def schema(path: Path) -> set[tuple[object, ...]]:
    rows = query(path, "SELECT type, name, sql FROM sqlite_master")
    return {(kind, name, " ".join(str(sql).split())) for kind, name, sql in rows}


async def test_FR_PLAT_56_6_state_schema_matches_the_design(tmp_path: Path) -> None:
    """AT-PLAT-50: the first state migration creates what LLD 10.1 lists."""
    section = LLD.read_text(encoding="utf-8").split("### 10.1 state.db schema")[1]
    with closing(sqlite3.connect(tmp_path / "design.db")) as conn:
        conn.executescript(section.split("```sql")[1].split("```")[0])

    async with Database(tmp_path / "state.db", STATE):
        pass

    assert schema(tmp_path / "state.db") == schema(tmp_path / "design.db")
    assert query(tmp_path / "state.db", "PRAGMA user_version") == [(1,)]


async def test_NFR_03_1_state_database_has_no_credential_value_column(tmp_path: Path) -> None:
    """AT-PLAT-50: the state database holds credential metadata only."""
    async with Database(tmp_path / "state.db", STATE):
        pass

    columns = query(
        tmp_path / "state.db",
        "SELECT m.name, c.name FROM sqlite_master m, pragma_table_info(m.name) c "
        "WHERE m.type = 'table'",
    )
    assert " ".join(str(column) for table, column in columns if table == "credentials") == (
        "name service required_by fingerprint keychain_modified_at expires_at rotate_by "
        "last_validated_at last_result state last_used_at updated_at"
    )
    suspect = re.compile("secret|token|passw|key|value|auth", re.IGNORECASE)
    assert {str(column) for _, column in columns if suspect.search(str(column))} == {
        "keychain_modified_at",  # a timestamp
        "dedupe_key",  # a notification identifier
    }


async def test_FR_PLAT_05_1_every_connection_uses_wal_and_foreign_keys(tmp_path: Path) -> None:
    """AT-PLAT-52: the writer and each pooled reader have WAL and foreign keys on."""
    async with database(tmp_path) as db:
        assert await pragmas(db, "journal_mode") == ["wal"] * 3
        assert await pragmas(db, "foreign_keys") == [1] * 3


async def test_FR_PLAT_05_2_second_write_waits_for_the_first(tmp_path: Path) -> None:
    """AT-PLAT-52: writes are serialized."""
    events: list[str] = []
    release = asyncio.Event()

    async with database(tmp_path, m0001="CREATE TABLE t (v);") as db:

        async def write(name: str) -> None:
            async with db.write() as conn:
                events.append(f"{name} in")
                await conn.execute("INSERT INTO t VALUES (?)", (name,))
                await release.wait()
                events.append(f"{name} out")

        tasks = [asyncio.create_task(write(name)) for name in ("a", "b")]
        await asyncio.sleep(0.1)
        assert events == ["a in"]
        release.set()
        await asyncio.gather(*tasks)

    assert events == ["a in", "a out", "b in", "b out"]


async def test_FR_PLAT_05_2_cancelled_write_is_undone_and_frees_the_next(tmp_path: Path) -> None:
    """AT-PLAT-52: a write that fails, even by cancellation, rolls back and unblocks the next."""
    async with database(tmp_path, m0001="CREATE TABLE t (v);") as db:
        with pytest.raises(asyncio.CancelledError):
            async with db.write() as conn:
                await conn.execute("INSERT INTO t VALUES (1)")
                raise asyncio.CancelledError
        async with db.write() as conn:
            await conn.execute("INSERT INTO t VALUES (2)")

    assert query(tmp_path / "test.db", "SELECT v FROM t") == [(2,)]


async def test_FR_PLAT_05_3_lock_wait_is_five_seconds(tmp_path: Path) -> None:
    """AT-PLAT-52: every connection waits at most 5 seconds for a lock."""
    async with database(tmp_path) as db:
        assert await pragmas(db, "busy_timeout") == [5000] * 3
