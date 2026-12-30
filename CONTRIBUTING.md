# Contributing

RealMock is a personal, local-first project.
This guide describes how to develop it day-to-day and exactly what CI expects;
agent-specific working rules live in [AGENTS.md](AGENTS.md).

## Setup

- Backend: Python 3.14 (`requires-python >=3.14`) — create the project venv and install editable: `uv venv && uv pip install -e 'apps/api[dev]'` (tests live in the `dev` extra; the runtime image needs no extras). The backend service also runs from this venv (`scripts/dev.sh`)
- Frontend: Node 24 (see [.nvmrc](.nvmrc)) — `npm ci` inside `apps/web`
- One-command local dev: `scripts/dev.sh start|stop` (frontend on 8080, backend on 8081, logs and PIDs under `logs/`)

CI installs the backend dependencies from the committed hash-locked file `apps/api/requirements-ci.lock` instead of resolving dependencies at install time. Regenerate it with `python scripts/ci/regenerate_python_lock.py` (from the repo root): it runs the `uv pip compile` command recorded in the lock header and refreshes the manifest snapshot at the end of the lock, which is what lets `check_python_lock_sync.py` detect a changed extras request such as dropping `[standard]`.

## Checks (local must match CI)

Run from `apps/api` unless noted:

| Gate | Command | Note |
|---|---|---|
| Lint | `python -m ruff check apps/api` | from repo root; the `dev` extra pins `ruff==0.17.8` |
| Types | `python -m mypy src` | the `dev` extra pins `mypy==2.5.0`; blocking, must stay at 0 errors |
| Tests | `python -m pytest` | Coverage gate >=90% over the whole `realmock` package (`--cov=realmock` in CI) |
| Deps audit | `pip-audit --ignore-vuln PYSEC-2026-311 --ignore-vuln PYSEC-2026-3813 --ignore-vuln PYSEC-2026-3814 --ignore-vuln PYSEC-2026-3815 --ignore-vuln PYSEC-2026-4403 --ignore-vuln PYSEC-2026-4404 --ignore-vuln PYSEC-2026-4405 --ignore-vuln PYSEC-2026-4406` | chromadb 1.5.9 and its transitive orjson 3.13.0 have known issues with no upstream fix; declared in `pyproject.toml` |
| Deps policy | `python scripts/ci/check_python_deps_policy.py` | from repo root; banned packages in `scripts/ci/dependency-policy.json` (scans the installed env, transitive included) |
| Deps lock | `python scripts/ci/check_python_lock_sync.py` | from repo root; the CI lock `apps/api/requirements-ci.lock` must match `pyproject.toml` |

Frontend, run from `apps/web`:

```bash
npx tsc --noEmit    # typecheck
npm run lint        # eslint
npm test            # vitest (coverage thresholds enforced from apps/web/vitest.config.mts)
npm run build       # production build
npm run format:check # prettier format check
npm run audit       # dependency audit (fails on high+ unless allowlisted in npm-audit-allowlist.json)
node scripts/check-i18n-usage.mjs                               # ghost + dead message keys (allowlist: i18n-usage-allowlist.json)
node ../../scripts/ci/check_npm_deps_policy.mjs                 # banned packages (scripts/ci/dependency-policy.json) + one version per direct runtime dependency
```

## Git hooks (optional)

The repo ships a fast staged-only hook (ruff + prettier, mirroring the two
formatting gates). Enable it once per clone:

```bash
git config core.hooksPath .githooks
```

Everything else stays in CI on purpose - the hook is a convenience, not a gate.

## Contracts & generated files

The API contract chain is `scripts/export_openapi.py` -> `openapi.json` -> `apps/web/src/types/generated/api.d.ts`.
Regenerate with `npm run generate:api-types` (from `apps/web`); never hand-edit
generated artifacts. A guard test fails when the contract is stale. Pydantic
docstrings leak into schema descriptions — document schemas with `#` comments instead.

## Commit & branch conventions

- Commit: `<type>(<scope>): <subject>` with type `feat | fix | refactor | chore | docs | test | perf`
- Commits are in English and describe the change itself
- Branches: `<type>/<short-kebab-description>`, e.g. `feat/prep-agent-memory`

## Review & merge

`main` is protected by branch rulesets: no direct pushes, no force pushes,
no deletions. Every change lands through a pull request.

- Two approving reviews are required. The maintainer and the two reviewer
  apps (CodeRabbit and Sourcery) all hold approval rights; a pull request
  author cannot approve their own PR, so the maintainer's own PRs need both
  apps to approve. The reviewer apps approve only once their findings are
  addressed.
- A new push dismisses stale approvals and the last push must be approved
  again. All review threads must be resolved before merging — thread
  resolution and approvals are separate requirements, and either alone
  blocks the merge.
- Required checks: `gate` and `security-gate`, and the branch must be up to
  date with `main` when merging — update or rebase if `main` has moved.
- Merge is squash; the branch is deleted after merge.

## Code rules

Enforced in review, backed by the architecture tests:

- Decoupling over cohesion: split mixed concerns even when a file is small; one responsibility per file
- Domains depend only on the platform kernel — no cross-domain business imports
- Neutral naming driven by function, boundary and responsibility
- Comments in English, explaining the code itself
- Minimal correct diffs; no speculative generality
- Type-only changes must have zero runtime footprint

## Security

Report vulnerabilities privately per [SECURITY.md](SECURITY.md) — do not open
public issues for them. The security-relevant surfaces and their guards are
listed there; changes to those paths deserve extra scrutiny in review.

## Docs

Every doc ships with a Chinese mirror (`<name>.zh.md`) kept current with the
code; a directory gets a README once its files stop being self-explanatory.
Both invariants are enforced in CI: `scripts/ci/check_docs_pairs.py` fails on
an unpaired page, and lychee (offline) fails on a broken internal link.
