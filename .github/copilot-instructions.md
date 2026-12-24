# Copilot instructions

Full rules are in [`AGENTS.md`](../AGENTS.md); this is the short form. This repository is
Corpora API: FastAPI and FastMCP over the `corpora-core` JSON-lines executable, plus
bounded TEI, EPUB, and PDF conversion uploads. The API uses Vercel's container runtime;
[corpora-docs](https://github.com/exegia/corpora-docs) publishes the API guides.
`.corpus` archives (up to 200 MB) go to Storage through `POST /v1/corpus-uploads` signed URLs; `POST /v1/validate` and imports take an `upload_id` with verified user JWT auth and run only Core's bounded preflight (`corpus_validate.preflight_archive`, with the upload's filename as `name`, so a `.zip` is checked as raw Text-Fabric). An import then streams the stored archive unchanged from Storage to the corpus's private Hub repo as one LFS file (`corpus_hub_stream.py`), never unpacking or loading it; the upload stays `unverified` until the client reports a full load.
For a replacement archive, send both `expected_sequence` and `expected_parent_sha`
with the metadata revision. The version import uses the service-only uploaded
version RPC. Verify an uncertain upload through LFS metadata and the commit parent.
Server-side archive edits, version restores, inline version saves, `POST /v1/storage`,
and `POST /v1/checks/text-fabric` are retired; `storage_detail` reads `manifest.yml`
and `history.yml` through bounded HTTP range reads. Working-draft AI suggestions
(`suggestion_archive.py`) remain a bounded 3 MB path pending a CLI-migration decision.
The local validator invokes `CORPORA_VALIDATE_BIN`; client paths and legacy job IDs are not valid
hosted targets.

Place new conversion and CPU- or GPU-intensive validation in the local CLI sidecar. Keep authenticated job status, progress, and validation-result endpoints in the API.

## Commands (run from the repository root)

| Task                           | Command                                                        |
| ------------------------------ | -------------------------------------------------------------- |
| Check tools / first-time setup | `make doctor` / `make setup`                                   |
| Format and autofix             | `make fmt`                                                     |
| Lint, types, tests, build      | `make lint-check`, `make typecheck`, `make test`, `make build` |
| End-to-end tests               | `make e2e`                                                     |
| Everything CI runs on a PR     | `make ci`                                                      |
| Test the repo's own automation | `make selftest`                                                |
| Validate skills / instructions | `make agents-check`                                            |
| Scan for secrets               | `make secrets-scan`                                            |

After changing routes or models, run `uv run python scripts/export_openapi.py` and commit `contracts/openapi.json`.
Consult the [API documentation](https://docs.exegia.co/api) when working in this repository. Whenever a new feature merges to production, update the API section in [corpora-docs](https://github.com/exegia/corpora-docs) with the shipped behavior and examples. Link the docs change to the production merge and verify the published page.
The container serves `api.exegia.co` directly. REST and MCP clients use the versioned paths.
Override a task with `<TASK>_CMD`, e.g. `make test TEST_CMD="..."`.
`copilot-setup-steps.yml` prepares the same toolchains for the coding agent.

## Conventions

- **Branches:** `<type>/<slug>` with type `feat|fix|chore|docs|ci|refactor|test|perf|build|style|revert|ai`,
  opened as PRs into `dev` (the default branch). Promotion: `dev` -> `next` -> `release/vX.Y.Z` -> `main`.
  Multiple feature branches require related work in a dependent PR stack; otherwise merge the current feature into `dev` before starting another.
- **PR titles:** Conventional Commits, `feat(scope)!: summary`. They set the SemVer bump (`!` major,
  `feat` minor, else patch). Do not edit versions, tags or `CHANGELOG.md` by hand.
- **Release changelog:** the generator must leave no trailing blank line; run `make selftest` after edits.
- **Release assets:** build `dist/` before `tag-release`; it attaches assets during release creation.
  Skip promotion when `dev` and `next` have the same tree.
- **Workflows:** `.github/workflows/*.yml` are plain workflows; steps call `make` targets. Pin third-party
  actions to a commit SHA with a version comment. Keep jobs least-privilege.
- **Docs move with automation:** update `AGENTS.md`, `README.md`, and `.github/WORKFLOW.md` in the same PR.
- **Shared automation stays reusable:** keep API and docs specifics in product code and guidance.
- **Skills:** `.github/skills/<name>/SKILL.md`, frontmatter `name` equal to the directory and a one-line
  `description`. `make agents-check` enforces it.

## Secrets

- Never commit credentials, tokens or keys, including in tests, fixtures, docs and examples.
- Real values belong in `.env` (gitignored); commit `.env.example` with `REPLACE_ME` placeholders.
- `gitleaks` runs as a pre-commit hook and as the required `Secret Scan` workflow. Never use
  `--no-verify`; if it fires, remove the secret and rotate it.
- Do not commit `.claude/`, `.agents/`, `.codex/`, `.worktrees/` or workflow logs.
- `corpora-core` is private: CI reads it through the `setup` action's read-only App token. Never put a
  core token in a URL, a Dockerfile or a committed file, and keep the shared uv cache off.
- The container starts from `core:<core commit>`, built by `core-image.yml` from `Dockerfile.core`. Run
  that workflow for a new core commit before pinning it. It also starts the API image and checks
  `/v1/health`; preview URLs answer 404 by design, so do not use them to test a container.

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

Exercise EPUB sidecar changes with the [local handoff test](../README.md#local-epub-handoff) against the pinned schema and its private `epub-sidecar-bundles` bucket.
