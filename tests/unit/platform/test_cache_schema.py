"""Tests for the first cache database migration (LLD 8.1)."""

import sqlite3
from contextlib import closing
from pathlib import Path

import aiosqlite
import pytest

from research_mcp.platform.stores import MIGRATIONS, Database, Migrator

LLD = Path(__file__).parents[3] / "docs" / "design" / "LLD-v5.md"
CACHE = Migrator(MIGRATIONS / "cache")
NOW = "2026-01-01T00:00:00+00:00"
ADD_CHUNK = (
    "INSERT INTO chunks (chunk_id, extraction_id, doc_id, ord, content, section, content_sha256) "
    "VALUES (?, 'e', 'd', ?, ?, ?, 'sha')"
)


def schema(path: Path) -> set[tuple[object, ...]]:
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
    return {(kind, name, " ".join(str(sql).split())) for kind, name, sql in rows}


async def add_document(conn: aiosqlite.Connection, doc_id: str = "d", **columns: object) -> None:
    values = {"kind": "pdf", "source": "arxiv", "state": "cached", "cached_at": NOW} | columns
    values |= {"doc_id": doc_id, "fetch_recipe_json": "{}"}
    names, marks = ", ".join(values), ", ".join("?" * len(values))
    await conn.execute(
        f"INSERT INTO documents ({names}) VALUES ({marks})",  # noqa: S608 (test column names)
        tuple(values.values()),
    )


async def add_extraction(conn: aiosqlite.Connection) -> None:
    await add_document(conn)
    await conn.execute(
        "INSERT INTO files (file_id, doc_id, sha256, size_bytes, media_type, fetched_at) "
        "VALUES ('f', 'd', 'sha', 1, 'application/pdf', ?)",
        (NOW,),
    )
    await conn.execute("INSERT INTO extractions VALUES ('e', 'f', 'p', '1', '1', 0, ?)", (NOW,))


async def matches(conn: aiosqlite.Connection, term: str) -> list[int]:
    sql = "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rowid"
    async with conn.execute(sql, (term,)) as cursor:
        return [int(row[0]) for row in await cursor.fetchall()]


async def check_index(conn: aiosqlite.Connection) -> None:
    """Raise if the index differs from the chunks table (rank 1 compares the two)."""
    await conn.execute("INSERT INTO chunks_fts(chunks_fts, rank) VALUES ('integrity-check', 1)")


async def test_FR_PLAT_56_5_cache_schema_matches_the_design(tmp_path: Path) -> None:
    """AT-PLAT-53: the first cache migration creates what LLD 8.1 lists."""
    section = LLD.read_text(encoding="utf-8").split("### 8.1 cache.db schema")[1]
    with closing(sqlite3.connect(tmp_path / "design.db")) as conn:
        conn.executescript(section.split("```sql")[1].split("```")[0])

    async with Database(tmp_path / "cache.db", CACHE):
        pass

    assert schema(tmp_path / "cache.db") == schema(tmp_path / "design.db")
    with closing(sqlite3.connect(tmp_path / "cache.db")) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (1,)


@pytest.mark.parametrize(
    "columns",
    [
        {"state": "archived"},
        {"state": "discarded"},
        {"state": "lost"},
        {"kind": "doc"},
        {"archive_upload_state": "done"},
    ],
)
async def test_FR_PLAT_56_5_document_checks_refuse_bad_rows(
    tmp_path: Path, columns: dict[str, str]
) -> None:
    """AT-PLAT-53: archived needs a path, discarded needs a time, and enums are closed."""
    async with Database(tmp_path / "cache.db", CACHE) as db:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            async with db.write() as conn:
                await add_document(conn, **columns)
        async with db.write() as conn:
            await add_document(conn, "a", state="archived", archive_path="/a.pdf")
            await add_document(conn, "b", state="discarded", discarded_at=NOW)


async def test_FR_PLAT_56_7_index_follows_added_changed_and_deleted_chunks(
    tmp_path: Path,
) -> None:
    """AT-PLAT-53: triggers keep the text index in step inside the writing transaction."""
    async with Database(tmp_path / "cache.db", CACHE) as db:
        async with db.write() as conn:
            await add_extraction(conn)
            await conn.execute(ADD_CHUNK, (1, 0, "quantum entanglement", "Methods"))
            await conn.execute(ADD_CHUNK, (2, 1, "protein folding", "Results"))
            # Seen before the commit, so the index changed in this transaction.
            assert await matches(conn, "entanglement") == [1]
            assert await matches(conn, "section:results") == [2]
            await check_index(conn)
            sql = (
                "SELECT snippet(chunks_fts, 0, '[', ']', ' ... ', 12) FROM chunks_fts "
                "WHERE chunks_fts MATCH 'folding'"
            )
            async with conn.execute(sql) as cursor:
                assert [row[0] for row in await cursor.fetchall()] == ["protein [folding]"]

        async with db.write() as conn:
            await conn.execute(
                "UPDATE chunks SET content = 'dark matter', section = 'Intro' WHERE chunk_id = 1"
            )
            assert await matches(conn, "entanglement") == []
            assert await matches(conn, "section:methods") == []
            assert await matches(conn, "matter") == [1]
            assert await matches(conn, "section:intro") == [1]
            await check_index(conn)

        async with db.write() as conn:
            await conn.execute("DELETE FROM chunks WHERE chunk_id = 1")
            assert await matches(conn, "matter") == []
            assert await matches(conn, "folding") == [2]
            await check_index(conn)


async def test_FR_PLAT_56_7_index_change_is_undone_with_its_transaction(tmp_path: Path) -> None:
    """AT-PLAT-53: a rolled back chunk write leaves the text index as it was."""
    async with Database(tmp_path / "cache.db", CACHE) as db:
        async with db.write() as conn:
            await add_extraction(conn)
            await conn.execute(ADD_CHUNK, (1, 0, "quantum", None))

        for statement in (
            "INSERT INTO chunks (extraction_id, doc_id, ord, content, content_sha256) "
            "VALUES ('e', 'd', 1, 'protein', 'sha')",
            "UPDATE chunks SET content = 'protein'",
            "DELETE FROM chunks",
        ):
            with pytest.raises(RuntimeError, match="stop"):
                async with db.write() as conn:
                    await conn.execute(statement)
                    raise RuntimeError("stop")
            async with db.write() as conn:
                assert await matches(conn, "quantum") == [1], statement
                assert await matches(conn, "protein") == [], statement
                await check_index(conn)


async def test_FR_PLAT_56_7_index_follows_cascaded_deletes(tmp_path: Path) -> None:
    """AT-PLAT-53: chunks removed with their document also leave the text index."""
    async with Database(tmp_path / "cache.db", CACHE) as db:
        async with db.write() as conn:
            await add_extraction(conn)
            await conn.execute(ADD_CHUNK, (1, 0, "quantum", None))
        async with db.write() as conn:
            await conn.execute("DELETE FROM documents")
            assert await matches(conn, "quantum") == []
            await check_index(conn)


async def test_FR_PLAT_56_7_index_follows_a_replaced_chunk(tmp_path: Path) -> None:
    """AT-PLAT-53: INSERT OR REPLACE also removes the old text from the index."""
    async with Database(tmp_path / "cache.db", CACHE) as db, db.write() as conn:
        await add_extraction(conn)
        await conn.execute(ADD_CHUNK, (1, 0, "quantum", None))
        await conn.execute(
            ADD_CHUNK.replace("INSERT", "INSERT OR REPLACE"), (1, 0, "protein", None)
        )
        assert await matches(conn, "quantum") == []
        assert await matches(conn, "protein") == [1]
        await check_index(conn)


async def test_FR_CACHE_34_3_event_ids_are_never_reused(tmp_path: Path) -> None:
    """AT-CACHE-30: a deleted newest event's ID is not given out again, even after a reopen."""
    add = "INSERT INTO outbox (ts, kind, payload_json) VALUES (?, 'review', '{}')"
    used: list[int] = []

    async def add_event(conn: aiosqlite.Connection) -> int:
        async with conn.execute(add, (NOW,)) as cursor:
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    async def delete_newest(conn: aiosqlite.Connection) -> None:
        await conn.execute("DELETE FROM outbox WHERE outbox_id = ?", (used[-1],))

    async with Database(tmp_path / "cache.db", CACHE) as db:
        async with db.write() as conn:
            used += [await add_event(conn), await add_event(conn)]
            await delete_newest(conn)
        async with db.write() as conn:
            new = await add_event(conn)
            assert new not in used
            used.append(new)
            await delete_newest(conn)

    async with Database(tmp_path / "cache.db", CACHE) as db, db.write() as conn:
        assert await add_event(conn) not in used


async def test_FR_CACHE_55_1_new_collection_does_not_pin(tmp_path: Path) -> None:
    """AT-PLAT-53: a collection created without saying so does not pin its members."""
    async with Database(tmp_path / "cache.db", CACHE) as db, db.write() as conn:
        await conn.execute("INSERT INTO collections (name, created_at) VALUES ('c', ?)", (NOW,))
        async with conn.execute("SELECT pin_members FROM collections") as cursor:
            assert [row[0] for row in await cursor.fetchall()] == [0]
