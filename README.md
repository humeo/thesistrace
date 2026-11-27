# ThesisTrace

ThesisTrace is a single-node, multi-user workspace for reproducible,
post-close A-share factor research, strategy backtesting, and daily tracking.

The active implementation is the module-first Core described in
[`docs/architecture/core.md`](docs/architecture/core.md).
Current product language is defined in [`CONTEXT.md`](CONTEXT.md), and accepted
decisions are grouped in the [ADR index](docs/adr/README.md).

## Repository layout

- [apps/core](apps/core/) contains the Python research API and workers, module
  tests, benchmarks, `pyproject.toml`, `uv.lock`, and the shared API/Worker Dockerfile.
- The [Web console](apps/web/), [Auth and billing service](apps/auth/), and
  [Agent host](apps/agent/) each have their own source, tests, configuration,
  package manifest, and Dockerfile.
- `packages/contracts`: the explicit `@thesistrace/contracts` workspace package
  used by Web and Agent.
- `deploy`: Compose topology and overlays, Caddy configuration, and PostgreSQL
  initialization.
- `tooling`: configuration, development lifecycle, test orchestration, and
  dependency patches.
- `tests`: cross-application E2E, final-image checks, and shared fixtures.
- `docs`: architecture, decisions, and operating instructions.

The root `package.json` provides the supported project commands. Application
dependencies belong in their own manifests; the root owns cross-application test
tools. Install JavaScript dependencies once from the root with the shared pnpm
lockfile. Python dependencies use `uv sync --project apps/core --frozen`.
`pnpm bootstrap` also installs the checksum-pinned Python/WASI Strategy runtime;
the Core image installs the same dependency during its build. For host-only
setup after `uv sync`, run
`uv run --no-sync --project apps/core python -m thesistrace.research_kernel.strategy_program_assets`.
The installer accepts `--archive PATH` for an already downloaded, verified archive.
See the [Python program contract](docs/python-strategy.md) for its execution boundary.

### Research artifacts

Start each local experiment in `.local/research/<experiment>/`. Keep its raw
exports, scripts, working notes, and generated results together there. Git and
Docker exclude `.local/`.

When a finding informs a project decision, record the conclusion and how to
verify it in [docs/research](docs/research/). That directory also holds reference
data used by tests, such as the [Alpha series plan benchmark](docs/research/alpha-series-plan-benchmark.json).

### Hidden directories

| Root directory | What lives here |
| --- | --- |
| `.git/` | Git objects, refs, index, and records for linked worktrees. Run `git worktree list` to see the registered checkouts. |
| `.scratch/` | Local feature specs, issues, and decisions. Create a feature directory when opening an issue, following the [issue tracker conventions](docs/agents/issue-tracker.md). |
| `.local/` | Local experiments, diagnostic output, and [test runs](AGENTS.md#testing). Linked Git worktrees live under `worktrees/`. |
| `.idea/` | JetBrains project settings, local workspace preferences, and database tool settings. |
| `.pnpm-store/` | A local pnpm package store. Installed workspace dependencies live under `node_modules/`. |
| `.pytest_cache/` | pytest’s local test discovery and previous-failure records. |
| `.ruff_cache/` | Ruff’s local lint cache. |

## Local development

Install [mise](https://mise.jdx.dev/), [uv](https://docs.astral.sh/uv/), and
Docker with Compose support. Then install the pinned Node.js and pnpm versions,
sync host dependencies, validate Compose, and build the local images:

Runtime settings and credentials come from the private repository-root `.env`.
The tracked `.env.example` contains no secrets. Create a local configuration,
fill its external service credentials, then validate and build:

```sh
mise install
mise exec -- pnpm config:init
# Edit .env: Resend sender/key, Tushare token, and enabled model provider keys.
mise exec -- pnpm config:check
mise exec -- pnpm bootstrap
```

`config:init` generates local database, object-store, Auth, and MCP signing
credentials once and refuses to overwrite an existing file. Model definitions
remain in `apps/agent/config/model-registry.json`; set the canonical provider key and
`THESISTRACE_AGENT_OPENAI_BASE_URL` in `.env` for your chosen endpoint.

Start the complete Development topology with Compose Watch:

```sh
mise exec -- pnpm dev
```

Open `http://127.0.0.1:5173`. Caddy Web, Hono and Better Auth, Agent, FastAPI Core,
the ordinary Research, Batch Research, Tracking, and Data Operator Workers,
PostgreSQL, RustFS, and the three one-shot schema initializers belong to the canonical
Compose project. Users can register and sign in by verifying an email code;
an Operator manages Researcher access.
For a detached start use `mise exec -- pnpm dev:up`; use
`mise exec -- pnpm dev:stop` to stop services without deleting data, and
`mise exec -- pnpm dev:reset` to hard-cut Product State while preserving Canonical
Data. Use `mise exec -- pnpm dev:erase` only when all Development data should be
deleted.

Canonical market data is prepared outside the user product through the private
Data Operator. The Data page is a read-only view of the current Dataset Head.

Testing commands, purposes, verification selection, and timing guidance are
maintained in [AGENTS.md](AGENTS.md#testing).

### Research Chunk capacity

Set the maximum sessions per Research Chunk in `.env`. The default is 64; for
example, this configuration permits 128 sessions while keeping the existing
2 GiB Worker container limit and 1.5 GiB execution budget:

```dotenv
THESISTRACE_RESEARCH_WORKER_MAX_CHUNK_SESSIONS=128
THESISTRACE_RESEARCH_WORKER_MEMORY_BYTES=2147483648
THESISTRACE_RESEARCH_WORKER_EXECUTION_MEMORY_BYTES=1610612736
```

The session maximum must be a positive integer. Admission may choose fewer
sessions to fit its memory estimate or calculation work budget, including the
Python Strategy program time budget. The estimate is a planning allowance, not
a measurement of actual RSS. The execution budget governs admission, measured
child peak RSS checks, and actual received event bytes per Chunk; the Worker
container limit caps total container memory. Keep the execution budget at or
below three quarters of the container limit to reserve supervisor overhead.

Run `pnpm config:check`, then recreate the API and affected Research Workers to
apply configuration. Ordinary Runs and Batch children freeze their Chunk plan
at admission; existing Runs and retries retain that plan. Batch planning may
further reduce the shared Chunk to fit its combined workload. Tracking keeps
its own default maximum of 64 sessions and its separate memory budget.

Event frames and stored partitions are bounded by their actual encoded size;
their size no longer imposes a fixed 10-session limit. The supervisor spools
large event bodies to temporary storage and publishes only complete Chunks.
