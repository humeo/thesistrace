# ThesisTrace

ThesisTrace is a workspace for post-close A-share factor research, strategy
backtesting and daily tracking. One Cloudflare Worker serves the web app, Chat,
REST and MCP. WorkOS handles sign-in. D1 holds research records, Durable Objects
hold conversations, and R2 holds reports. The Python nodes on Contabo read market
data from their mounted volume and publish results through the Worker.
[Deployment guide](deploy/README.md) · [Architecture decision](docs/adr/0264-run-research-apis-on-cloudflare-and-compute-on-contabo.md)

For a server-side market update, select the deployment configuration and run
`node tooling/dev/runtime.mjs production update-data YYYY-MM-DD` on Contabo. The command publishes an immutable
version on the mounted dataset volume. [Volume setup and qualification commands](deploy/README.md#在-contabo-更新行情)

## Repository layout

- [apps/web](apps/web/) contains the web console, the Gateway Worker and D1 migrations.
- [apps/core](apps/core/) contains the Python computation, data publication and node image.
- [deploy](deploy/) contains the Contabo Compose file and release instructions.
- [tooling](tooling/) and [tests](tests/) contain the development commands and test runners.
  The isolated Compose tests also exercise [Auth](apps/auth/), [Agent](apps/agent/) and the PostgreSQL Core.
- [packages/contracts](packages/contracts/) contains shared types. [CONTEXT.md](CONTEXT.md)
  defines the domain terms and the [ADR index](docs/adr/README.md) records decisions.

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

From the repository root, install the pinned Node.js and pnpm versions and prepare the local Worker once:

```sh
mise install
mise exec -- pnpm install --frozen-lockfile
mise exec -- pnpm config:init
mise exec -- pnpm dev:db
```

`config:init` creates a private `apps/web/.dev.vars.local` and generates a cookie
key for this checkout. Keep that file between runs. `dev:db` applies the versioned
migrations to the local D1 database. Before upgrading a populated local database,
export it with `pnpm --dir apps/web exec wrangler d1 export DB --local --env local --output /path/to/backup.sql`,
then run `pnpm dev:db`.

Start the app with `mise exec -- pnpm dev` and open <http://127.0.0.1:8787>.
Wrangler serves the built web app and Gateway on the same port. It rebuilds the
frontend when its sources change and persists local D1, R2 and Durable Object
state under `apps/web/.wrangler/state/`. Stop it with Ctrl-C.

The landing page and anonymous workspace entry run with the generated local
configuration. For a signed-in session, register
`http://127.0.0.1:8787/auth/callback` and the local logout return URL in the
selected WorkOS staging application and fill its credentials in
`apps/web/.dev.vars.local`. Chat also uses the model credential. Research against
a published market dataset requires the private dataset service and a registered
compute node. The local integration tests exercise this flow with fixture data.

For Python research and the full engineering test suite, install [uv](https://docs.astral.sh/uv/)
and run `mise exec -- pnpm bootstrap`. This installs the frozen workspace dependencies
and the pinned Python/WASI strategy runtime. The Core image installs the same
strategy runtime. See the [Python program contract](docs/python-strategy.md) and
[testing instructions](AGENTS.md#testing).
