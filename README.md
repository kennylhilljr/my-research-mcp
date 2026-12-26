# my-research-mcp: first M0 attempt of Research MCP v2

This repository holds the design documents and a partial first build of Research MCP v2, a personal MCP server for macOS that searches many scholarly and documentation sources through one interface. The build here stopped early. Active development of Research MCP v2 continues in a separate repository, [research-mcp](https://github.com/kennylhilljr/research-mcp), which has the merged M0 and M1 work, a working daemon and a source catalog. Start there unless you want the history.

## Where it fits

| Repository | Role |
|---|---|
| [research-mcp](https://github.com/kennylhilljr/research-mcp) | Research MCP v2, the current build |
| my-research-mcp (this repository) | The first M0 attempt: design documents at PRD v4, HLD v3 and LLD v5, plus the core package and the SQLite stores |
| `my-research-mcp-server` | The v1 server, a different repository; legacy and read-only until cutover |

The evidence that this repository was superseded is circumstantial. The research-mcp `AGENTS.md` refers to "the first M0 attempt", and its `docs-archive/` holds these same design versions as superseded originals. I could not check the GitHub archive flag from the sandbox this README was written in, so confirm the repository's status in the GitHub settings.

## Status

- Last update: 2026-12-25.
- Design: PRD v4, HLD v3, LLD v5, test plan v3, ADRs 0001 to 0012, a migration plan and a review of v1, all under `docs/`. The old status line said "design drafted for owner review"; the history does not record an approval.
- Code: the `research_mcp` package has the core and the SQLite stores (M0-08). The core holds identifier parsing, models, envelopes, errors, search budgets, a request context and a test clock (`src/research_mcp/core/` and `src/research_mcp/testing/clock.py`). The stores (`src/research_mcp/platform/stores.py`) open and migrate the two databases, but nothing calls them yet. The `services`, `sources`, `mcp_app` and `ui` packages contain only an `__init__.py`. There is no daemon, no CLI and no MCP tool. The `pyproject.toml` declares `research-mcp` and `research-mcpd` entry points, but the modules they name (`research_mcp.cli` and `research_mcp.daemon`) do not exist here, so an installed copy gets commands that fail.
- Tests: `tests/unit/` has tests for core, settings, the network guard, import side effects, the version and the stores.
- Specs: `specs/` has the requirements for the core and the stores, each linked to its tests by ID.

## Design in brief

The design describes one daemon per Mac behind a stateless stdio shim, a federated `search` over many sources with per-source status, a 120-day document cache with review and archive to Google Drive, and a localhost UI for source health and credential expiry. Secrets live in the macOS Keychain. The [PRD](docs/prd/PRD-v4.md) states the goals and the [HLD](docs/design/HLD-v3.md) the shape of the system. The [LLD](docs/design/LLD-v5.md) owns every name and the work breakdown.

## Documents

| Document | What it is |
|---|---|
| [docs/review/REVIEW-v1.md](docs/review/REVIEW-v1.md) | Review of v1 and the owner decisions behind v2 |
| [docs/prd/PRD-v4.md](docs/prd/PRD-v4.md) | Parent PRD; component PRDs are in [docs/prd/components/](docs/prd/components/) (use the newest `-vN` of each) |
| [docs/design/HLD-v3.md](docs/design/HLD-v3.md) | High-level design |
| [docs/design/LLD-v5.md](docs/design/LLD-v5.md) | Low-level design |
| [docs/design/prompts-v2.md](docs/design/prompts-v2.md) | MCP prompt texts |
| [docs/test-plan/TEST-PLAN-v3.md](docs/test-plan/TEST-PLAN-v3.md) | Acceptance tests, traceability and milestone gates (partly generated) |
| [docs/adr/](docs/adr/) | Architecture decisions 0001 to 0012 |
| [docs/migration/MIGRATION-v2.md](docs/migration/MIGRATION-v2.md) | Cutover plan and the v1 to v2 tool map |
| [.orchestration/PILOT-M0.md](.orchestration/PILOT-M0.md) | How M0 was to be built through the ECC orchestrator |

Earlier versions stay in place for history. The M0 plan cites LLD v2; for the stores (M0-08), LLD v5 wins. Two files are generated: `docs/test-plan/TEST-PLAN-v3.md` sections 4 to 6 and Appendix A (`tools/gen_test_plan.py`), and `.orchestration/plan-m0.json` (`tools/gen_m0_plan.py`).

## Development

Python 3.12 and [uv](https://docs.astral.sh/uv/) are required. From a clone:

```bash
uv sync --frozen
uv run pytest -q
tools/ci.sh --python-only
```

`tools/ci.sh --python-only` runs ruff, the format check, strict mypy on `src/`, the tests and the generator checks. Without the flag it adds an 85 percent coverage gate, a wheel build and a CLI smoke test. The `mcp` dependency is pinned `>=1.27,<2` in this repository. Read [AGENTS.md](AGENTS.md) before changing anything.

## Licence

This repository has no LICENSE file, so no licence is granted. The `research-mcp` repository is MIT.
