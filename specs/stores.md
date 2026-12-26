---
sdd: 1
id: stores
title: Two SQLite databases with numbered migrations
size: full
---

# Two SQLite databases with numbered migrations

## Why

The server must remember papers, decisions, jobs and source health across restarts and upgrades. The first version kept a search index in one file and vectors in another, and an unclean shutdown could leave them apart. This is unit M0-08 of the build plan.

## Not doing

- Lifecycle, review and collection methods on the cache store. They arrive with milestone M2.
- Backups, and the scheduled task that copies review events into the state database. This unit gives that task the methods it needs.
- Removing old rows.

## Requirements

- **FR-PLAT-56.1** When a database opens with a schema version below the newest script, the migrator shall apply each missing script in number order and set `user_version` to the number of the last one.
  - fails: FR-PLAT-56.2, FR-PLAT-56.3, FR-PLAT-56.4
- **FR-PLAT-56.2** If a migration script fails, then the migrator shall undo that whole script, leave `user_version` at its earlier number and raise an error that names the script.
- **FR-PLAT-56.3** If a database has a higher `user_version` than the newest script, then the migrator shall refuse to open it and raise an error that names both numbers.
- **FR-PLAT-56.4** If the SQLite library is older than 3.37.0, then the migrator shall refuse to open the database and raise an error that names the version found.
- **FR-PLAT-56.5** The first cache migration shall create every table, index, trigger and check that `docs/design/LLD-v5.md` lists for `cache.db`.
- **FR-PLAT-56.6** The first state migration shall create every table, index and check that `docs/design/LLD-v5.md` lists for `state.db`.
- **FR-PLAT-05.1** The database shall open each connection in WAL mode with foreign keys on.
- **FR-PLAT-05.2** While one write is running, the database shall make the next write wait for it.
- **FR-PLAT-56.7** When a chunk is added, changed or deleted, the cache database shall make the same change in its text index in the same transaction.
  - fails: none: SQLite undoes both changes together
- **FR-PLAT-06.1** When the server saves a job, the state store shall return the same job when it is asked for that job ID.
  - fails: FR-PLAT-06.2
- **FR-PLAT-06.2** If no job has the requested ID, then the state store shall return nothing.
- **FR-PLAT-06.3** When the server changes some fields of a job, the state store shall save those fields and leave the other fields of that job as they were.
  - fails: FR-PLAT-06.4
- **FR-PLAT-06.4** If the server changes a job that does not exist, then the state store shall raise an error that names the job ID.
- **FR-PLAT-06.5** When the server lists jobs, the state store shall return every job, or only the jobs in the state that was asked for.
  - fails: none: when no job matches, the list is empty
- **FR-PLAT-01.1** When the server saves the last run and the next due time of a scheduled job, the state store shall replace the earlier times and return the new ones when asked for that job.
  - fails: FR-PLAT-01.2
- **FR-PLAT-01.2** If a scheduled job has no saved times, then the state store shall return nothing.
- **FR-HLTH-10.1** When the server saves the health of a source, the state store shall replace the earlier health of that source and return the new one when asked for it.
  - fails: FR-HLTH-10.2
- **FR-HLTH-10.2** If a source has no saved health, then the state store shall return nothing.
- **FR-HLTH-11.1** When the server lists source health, the state store shall return the saved health of every source.
  - fails: none: when nothing is saved, the list is empty
- **FR-HLTH-01.1** When the server flushes recorded calls, the state store shall write every waiting call to the `calls` table.
  - fails: FR-HLTH-01.2
- **FR-HLTH-01.2** If writing the waiting calls fails, then the state store shall keep them for the next flush.
- **FR-CACHE-60.1** When the server asks for waiting review events, the cache store shall return the oldest ones first, up to the number asked for, and keep them in the outbox.
  - fails: none: when nothing waits, the list is empty
- **FR-CACHE-60.2** When the server confirms that review events were copied, the cache store shall delete those events from the outbox and no others.
  - fails: none: an event that is already gone needs no action
- **FR-CACHE-60.3** The cache database shall never give a new review event an ID that an earlier review event has had.
- **FR-CACHE-55.1** The cache database shall leave the members of a new collection unpinned by default.
  - priority: should

## Must never

- **NFR-03.1** The state database shall never have a column that holds a credential value.

## Limits

- **FR-PLAT-05.3** The database shall wait for a lock for at most 5 seconds.
  - measure: a test reads `PRAGMA busy_timeout` and expects 5000

## Design

`platform/stores.py` holds `Database`, `Migrator`, `StateStore` and `CacheStore`, with the methods listed in section 3.5 of `docs/design/LLD-v5.md`. Each script runs between a `BEGIN IMMEDIATE` and a `COMMIT` that the migrator sends itself. SQL lives in this file and in the numbered scripts only.

## Decisions

- Two SQLite files, not SQLite with DuckDB. The DuckDB index could be damaged by an unclean shutdown. See ADR 0008.
- The migrator never calls `executescript`, because that call commits on its own.
- Calls that could not be written are kept in memory for the next flush. The design did not say what happens here, and the owner confirmed this.
- Reading the outbox does not delete anything. `outbox_drain` returns events, and a second method, `outbox_delete`, removes them after the copy. If the server stops between the two, an event is copied twice and never lost. The design names only `outbox_drain`, so this was a new decision, and the owner confirmed it.
- The outbox table uses `AUTOINCREMENT`. Without it SQLite can reuse the ID of a deleted event, and a repeated delete could then remove an event that was never copied. The owner approved this.
- Calls to a web source are counted in `calls_today`. An earlier design named a `quota_used` column that would hold the same count. The owner approved leaving it out.
- Changing a job that does not exist is an error. The design does not say, so this was a new decision, and the owner confirmed it.
- The outbox requirements have the number FR-CACHE-60, which no older table uses. The outbox comes from section 3.5 of the design, and no older requirement covers it.
- Foreign keys are off while a migration script runs, and the migrator checks them before it commits. Otherwise a script that rebuilds a table would delete the rows that point to it.

## Undo

No release uses these databases yet. Delete the two files and revert the change.

## Retired

- **FR-CACHE-34.1** replaced by FR-CACHE-60.1: the older table uses FR-CACHE-34 for a different rule, "no answer means keep"
- **FR-CACHE-34.2** replaced by FR-CACHE-60.2: the older table uses FR-CACHE-34 for a different rule, "no answer means keep"
- **FR-CACHE-34.3** replaced by FR-CACHE-60.3: the older table uses FR-CACHE-34 for a different rule, "no answer means keep"

## Jobs

### migrator: Open databases and apply migrations

Names come from section 3.5 of `docs/design/LLD-v5.md`. Copy the state schema from section 10.1. Put the acceptance test IDs AT-PLAT-50, AT-PLAT-51 and AT-PLAT-52 first in the test docstrings. Do not add `__init__.py` under `tests/`.

- covers: FR-PLAT-56.1, FR-PLAT-56.2, FR-PLAT-56.3, FR-PLAT-56.4, FR-PLAT-56.6, FR-PLAT-05.1, FR-PLAT-05.2, FR-PLAT-05.3, NFR-03.1
- files: src/research_mcp/platform/stores.py, src/research_mcp/platform/migrations/state/0001_init.sql, tests/unit/platform/test_stores.py
- lines: 380
- run: `uv run --offline pytest tests/unit/platform/test_stores.py -q`

### cache-schema: Add the cache database schema

Copy the schema from section 8.1 of `docs/design/LLD-v5.md`. Put AT-PLAT-53 first in the test docstrings.

- covers: FR-PLAT-56.5, FR-PLAT-56.7, FR-CACHE-60.3, FR-CACHE-55.1
- files: src/research_mcp/platform/migrations/cache/0001_init.sql, tests/unit/platform/test_cache_schema.py
- needs: migrator
- lines: 250
- run: `uv run --offline pytest tests/unit/platform/test_cache_schema.py -q`

### outbox: Read and clear waiting review events

Add `CacheStore` with `outbox_drain(limit)` and `outbox_delete(outbox_ids)`, and the `OutboxRow` type. The table is in section 8.1 of `docs/design/LLD-v5.md`.

- covers: FR-CACHE-60.1, FR-CACHE-60.2
- files: src/research_mcp/platform/stores.py, tests/unit/platform/test_outbox.py
- needs: cache-schema, health-store
- lines: 120
- run: `uv run --offline pytest tests/unit/platform/test_outbox.py -q`

### health-store: Save schedules and source health

Add the `schedule_` and `source_health_` methods from section 3.5 of `docs/design/LLD-v5.md` to `StateStore`. The tables are in section 10.1.

- covers: FR-PLAT-01.1, FR-PLAT-01.2, FR-HLTH-10.1, FR-HLTH-10.2, FR-HLTH-11.1
- files: src/research_mcp/platform/stores.py, tests/unit/platform/test_health_store.py
- needs: state-store
- lines: 220
- run: `uv run --offline pytest tests/unit/platform/test_health_store.py -q`

### state-store: Save jobs and calls

Method names come from section 3.5 of `docs/design/LLD-v5.md`.

- covers: FR-PLAT-06.1, FR-PLAT-06.2, FR-PLAT-06.3, FR-PLAT-06.4, FR-PLAT-06.5, FR-HLTH-01.1, FR-HLTH-01.2
- files: src/research_mcp/platform/stores.py, tests/unit/platform/test_state_store.py
- needs: migrator
- lines: 320
- run: `uv run --offline pytest tests/unit/platform/test_state_store.py -q`
