---
sdd: 1
id: foundation
title: Core types, identifiers and settings
size: standard
---

# Core types, identifiers and settings

## Why

Every later part of the server needs the same identifiers, result shape, errors and settings. This part is already built. The spec records what it does, so that a later change that breaks it is noticed. IDs keep the numbers of the older requirement tables, and a number after the point is one testable part of the older row.

## Not doing

- Keychain access. See the secrets spec.
- Requirements that no code meets yet. They stay in `docs/prd/` until their work starts.

## Requirements

- **FR-PLAT-58** The package shall report one 3.x version in `research_mcp.__version__`, in `pyproject.toml` and in the installed metadata.
- **FR-PLAT-52.1** The repository shall hold the project checks as an executable Bash script at `tools/ci.sh`.
- **FR-PLAT-51.1** The package shall declare PyMuPDF, fastembed and NumPy as optional extras.
- **NFR-09.1** If a test that is not marked `live` reaches for a host other than loopback, then the test suite shall raise `NetworkBlockedError`.
- **NFR-09.2** The default test run shall leave out every test marked `live`.
- **FR-SRCH-10.1** When a caller passes a DOI with a prefix, a resolver address, capital letters or closing punctuation, the normalizer shall return the bare DOI in lowercase.
  - fails: FR-SRCH-10.6
- **FR-SRCH-10.2** When a caller passes an arXiv ID or address, the normalizer shall return the ID and its version as two values.
  - fails: FR-SRCH-10.6
- **FR-SRCH-10.3** When a caller passes a PMID, PMCID, OpenAlex, Semantic Scholar, CORE, NCT, RFC, handle or DSpace ID, the normalizer shall return the canonical form for that scheme.
  - fails: FR-SRCH-10.6
- **FR-SRCH-10.4** When a caller passes a web address, the normalizer shall return it with a lowercase host and without the default port, the fragment and tracking parameters.
  - fails: FR-SRCH-10.6
- **FR-SRCH-10.5** When a caller passes an identifier without naming its scheme, the parser shall return the scheme and the canonical value.
  - fails: FR-SRCH-10.6
- **FR-SRCH-10.6** If the text has no supported identifier form, then the normalizer shall raise `IdentifierError`.
- **FR-SRCH-10.7** The normalizer shall return its own output unchanged when that output is passed in again.
- **FR-SRCH-12.1** When a caller asks for the match key of a title, the normalizer shall return its words in folded case without punctuation and stop words.
  - fails: none: a title with nothing left gives an empty key
- **FR-PLAT-30.1** The server shall return each tool result with the fields `data`, `source_status`, `warnings`, `next_cursor` and `truncated`.
- **FR-PLAT-30.2** When a result is larger than its byte limit, the budget shall drop list items from the end, then shorten text, and set `truncated` to true.
  - fails: FR-PLAT-30.3
- **FR-PLAT-30.3** If the required fields alone are larger than the limit, then the budget shall raise a `ToolError` with the code `too_large`.
- **FR-PLAT-32.1** The server shall use one closed set of error codes, listed in `ErrorCode`.
- **FR-PLAT-32.2** The server shall give each `ToolError` a code, a message, a retryable flag and a correlation ID.
- **FR-PLAT-25.1** The server shall return text fetched from the internet with `untrusted` set to true and the name of its source.
- **FR-SRCH-06.1** When a caller returns a cursor that this server signed, the server shall read back the paging state it holds.
  - fails: FR-SRCH-06.2
- **FR-SRCH-06.2** If a cursor was altered or signed with another key, then the server shall raise a `ToolError` with the code `invalid_argument`.
- **FR-SRC-01.1** If a source policy names a credential origin outside its own hosts, then the policy shall raise a validation error.
- **FR-SRCH-01.1** If a search request has a year outside 1800 to 2100, a reversed year range or a limit outside 1 to 25, then the request shall raise a validation error.
- **FR-PLAT-08.1** When settings load, the settings model shall take values from `config.toml` and let `RESEARCH_MCP_` environment variables replace them one by one.
  - fails: FR-PLAT-08.2
- **FR-PLAT-08.2** If a setting is unknown or has a value outside its range, then the settings model shall raise a validation error that names the setting.
- **FR-CACHE-30.1** The settings model shall keep a cached paper for 120 days unless the owner sets another number.
- **FR-PLAT-09.1** The settings model shall place state and cache data under `~/Library/Application Support/research-mcp`.
- **FR-PLAT-09.2** When the daemon starts, the settings model shall create its folders with mode 0700.
  - fails: none: an operating system error reaches the caller unchanged
- **FR-PLAT-09.3** If a state or cache folder resolves to a place under `~/Library/Caches`, then the settings model shall raise a validation error.
- **FR-PLAT-03.1** If the server host is not a loopback address, then the settings model shall raise a validation error.
- **FR-SRC-11.1** If the contact email is malformed or uses a placeholder domain, then the settings model shall raise a validation error.

## Must never

- **FR-PLAT-04.1** The package shall never read the environment, open a data file or a socket, start a process or add a log handler while it is being imported.
- **FR-PLAT-32.3** The server shall never put the private detail of an `HttpError` in its message.
- **FR-SRCH-13.1** The parser shall never read a file name as an identifier.

## Design

Code in `src/research_mcp/core` does no input or output. Settings load only when `Settings()` is called. Sections 2, 3.7, 4 and 6 of `docs/design/LLD-v4.md` hold the names and types.

## Jobs

### link: Link the existing code and tests to this spec

The behavior is already built and does not change. Put each requirement ID in the name of the test that proves it, and mark the code that decides it. Keep the acceptance test IDs in the docstrings.

- covers: FR-PLAT-58, FR-PLAT-52.1, FR-PLAT-51.1, NFR-09.1, NFR-09.2, FR-SRCH-10.1, FR-SRCH-10.2, FR-SRCH-10.3, FR-SRCH-10.4, FR-SRCH-10.5, FR-SRCH-10.6, FR-SRCH-10.7, FR-SRCH-12.1, FR-PLAT-30.1, FR-PLAT-30.2, FR-PLAT-30.3, FR-PLAT-32.1, FR-PLAT-32.2, FR-PLAT-25.1, FR-SRCH-06.1, FR-SRCH-06.2, FR-SRC-01.1, FR-SRCH-01.1, FR-PLAT-08.1, FR-PLAT-08.2, FR-CACHE-30.1, FR-PLAT-09.1, FR-PLAT-09.2, FR-PLAT-09.3, FR-PLAT-03.1, FR-SRC-11.1, FR-PLAT-04.1, FR-PLAT-32.3, FR-SRCH-13.1
- files: src/research_mcp/version.py, src/research_mcp/settings.py, src/research_mcp/core/ids.py, src/research_mcp/core/budget.py, src/research_mcp/core/envelope.py, src/research_mcp/core/errors.py, src/research_mcp/core/models.py, src/research_mcp/core/specs.py, tests/unit/test_version.py, tests/unit/test_import_side_effects.py, tests/unit/test_network_guard.py, tests/unit/test_settings.py, tests/unit/core/test_ids.py, tests/unit/core/test_budget.py, tests/unit/core/test_envelope.py, tests/unit/core/test_models.py
- lines: 150
- run: `uv run --offline pytest tests/unit -q`
