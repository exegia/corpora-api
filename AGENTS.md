# Agent operating guide

This is the canonical guide for every coding agent (Claude, Copilot, Codex, Zed, Cursor) working in this
repository. `CLAUDE.md` imports it and `.github/copilot-instructions.md` mirrors the essentials, so edit
**this** file first.

## Product documentation

Consult the [API documentation](https://docs.exegia.co/api) when working in this repository. Whenever a new feature merges to production, update the API section in [corpora-docs](https://github.com/exegia/corpora-docs) with the shipped behavior and examples. Link the docs change to the production merge and verify the published page.

## Backend responsibility

Corpora API owns authenticated endpoints for Core features and database-backed
operations. For sidecar jobs, expose job state, conversion progress, and validation
results reported by the CLI. Use `corpora-data` schema and storage contracts for
persistent data. Route new conversion and CPU- or GPU-intensive validation to the
local CLI sidecar. Keep reusable algorithms, types, and rules in `corpora-core`.

### Existing deployment

The deployed application includes a Python FastAPI and FastMCP adapter for the
`corpora-text-check` executable and TEI, EPUB, and PDF converter packages from
`exegia/corpora-core`. Vercel runs the pinned Core tools in the API container.
GitHub Pages publishes the central documentation from `exegia/corpora-docs`.

## Do this first

1. `make doctor` - tells you which tools are missing for the stacks detected here.
2. `make setup` - installs dependencies, git hooks, `.env`, the commit template and agent skill links.
3. Read the skill that matches your task in `.github/skills/` (index below).
4. Before finishing: `make fmt` then `make ci`. Report what you actually ran.

After changing an endpoint or response model, run `uv run python scripts/export_openapi.py`
and commit the updated `contracts/openapi.json`. `make ci` checks it against FastAPI.
Set `CORPORA_TEXT_CHECK_BIN` for real-core integration tests; spelling requires
`CORPORA_DICTIONARIES_DIR`. Never edit core reports or simulate core checks in production.
The converter executables are `CORPORA_TEI_TO_TF_BIN`, `CORPORA_EPUB_TO_TF_BIN`,
`CORPORA_PDF_TO_TF_BIN`, `CORPORA_EPUB_CHECK_BIN`, `CORPORA_PDF_EXTRACT_BIN`, and `CORPORA_SEGMENT_BIN`.
`CORPORA_VALIDATE_BIN` runs bounded user-authenticated archive validation.
Never forward a client-supplied server path or legacy conversion job ID to it.
Conversion uploads are bounded to 3 MB and responses to 4 MB; never claim a
score-gated PDF has Text-Fabric output. `.corpus` archives up to 200 MB never pass
through a function: clients upload them to the private `corpus-uploads` bucket through
`POST /v1/corpus-uploads` signed URLs, and routes take an `upload_id`. Never read a
stored archive whole in a function; stream it or use range reads. Full validation runs
on the user's machine; the server runs only Core's bounded preflight
(`corpus_upload_validation.py`, Core's `preflight_archive`, with the upload's filename as `name`). An initial or version import
streams the stored `.corpus` unchanged to the corpus's private Hub repo as one LFS file
(`corpus_hub_stream.py`): no unpacking and no Text-Fabric or Context-Fabric load on the
server or on Hugging Face, and the upload stays `unverified` until a full load is
reported. A version import requires the expected head sequence and commit plus
metadata revision. Its upload intent supports bounded LFS recovery.
Server-side archive edits (`PATCH /manifest`, `PATCH /nodes/{node}`), version restores
(`POST /versions/{sequence}/restore`), inline version saves, legacy conversion publishing
(`POST /v1/storage`), and `POST /v1/checks/text-fabric` are retired; corpora are edited
locally and uploaded as new versions through `/v1/corpus-uploads` and
`POST /v1/corpora/{id}/imports`. `storage_detail` metadata reads (`manifest` and
`versions`) use bounded HTTP range reads for `manifest.yml` and `history.yml`.
Working-draft AI suggestions (`suggestion_archive.py`) remain an explicitly bounded
3 MB path pending a decision on moving proposal application to `corpora-cli`.
The Vercel project `corpora-api` owns `api.exegia.co`. Hosted clients use
`/v1` for the API and `/v1/mcp/` for source-check tools.

## Commands

Every command is a `make` target; each delegates to `scripts/stack.sh`, which detects the stack from the
manifests in the repo (`pyproject.toml`, `package.json`, `Cargo.toml`, `Package.swift`/Xcode project).
With no stack detected every task is a clean no-op.

| Task                                        | Command                                     |
| ------------------------------------------- | ------------------------------------------- |
| Check tools / first-time setup              | `make doctor` / `make setup`                |
| Run the app or dev server                   | `make dev`                                  |
| Format and autofix / verify only            | `make fmt` / `make lint-check`              |
| Type check, unit tests, build               | `make typecheck`, `make test`, `make build` |
| End-to-end tests, agent evals               | `make e2e`, `make eval`                     |
| Everything CI runs on a PR                  | `make ci`                                   |
| Tests for this repo's own automation        | `make selftest`                             |
| Validate skills and agent instruction files | `make agents-check`                         |
| Scan for secrets                            | `make secrets-scan`                         |
| Release artifacts                           | `make pack`                                 |

Override any task for any stack with `<TASK>_CMD` (`make test TEST_CMD="pytest -x"`); force the stack list
with `STACKS="python node"`. Monorepos: only root manifests are detected, so set the overrides.

## Stacks

| Stack            | Detected by                        | Lint / types                      | Tests / e2e                                                     |
| ---------------- | ---------------------------------- | --------------------------------- | --------------------------------------------------------------- |
| Python (uv)      | `pyproject.toml`                   | ruff, mypy / pyright / ty         | pytest; e2e in `tests/e2e/`, evals in `tests/evals/`            |
| TypeScript/React | `package.json` (+ `tsconfig.json`) | scripts `lint`, `typecheck`       | `test`; e2e: `test:e2e` or Playwright                           |
| Expo             | `expo` dependency                  | as above, `expo-doctor`           | e2e: Maestro flows in `.maestro/`                               |
| Rust + GPUI      | `Cargo.toml` (`gpui` dependency)   | `cargo fmt`, `clippy -D warnings` | `cargo test` / nextest; e2e: `tests/e2e.rs`                     |
| SwiftUI          | `Package.swift` / `.xcodeproj`     | SwiftLint, swift-format           | `swift test` / `xcodebuild`; UI tests via `XCODE_UITEST_TARGET` |

The package manager is read from the lockfile (bun, pnpm, yarn, npm). Swift and GPUI jobs run on macOS
runners. Each stack has a skill with the conventions and pitfalls.

## Non-negotiable rules

1. **Never commit a credential**, token, key or `.env` - not in code, tests, fixtures, docs or prompts.
   Real values live in `.env` (gitignored); commit `.env.example` with `REPLACE_ME` placeholders.
2. **Never bypass hooks** with `git commit --no-verify`. If `gitleaks` fires, remove the secret and
   **rotate it**. CI runs the same scan and blocks the PR anyway.
3. **Branches are `<type>/<slug>`**, types `feat fix chore docs ci refactor test perf build style revert ai`.
   Work happens on a branch, never directly on `dev`, `next` or `main`.
   **MULTIPLE FEATURE BRANCHES ARE ALLOWED ONLY WHEN THEY ARE RELATED AND FORM A STACK OF DEPENDENT PULL REQUESTS. OTHERWISE, MERGE THE CURRENT FEATURE INTO `dev` BEFORE STARTING ANOTHER FEATURE.**
4. **PR titles are Conventional Commits** (`feat(scope)!: summary`). The title becomes the squash commit
   and drives the SemVer bump: `!` / `BREAKING CHANGE` major, `feat` minor, everything else patch.
5. **Do not hand-edit** version numbers, `CHANGELOG.md` sections or tags: the release pipeline writes them.
   Generated `CHANGELOG.md` must end after its last entry with one newline; `make selftest` checks this.
6. **Change automation and docs together.** If you touch workflows, scripts, the makefile or conventions,
   update this file, `README.md`, `.github/copilot-instructions.md` and `.github/WORKFLOW.md` in the same PR.
7. **Keep shared automation reusable.** Product-specific API code belongs in `src/`; avoid unnecessary changes to the inherited release scripts.
8. **No local agent state in git**: `.claude/`, `.agents/`, `.codex/`, `.worktrees/`, `.env`.

## Branches, PRs and releases

```
<type>/<slug> --PR (squash)--> dev --promote PR (merge)--> next --cut--> release/vX.Y.Z --draft PR (merge)--> main
```

- `dev` is the default branch. Drafts run only `guard`; **ready for review** starts `check`.
- A schedule (22:00 UTC) or the **Promote to next** workflow opens `dev -> next`. A push to `next` cuts
  `release/vX.Y.Z` (version files + `CHANGELOG.md`) and opens a draft PR into `main`.
- Merging that PR tags `vX.Y.Z`, publishes the GitHub Release, which triggers `publish.yml`.
- Promotion skips matching `dev` and `next` trees. The release job builds `dist/` first and attaches
  its files while creating the release, before immutability locks the published assets.
- Required checks: `guard`, `check`, `Detect hardcoded secrets`.
- `corpora-core` is private. In CI the `setup` action reads it with a one-hour, read-only token from the
  automation App, held by the install step only. Jobs that need core let that action install, and
  fork or Dependabot PRs cannot install. Locally you need read access to `exegia/corpora-core`.
- Vercel cannot read core. `core-image.yml` builds `Dockerfile.core` and pushes `core:<core commit>` to
  the Vercel Container Registry; `Dockerfile.vercel` starts from it. Run **Core image** with a new
  commit before you pin it, and change `CORPORA_CORE_REF`, `pyproject.toml` and `WORKER_VERSION` in
  `corpus_reports.py` together. The worker version keys the report cache; a test checks it matches the pin.
- Preview deployments cannot be reached: the Vercel route "Canonical API domain" answers 404 for every
  host but `api.exegia.co`. To check a container before release, rely on **Core image**, which starts
  the API image, asks for `/v1/health` and checks the Rust tools' libraries.

If this file and the automation disagree, `.github/BRANCH-AND-RELEASE-POLICY.md` (rules),
`.github/LIFECYCLE.md` (stages) and `.github/WORKFLOW.md` (operations) win.

## Repository map

| Path                                                                | What it is                                                                                           |
| ------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| `makefile`                                                          | The one entry point: every dev and CI step is a target                                               |
| `scripts/`                                                          | `stack.sh` runner, `version.sh`, `semver.sh`, `release.sh`, `secrets.sh`, ...                        |
| `tests/template/`                                                   | Tests for those scripts (`make selftest`)                                                            |
| `.github/workflows/`                                                | `pr`, `secret-scan`, `security`, `promote`, `next`, `pr-merged`, `release`, `publish`, `matrix`, `core-image`, ... |
| `.github/actions/setup/`                                            | Composite action: detect stacks, install only their toolchains                                       |
| `.github/rulesets/`, `settings.yml`                                 | Branch/tag protection and repo settings as code                                                      |
| `.github/skills/`                                                   | Agent skills (single source of truth)                                                                |
| `.github/ISSUE_TEMPLATE/`, `PULL_REQUEST_TEMPLATE.md`, `CODEOWNERS` | Collaboration templates                                                                              |
| `.devcontainer/`                                                    | Codespaces / dev container                                                                           |

## Skills (`.github/skills/`)

| Skill                                            | Use it when                                                 |
| ------------------------------------------------ | ----------------------------------------------------------- |
| `dev-cycle`                                      | Running the local setup / dev / test loop                   |
| `branch-and-release`                             | Branching, PR titles, checks, hotfixes, how releases happen |
| `secrets-hygiene`                                | Touching `.env`, tokens, CI secrets, or a hook fired        |
| `e2e-testing`                                    | Writing or debugging end-to-end tests                       |
| `stack-python`                                   | Python / uv work                                            |
| `stack-typescript-react`                         | TypeScript and React work                                   |
| `stack-expo`                                     | Expo / React Native work                                    |
| `stack-rust-gpui`                                | Rust and GPUI work                                          |
| `stack-swiftui`                                  | SwiftUI / Xcode work                                        |
| `agents-building`                                | Building agents: prompts, tools, skills, MCP, evals         |
| `agentic-workflows`, `agentic-workflow-designer` | Only if you adopt GitHub Agentic Workflows (`gh aw`)        |

`make agents-link` symlinks `.claude/skills` and `.agents/skills` to this directory; `make agents-check`
validates frontmatter (`name` equals the directory, single-line `description`) and that `CLAUDE.md` imports
this file.

## Customizing a generated repository

1. Fill `README.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, `LICENSE`, `.github/CODEOWNERS`.
2. Run `.github/scripts/bootstrap-repo.sh`, then set `AUTOMATION_APP_ID` and `AUTOMATION_APP_PRIVATE_KEY`
   (see `.github/WORKFLOW.md`, "Secrets").
3. Run `make dependabot` once the first stack manifest exists.
4. Delete skills and `.env.example` sections for stacks you do not use.
5. Replace the "template" wording in this file with the real product description.

## API guides and QA cleanup

Start with the [API guide](https://docs.exegia.co/api). Keep examples aligned with
`contracts/openapi.json`; a local dummy service token never replaces a Supabase user
session. Use dedicated accounts and synthetic corpora for hosted QA. Record exact
fixture IDs before writes, delete through the product API, verify the receipt,
retire temporary accounts/sessions, and remove only run-specific credential files.
Keep sanitized evidence and report incomplete cleanup. Preserve production audit
history and permanent server configuration. See [QA testing](https://docs.exegia.co/core/qa-testing).

Fresh local Supabase setup uses the [bootstrap guide](https://github.com/exegia/corpora-data/blob/dev/supabase/bootstrap/README.md):
apply its guarded baseline only to an empty disposable project, use the documented
ordered sync for later migrations, and explicitly enable RLS in new migrations.
The baseline must never be applied to the existing hosted database. Upgrade that
database one reviewed migration at a time as the guide describes, never with
`supabase db push --include-all`.
AI working drafts need `20261120090000_working_draft_registry.sql` and a private
`corpus-ai-drafts` bucket (the local initializer creates it); never replay the
legacy `20261115042900` draft registry.

The Thread persistence workflow runs the draft and thread lifecycle tests with a
fresh local Supabase stack, including owner isolation, message retries, restart
and session revocation. Its setup uses the reviewed baseline and forward migrations.

Database migrations and fresh-install tooling live in [corpora-data](https://github.com/exegia/corpora-data). For database integration tests, check out the commit named in `.corpora-db-revision` and set `CORPORA_DB_ROOT` to that checkout. Thread CI reads that revision with a read-only GitHub App token, installs dependencies (corpora-core included) through the `setup` action, and tests against a disposable Supabase instance. To verify a production release, run `gh workflow run ai-threads.yml --ref main`.

Exercise EPUB sidecar changes with the [local handoff test](README.md#local-epub-handoff) against the pinned schema and its private `epub-sidecar-bundles` bucket.
