# Core migration release and rollback

> Historical cutover record. The production host now belongs directly to `corpora-api`. Use the current [deployment instructions](../README.md#deploying) for routing changes.

The Corpora API owns `https://api.exegia.co/v1/*`. Its production contract is [the versioned OpenAPI](https://api.exegia.co/v1/openapi.json). The unversioned OpenAPI and the 14 operations under `/convert` belong to the existing service. This release changes neither the domain owner nor the routing rules. The [Core guide](https://docs.exegia.co/core) and [CLI guide](https://docs.exegia.co/cli) include request and response examples.

## Scope and release evidence

The [frozen inventory](https://github.com/exegia/corpora-core/blob/16a7cc8bf08f4b51ff618d90fd17eac3d23a5828/contracts/legacy-api/operations.json) has 63 migration entries. Of these, 45 retain their proposed method and path, 15 map to managed corpus or project operations, and three C-USX exchange operations are retired. The exact-path count includes the reserved chat operation. The published contract covers additional operations, including confirmation, recovery and access management. The [endpoint directory](https://docs.exegia.co/api/endpoints) links each operation to its schema.

| Area | Behavior verified and evidence |
| --- | --- |
| Identity and ingestion | New requests carrying a user token must pass the active-session check. Anonymous public corpus reads and service credentials have separate admission rules. The [ingestion verification](https://github.com/exegia/corpora-api/issues/8) records owner isolation, retries and persisted results. |
| Managed storage | Supabase tracks identity, visibility and the unique repository link. Hugging Face stores each corpus in a private repository. Public reads pass through the API. The filename storage adapter depends on its own configured backend. Use the managed corpus workflow for new integrations. [Create, import, publish and delete](https://github.com/exegia/corpora-api/issues/10) |
| Content and editing | Complete-section fallback retains source words. Node edits and restore require the expected version and commit. Stale writes conflict. [Corpus reads](https://github.com/exegia/corpora-core/issues/43) · [Edits and restore](https://github.com/exegia/corpora-core/issues/44) |
| References and projects | Version-pinned references reject ambiguous shortcuts. Project membership controls selection, retrieval, discovery, and reference exchange. Use project JSON import/export. [References](https://github.com/exegia/corpora-core/issues/45) · [Project QA](https://github.com/exegia/corpora-core/issues/47) · [C-USX retirement](https://github.com/exegia/corpora-core/issues/49) |
| Drafts and curation | Draft creation checks the conversion's owner and archive. Threads belong to their owner. Applying or undoing a suggestion creates an attributed version. Corpus-wide changes require separate confirmation for apply and undo. Chat intentionally returns 501. [Signed-in draft QA](https://github.com/exegia/corpora-core/issues/51) · [Thread and chat contract](https://github.com/exegia/corpora-api/issues/12) · [Mutation and cleanup receipt](https://github.com/exegia/corpora-core/issues/52#issuecomment-7448750568) |

These links record stateful QA on the releases named in each ticket. The [release ticket](https://github.com/exegia/corpora-api/issues/13) records the tests repeated for this release.

## Verify a deployment

1. Capture the production deployment IDs for **corpora-api** and **corpora-api-docs** separately. The root `api.exegia.co` alias belongs to the existing service. Inspect the API's versioned destination and verify it also through the public hostname.
2. Compare parsed JSON from `GET /v1/openapi.json` with `docs/openapi.json` from the release tag. Check the health response, credential requirements and payload examples on `/core` and `/cli`. The OpenAPI info version describes the contract and does not identify the deployed Git commit.
3. Run the unit and opt-in integration checks appropriate to a changed handler. For hosted stateful QA use the [fixture and cleanup procedure](https://docs.exegia.co/core/qa-testing). Distinguish production observations, earlier receipts, and local tests in the release ticket.

## Roll back

1. Identify the failing project and capture its current production deployment ID, its previous known-good deployment ID, the Git SHAs and any accepted operation IDs. The API and docs have independent deployments.
2. From the affected Vercel project, use **Deployments → select the known-good deployment → Instant Rollback**. Confirm its project and target before moving traffic. A docs-only rollback moves only the docs project. For an API regression, verify that the rollback candidate enforces current authorization on every affected user route. If it lacks that control, contain affected traffic and roll forward with a corrected build before reopening it.
3. Preserve Supabase migrations, journal rows, operation IDs, immutable objects and Hub commits. An app rollback keeps accepted writes. Reconcile an uncertain operation against its recorded ID before retrying it. No database rollback or edge routing change accompanies this release.
4. Recheck the versioned health, schema, private read and sign-out behavior, both public docs pages and the unversioned service's OpenAPI. Record the serving deployments and results in the release ticket.

## Frozen operation map

The first column names the frozen route without the `/v1` prefix. The second identifies the versioned route or its disposition. Filename adapter availability depends on deployment configuration.


| Frozen method and path | Current method and path |
| --- | --- |
| `GET /capabilities` | `GET /v1/capabilities` |
| `GET /health` | `GET /v1/health` |
| `POST /validate` | `POST /v1/validate` |
| `POST /ingest` | `POST /v1/ingest` |
| `GET /ingest/{job_id}` | `GET /v1/ingest/{job_id}` |
| `GET /ingest/{job_id}/download` | `GET /v1/ingest/{job_id}/download` |
| `GET /storage` | `GET /v1/storage` |
| `GET /storage/{filename}` | `GET /v1/storage/{filename}` |
| `GET /storage/{filename}/download` | `GET /v1/storage/{filename}/download` |
| `POST /storage` | `POST /v1/storage` |
| `DELETE /storage/{filename}` | `DELETE /v1/storage/{filename}` |
| `GET /storage/{filename}/content` | `GET /v1/storage/{filename}/content` |
| `GET /storage/{filename}/index` | `GET /v1/storage/{filename}/index` |
| `GET /storage/{filename}/manifest` | `GET /v1/storage/{filename}/manifest` |
| `GET /storage/{filename}/nodes/{node}` | `GET /v1/storage/{filename}/nodes/{node}` |
| `GET /storage/{filename}/sections` | `GET /v1/storage/{filename}/sections` |
| `PATCH /storage/{filename}/manifest` | `PATCH /v1/corpora/{corpus_id}/manifest` |
| `PATCH /storage/{filename}/nodes/{node}` | `PATCH /v1/corpora/{corpus_id}/nodes/{node}` |
| `POST /storage/{filename}/restore` | `POST /v1/corpora/{corpus_id}/versions/{sequence}/restore` |
| `GET /storage/{filename}/versions` | `GET /v1/storage/{filename}/versions` |
| `POST /refs` | `POST /v1/refs` |
| `GET /refs/resolve` | `GET /v1/refs/resolve` |
| `GET /refs/shortcode` | `GET /v1/refs/shortcode` |
| `POST /refs/shortcode` | `POST /v1/refs/shortcode` |
| `POST /linking/{space_id}/references` | `POST /v1/projects/{project_id}/references` |
| `GET /linking/{space_id}/references/{reference_id}` | `GET /v1/projects/{project_id}/references/{reference_id}/history` |
| `POST /linking/{space_id}/references/{reference_id}/{action}` | `POST /v1/projects/{project_id}/references/{reference_id}/{action}` |
| `POST /linking/{space_id}/browser-selection` | `POST /v1/projects/{project_id}/browser-selection` |
| `POST /linking/{space_id}/export` | `POST /v1/projects/{project_id}/references/export` |
| `POST /linking/{space_id}/publication/{reference_id}/{action}` | `POST /v1/projects/{project_id}/references/{reference_id}/{action}` |
| `POST /linking/{space_id}/retrieve` | `POST /v1/projects/{project_id}/references/{reference_id}/retrieve` |
| `POST /linking/{space_id}/discoveries` | `POST /v1/projects/{project_id}/discoveries` |
| `GET /linking/{space_id}/discoveries/{discovery_id}` | `GET /v1/projects/{project_id}/discoveries/{discovery_id}` |
| `POST /linking/{space_id}/discoveries/{discovery_id}/{action}` | `POST /v1/projects/{project_id}/discoveries/{discovery_id}/{action}` |
| `POST /linking/{space_id}/conversion-events` | Retired C-USX exchange |
| `POST /linking/{space_id}/export-cusx` | Retired C-USX exchange |
| `POST /linking/{space_id}/import` | `POST /v1/projects/{project_id}/references/import` |
| `POST /linking/{space_id}/import-plan` | `POST /v1/projects/{project_id}/references/import-preview` |
| `POST /linking/{space_id}/scholarly-conversion-events` | Retired C-USX exchange |
| `GET /ai/providers` | `GET /v1/ai/providers` |
| `POST /ai/validate` | `POST /v1/ai/validate` |
| `GET /ai/drafts` | `GET /v1/ai/drafts` |
| `POST /ai/drafts` | `POST /v1/ai/drafts` |
| `GET /ai/drafts/{draft_id}` | `GET /v1/ai/drafts/{draft_id}` |
| `GET /ai/drafts/{draft_id}/archive` | `GET /v1/ai/drafts/{draft_id}/archive` |
| `GET /ai/drafts/{draft_id}/content` | `GET /v1/ai/drafts/{draft_id}/content` |
| `GET /ai/drafts/{draft_id}/index` | `GET /v1/ai/drafts/{draft_id}/index` |
| `GET /ai/drafts/{draft_id}/manifest` | `GET /v1/ai/drafts/{draft_id}/manifest` |
| `GET /ai/drafts/{draft_id}/nodes/{node}` | `GET /v1/ai/drafts/{draft_id}/nodes/{node}` |
| `GET /ai/drafts/{draft_id}/sections` | `GET /v1/ai/drafts/{draft_id}/sections` |
| `GET /ai/drafts/{draft_id}/versions` | `GET /v1/ai/drafts/{draft_id}/versions` |
| `POST /ai/chat` | `POST /v1/ai/chat` (reserved, HTTP 501) |
| `GET /ai/threads` | `GET /v1/ai/threads` |
| `POST /ai/threads` | `POST /v1/ai/threads` |
| `GET /ai/threads/{thread_id}` | `GET /v1/ai/threads/{thread_id}` |
| `GET /ai/threads/{thread_id}/messages` | `GET /v1/ai/threads/{thread_id}/messages` |
| `POST /ai/threads/{thread_id}/messages` | `POST /v1/ai/threads/{thread_id}/messages` |
| `POST /ai/threads/{thread_id}/sections` | `POST /v1/ai/threads/{thread_id}/sections` |
| `GET /ai/threads/{thread_id}/suggestions` | `GET /v1/ai/threads/{thread_id}/suggestions` |
| `GET /ai/changes` | `GET /v1/ai/changes` |
| `POST /ai/changes/{change_id}/undo` | `POST /v1/ai/changes/{change_id}/undo` |
| `POST /ai/suggestions/{suggestion_id}/apply` | `POST /v1/ai/suggestions/{suggestion_id}/apply` |
| `POST /ai/suggestions/{suggestion_id}/reject` | `POST /v1/ai/suggestions/{suggestion_id}/reject` |
