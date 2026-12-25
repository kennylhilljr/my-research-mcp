---
sdd: 1
id: stores
title: Two SQLite databases with numbered migrations
size: full
---

# Two SQLite databases with numbered migrations

## Why

The server must remember papers, decisions, jobs and source health across restarts and upgrades. The first version kept a search index in one file and vectors in another, and an unclean shutdown could leave them apart. This is unit M0-08 of the build plan, and nothing here is built yet.

## Not doing

- Lifecycle, review and collection methods on the cache store. They arrive with milestone M2.
- Backups, and copying events from one database to the other.
- Removing old rows.

## Requirements

- **FR-PLAT-56.1** When a database opens with a schema version below the newest script, the migrator shall apply each missing script in number order and set `user_version` to the number of the last one.
  - fails: FR-PLAT-56.2, FR-PLAT-56.3, FR-PLAT-56.4
- **FR-PLAT-56.2** If a migration script fails, then the migrator shall undo that whole script, leave `user_version` at its earlier number and raise an error that names the script.
- **FR-PLAT-56.3** If a database has a higher `user_version` than the newest script, then the migrator shall refuse to open it and raise an error that names both numbers.
- **FR-PLAT-56.4** If the SQLite library is older than 3.37.0, then the migrator shall refuse to open the database and raise an error that names the version found.
- **FR-PLAT-56.5** The first cache migration shall create every table, index, trigger and check that `docs/design/LLD-v4.md` lists for `cache.db`.
- **FR-PLAT-56.6** The first state migration shall create every table, index and check that `docs/design/LLD-v4.md` lists for `state.db`.
- **FR-PLAT-05.1** The database shall open each connection in WAL mode with foreign keys on.
- **FR-PLAT-05.2** While one write is running, the database shall make the next write wait for it.
- **FR-PLAT-56.7** When a chunk is added, changed or deleted, the cache database shall make the same change in its text index in the same transaction.
  - fails: none: SQLite undoes both changes together
- **FR-PLAT-06.1** When the server saves a job, the state store shall return the same job when it is asked for that job ID.
  - fails: FR-PLAT-06.2
- **FR-PLAT-06.2** If no job has the requested ID, then the state store shall return nothing.
- **FR-HLTH-01.1** When the server flushes recorded calls, the state store shall write every waiting call to the `calls` table.
  - fails: FR-HLTH-01.2
- **FR-HLTH-01.2** If writing the waiting calls fails, then the state store shall keep them for the next flush.
- **FR-CACHE-55.1** The cache database shall leave the members of a new collection unpinned by default.
  - priority: should

## Must never

- **NFR-03.1** The state database shall never have a column that holds a credential value.

## Limits

- **FR-PLAT-05.3** The database shall wait for a lock for at most 5 seconds.
  - measure: a test reads `PRAGMA busy_timeout` and expects 5000

## Design

`platform/stores.py` holds `Database`, `Migrator`, `StateStore` and `CacheStore`, with the methods listed in section 3.5 of `docs/design/LLD-v4.md`. Each script runs between a `BEGIN IMMEDIATE` and a `COMMIT` that the migrator sends itself. SQL lives in this file and in the numbered scripts only.

## Decisions

- Two SQLite files, not SQLite with DuckDB. The DuckDB index could be damaged by an unclean shutdown. See ADR 0008.
- The migrator never calls `executescript`, because that call commits on its own.
- Calls that could not be written are kept in memory for the next flush. The design does not say what happens here, so this is a new decision for the owner to confirm.

## Undo

No release uses these databases yet. Delete the two files and revert the change.

## Jobs

### migrator: Open databases and apply migrations

Names come from section 3.5 of `docs/design/LLD-v4.md`. Copy the state schema from section 10.1. Put the acceptance test IDs AT-PLAT-50, AT-PLAT-51 and AT-PLAT-52 first in the test docstrings. Do not add `__init__.py` under `tests/`.

- covers: FR-PLAT-56.1, FR-PLAT-56.2, FR-PLAT-56.3, FR-PLAT-56.4, FR-PLAT-56.6, FR-PLAT-05.1, FR-PLAT-05.2, FR-PLAT-05.3, NFR-03.1
- files: src/research_mcp/platform/stores.py, src/research_mcp/platform/migrations/state/0001_init.sql, tests/unit/platform/test_stores.py
- lines: 380
- run: `uv run --offline pytest tests/unit/platform/test_stores.py -q`

### cache-schema: Add the cache database schema

Copy the schema from section 8.1 of `docs/design/LLD-v4.md`. Put AT-PLAT-53 first in the test docstrings.

- covers: FR-PLAT-56.5, FR-PLAT-56.7, FR-CACHE-55.1
- files: src/research_mcp/platform/migrations/cache/0001_init.sql, tests/unit/platform/test_cache_schema.py
- needs: migrator
- lines: 250
- run: `uv run --offline pytest tests/unit/platform/test_cache_schema.py -q`

### state-store: Save jobs and calls

Method names come from section 3.5 of `docs/design/LLD-v4.md`.

- covers: FR-PLAT-06.1, FR-PLAT-06.2, FR-HLTH-01.1, FR-HLTH-01.2
- files: src/research_mcp/platform/stores.py, tests/unit/platform/test_state_store.py
- needs: migrator
- lines: 250
- run: `uv run --offline pytest tests/unit/platform/test_state_store.py -q`
