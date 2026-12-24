# Corpora API

FastAPI and FastMCP interfaces for [corpora-core](https://github.com/exegia/corpora-core). Text checks call the Rust project's supported `corpora-text-check` executable. Conversion requests call the core project's TEI, EPUB, and PDF converter packages and return their source-preserving bundles.

New conversion and compute-intensive validation run in the local CLI sidecar. The API authenticates requests and records job progress and validation results. See the [backend project brief](https://docs.exegia.co/backend) for repository responsibilities.

## What is exposed

| REST operation | MCP tool | Core operation |
| --- | --- | --- |
| `POST /v1/checks/structure` | `check_xml_structure` | Strict XML check and source-bound diagnostics |
| `POST /v1/checks/tei-metadata` | `check_tei_purpose` | TEI date and primary identifier policy |
| `POST /v1/language/detect` | `detect_text_language` | Language evidence and dictionary selection |
| `POST /v1/checks/spelling` | `check_text_spelling` | Optional installed-dictionary spelling report |
| — | `check_text_fabric_archive` | Legacy MCP bounded static WARP preflight for a TF ZIP (`POST /v1/checks/text-fabric` is retired; use `POST /v1/validate` on a stored upload) |
| `POST /v1/validate` | — | User-authenticated bounded preflight of a stored corpus upload |
| `POST /v1/ingest` | — | User-authenticated document ingestion to a schema-validated Context Fabric v1 graph |
| `GET /v1/storage`, `GET /v1/storage/{filename}`, `GET /v1/storage/{filename}/download`, `GET /v1/storage/{filename}/manifest`, `GET /v1/storage/{filename}/versions`, `GET /v1/storage/{filename}/index`, `GET /v1/storage/{filename}/sections`, `GET /v1/storage/{filename}/content`, `GET /v1/storage/{filename}/nodes/{node}` | — | User-authenticated archive metadata (ranged reads for `manifest.yml` / `history.yml`), bytes, Text-Fabric structure, passages, and node detail |
| `DELETE /v1/storage/{filename}` | — | Delete a stored archive (`POST /v1/storage` is retired; use `/v1/corpus-uploads` and `/v1/corpora/{id}/imports`) |

| Conversion endpoint | Result |
| --- | --- |
| `POST /v1/conversions/tei-to-tf` | TEI source, Text-Fabric features, manifest and checksums |
| `POST /v1/conversions/epub-to-tf` | EPUB source, assets, Text-Fabric features and manifest |
| `POST /v1/conversions/pdf-to-tf` | Score-gated PDF extraction, TEI, Text-Fabric and review report |

`GET /v1/health` reports API process health. `GET /v1/capabilities` publicly reports whether a service token is required and whether the configured Hub backend has a separate write credential. `GET /v1/openapi.json` is the exact schema used by the [Fumapress docs](https://docs.exegia.co/api); the API tools are mounted at `/v1/mcp/`. The existing `api.exegia.co` service keeps its routes outside `/v1/*`.

The MCP server also advertises a `text_fabric_checker` prompt for a host agent and the legacy `check_text_fabric_archive` tool (base64 ZIP, 3 MB limit). The REST endpoint `POST /v1/checks/text-fabric` is retired in favor of `POST /v1/validate` on a stored upload. A `passed` result from the MCP checker is a **static WARP preflight only**; use a real Text-Fabric/Context-Fabric load and source comparison for full validation. The local `text-fabric-validator` skill is not bundled in this service because its redistribution license is unspecified.

The CLI's structural operation uses the core default XML options. TEI-specific `StructuralOptions` from the Rust library are not available through that CLI, so this API does not claim to perform a full TEI structural validation. A nonblocking report does not establish schema validity or conversion success. The service never applies suggestions to source text.

The spelling response keeps its existing flat `start` and `end` fields. The API validates those Unicode scalar offsets with the generated `corpora-schema-types` `TextRange` model from the same pinned core commit used by `Dockerfile.vercel`. Update the Git revision in `pyproject.toml` and `CORPORA_CORE_REF` together when adopting a new core contract. `corpora-core` is private, so installing needs read access to it; CI gets it from the automation App (see `.github/WORKFLOW.md`, "Secrets and variables").

### Corpus uploads up to 200 MB

Vercel caps function request bodies at about 4.5 MB, so `.corpus` archives never pass
through the API. A client uploads an archive in three steps, with a verified Supabase
user access token:

1. `POST /v1/corpus-uploads` with `filename` (`.corpus` or raw Text-Fabric `.zip`),
   `size` in bytes and lowercase hex `sha256`. The API records the upload, chooses the
   object path `<user id>/<upload id>.<format>` in the private `corpus-uploads`
   bucket, and returns `upload_url`, a Supabase Storage signed upload URL. An owner can
   have ten open uploads; each expires after 24 hours unless it is used.
2. `PUT` the exact bytes to `upload_url` with `Content-Type: application/octet-stream`
   or `application/zip`. The URL accepts one upload and refuses to overwrite.
3. `POST /v1/corpus-uploads/{upload_id}/complete`. The API streams the stored object
   in chunks, never holding it in memory or `/tmp`, and checks its size and SHA-256. A
   mismatch rejects the upload (422) and deletes the object.

Archives follow Core's limits from `corpus_validate.validator`: 200 MB archive, 1.5 GB
unpacked, 3,000 files and 6,000,000 nodes. `GET /v1/corpus-uploads/{upload_id}`
returns the record. Creating an upload also sweeps a small batch of rejected,
consumed and expired uploads, deleting their objects through the Storage API
(corpora-data's `corpora_corpus_upload_sweep`). The records, bucket and states come from
corpora-data `20261216090000_corpus_uploads.sql`.

Full validation (the Text-Fabric and Context-Fabric loads) runs on the user's machine.
The server runs only Core's bounded preflight of the stored object, without unpacking
it, through HTTP range reads from Storage. A passed preflight makes the upload
`unverified`; `POST /v1/corpus-uploads/{upload_id}/verified` records a first
successful full load and makes it `verified`. The preflight is Core's
`corpus_validate.preflight_archive(stream, size, name=...)` (exegia/corpora-core#230).
It reads only the zip central directory, `manifest.yml`, `history.yml` and `otype.tf`,
and reports the checks `archive_size`, `central_directory`, `members`, `layout`,
`manifest`, `history` and `node_limit`. The upload's filename is passed as `name`: a
`.corpus` must have the `corpora/` + `manifest.yml` + `history.yml` layout that Core's
build writes, and a `.zip` is checked as a raw Text-Fabric zip (`manifest` and `history`
are `null`).

`POST /v1/validate` takes `{"upload_id": ...}` for a completed upload owned by the
caller and returns Core's preflight verdict: `upload_id`, `filename`, `valid`,
`verification`, `reasons` and `checks`. A failed preflight returns 200 with
`valid: false` and rejects the upload. Multipart archives, server paths, loaded corpus
names and conversion job IDs are not accepted.

`POST /v1/ingest` accepts one multipart `file` plus optional `name`, `language` (BCP 47, default `und`), and `corpus_id` (UUID). UTF-8 `.txt` is the first hosted format: its exact decoded text is preserved in one fragment under a document root and block node. PDF, DOCX, PPTX, HTML, and Markdown require an optional Docling Python worker; without it, those uploads return 503. Unsupported formats return 415, invalid inputs 422, and uploads over 3 MB return 413. Ingestion finishes and its graph is stored before the 202 response; `GET /v1/ingest/{job_id}` polls the saved job and `GET /v1/ingest/{job_id}/download` returns `graph.json`. The result is capped at 4 MB. All three routes require a verified Supabase user token; another user's job returns 404.

Ingestion uses the private `conversion_jobs` PostgREST table and result bucket. Set `SUPABASE_URL` or `PROJECT_REF`, `SUPABASE_INGEST_API_KEY` (a publishable gateway key), and `SUPABASE_JOBS_BUCKET=conversion-jobs`. The API forwards the verified signed-in user's token to Supabase only during the request; row-level policies restrict jobs, retry reservations, and graph objects to their owner. Graphs are stored at `conversion-jobs/{user_id}/{job_id}.graph.json`. A user can write their own allowed objects and rows directly, so stored graphs are revalidated when read. Each ingestion request checks that the user session remains active; the jobs, reservation, and Storage policies also enforce that check. If the session check is unavailable the API returns 503. A session revoked during an already-running operation may take effect only on a subsequent database statement. A token expiring during an operation can be refreshed and the request retried. The optional Docling worker runs in a separate Python environment with this API package and `corpora-admin[docling]` installed; point `CORPORA_INGEST_WORKER_PYTHON` to that interpreter. Worker output is revalidated against the pinned Context Fabric v1 JSON Schemas from `corpora-schema-types` before storage.

Clients can send `Idempotency-Key` with an ingestion request and reuse it for an exact retry; keys are scoped to the signed-in user, must contain 1–128 visible ASCII characters, and return 409 when reused with different input. This requires the `corpora_ingest_requests` migration and owner-scoped reservation SELECT/INSERT policies. Use a new key for a new operation; an absent key creates a new job on each request.

Reservations are retained indefinitely for this release so an old retry cannot silently create a duplicate job. They contain the owner, hashes, job ID, and creation time, not the source document or raw key. There is no background cleanup or automatic retry: abandoned reservations remain until the same user retries the same file, filename, options, and key. If only the reservation exists, that retry runs ingestion again; if a valid graph was stored but its job row was not, it finishes the job from that graph. An invalid or inaccessible stored graph fails closed and requires investigation. Reservations and abandoned graph objects consume storage, so monitor their growth; do not delete reservations without a separate retention policy that accounts for late retries and in-flight work.

Storage uses `STORAGE_BACKEND=huggingface` by default, matching the current legacy `/storage` deployment. Set `HF_STORAGE_REPO`, `HF_STORAGE_REPO_TYPE` (`bucket`, `model`, `dataset`, or `space`), and `HF_TOKEN` for private reads. Hub publishing and deletion require a separate, write-scoped `HF_STORAGE_WRITE_TOKEN`; the read token is never used for writes. Publishing uses a conditional Hub commit to prevent concurrent overwrites. Hub buckets remain readable but do not support publishing because their upload API has no equivalent conditional commit. `STORAGE_BACKEND=supabase` uses the existing private `SUPABASE_STORAGE_BUCKET` with `SUPABASE_SERVICE_ROLE_KEY` and `SUPABASE_URL` or `PROJECT_REF`. A verified Supabase user JWT is required on every storage route. Publishing accepts only a completed `/convert` `job_id` owned by the caller; the API fetches and revalidates its private stored archive. It never accepts a server path. Hub archives are shared, while Supabase objects are addressed only at `{verified-user-id}/{filename}`. A delete is audit-logged with the verified user ID. List and inspect return the legacy `filename`, `size_bytes`, `repo_id`, and `url` fields, and download streams bytes without staging on the API server. Manifest, index, section, content, node, and version-history reads fetch only the verified owner's archive, read it with the packaged Context-Fabric cache, and keep no cross-request cache. Missing configuration returns 503, a missing archive or reference returns 404, corrupt archives return 422, and an upstream storage failure returns 502.

The `corpora_corpus_metadata` migration and Python registry implement the
chosen per-corpus model: Supabase stores metadata, ownership, a unique Hub
repository identifier and revision; the configured Hub organization owns the
actual corpus files. The server generates a stable repository identifier from a
caller-stable corpus UUID. Records begin in `provisioning`; this component does
not create a Hub repository, prove that it is private, or mark it ready by itself.
The creation routes described below require a verified live session. Browser roles
have no direct table access. `CORPORA_SUPERADMIN_USER_ID` is a server-controlled
user UUID, never a user-editable profile field. Review the migration, session
enforcement, Hub provisioning and namespace before enabling this registry; the
API does not apply its migrations.
The internal registry can update title, description, language and structured
properties with a revision check; properties are replaced as one object. It
does not expose these edits through an API or enforce a live session itself.
Properties are user-editable metadata and must not determine authorization.
An unwired session-bound registry uses the same database transaction for the
session lock and metadata reservation, updates, or reads. A private, fixed-SQL
session guard runs with the Supabase `postgres` role's existing session-table
privileges. The API role receives only permission to call the guard, not to
read or change sessions. It must verify JWT claims before invoking the guard;
the function cannot authenticate supplied claims. The metadata and provision
write boundaries still require separate review and grants. These adapters do
not apply migrations. A lost commit response can leave the caller
uncertain whether an update committed, so callers must reload before retrying.
Provisioning admission and outcome recording use private fixed-SQL functions:
the API gets execute permission but no direct provisioning-operation or bootstrap
write grant. Owner access is checked against the metadata, while superadmin
identities come from a private database table managed by the database administrator,
not user-editable claims. Before enabling it, configure that table consistently
with `CORPORA_SUPERADMIN_USER_ID`. These functions trust the server's verified
claims and Hub attestation; they are not accessible to browser roles.

`POST /v1/corpora` accepts `{"id":"<client-generated UUID>","title":"My corpus"}`
with a Supabase user bearer token. Keep the same UUID and title when retrying.
The API atomically reserves owner-bound metadata and claims one creation attempt,
then creates a private dataset at the server-selected organization and verifies
its identity, privacy and observed commit before recording the bootstrap receipt.
A confirmed first creation returns 201; a completed retry returns 200; a pending
attempt returns 202. Reusing the UUID with different input or another owner returns
409. `GET /v1/corpora/{id}` returns the current state to its owner or configured
superadmin; other users receive 404. Responses use `Cache-Control: no-store`.

Enable only after applying the metadata, content-version, restricted-session,
restricted-provisioning and `corpus_creation_rpc` migrations. Set
`CORPORA_CORPUS_CREATION_ENABLED=1`, `HF_CORPUS_ORGANIZATION`, a dedicated
server-only `HF_CORPUS_PROVISION_TOKEN`, `SUPABASE_SERVICE_ROLE_KEY`, and
`SUPABASE_URL` or `PROJECT_REF`, plus the normal JWT issuer/JWKS configuration.
The public RPC wrappers are executable only by `service_role`; privileged SQL
stays in the private session-guard schema. JWT signature verification happens in
the API before any claims reach these functions.

New requests after logout are rejected. A creation admitted before logout may
finish after it. A lost admission response never authorizes another Hub call.
Ambiguous remote results return 503 and remain pending or
`needs_reconciliation`; check the GET route and investigate the exact operation
instead of automatically retrying creation or adopting an existing repository.
There is no background retry or automatic reconciliation. `repository_created`
means the private repository and bootstrap receipt exist; it does not mean that
corpus content has been uploaded or validated, or that the corpus is public.
The database metadata remains `provisioning` until a validated initial import
completes. Later sensitive operations must recheck Hub privacy.

The opt-in `tests/api/test_corpus_creation_supabase.py` test runs against an empty
disposable local Supabase stack (`CORPORA_TEST_LOCAL_SUPABASE=1` with `API_URL`,
`DB_URL`, `ANON_KEY`, `PUBLISHABLE_KEY` and `SERVICE_ROLE_KEY`). It uses real Auth, PostgREST and SQL
permissions with simulated Hub calls, and removes its fixture schema and users.

After applying `corpus_metadata_api`, `GET /v1/corpora` lists the signed-in
owner's summaries in corpus-UUID order. Use `limit` (1–100) and the returned
`next_cursor` as `after` for pagination. A server-configured superadmin may
select another `owner_id`; other users cannot enumerate that owner's records.
`GET /v1/corpora/{id}/metadata` returns the title, description, language,
properties, revision and timestamps without exposing the backing repository.
`PATCH /v1/corpora/{id}/metadata` accepts `expected_revision` and the fields to
change. A stale revision returns 409, a foreign/missing corpus returns 404,
and an invalid edit returns 422. Properties replace the complete JSON object;
description and language may be cleared with null. All three routes verify the
live session in the database and use `Cache-Control: no-store`.
The original creation title is retained independently of editable metadata, so
an identical creation retry still resolves after a title edit. Creation-status
responses report that original title; the metadata route returns the current one.
After applying `corpus_initial_import`, an owner or configured superadmin can
upload initial content with `POST /v1/corpora/{id}/imports`. Send JSON with
`operation_id` (a new client UUID), `expected_revision` (the current metadata
revision), and `upload_id` (a completed `.corpus` upload, see "Corpus uploads up to
200 MB"). The API preflights the upload if needed, then streams the stored archive,
unchanged, from Supabase Storage to the corpus's private Hugging Face repository as one
file, `.corpora/source.corpus`. The server never unpacks it and never runs a
Text-Fabric or Context-Fabric load, on the server or on Hugging Face; the upload stays
`unverified` until the client reports a full load with
`POST /v1/corpus-uploads/{upload_id}/verified`. The upload becomes `consumed` once its
import completes; retrying with the same operation returns that import. An archive that
fails the preflight returns 422 and the upload is rejected.
The API checks the live session before validation and again when admitting the
operation. Omit the parent fields only for an initial import into an empty corpus.
After migration `20261224170000_uploaded_corpus_versions`, send both
`expected_sequence` and `expected_parent_sha` from the version being edited
to append a version to the same corpus. The transaction checks that head and
metadata revision, returning 409 on conflict. A successful receipt reports
the next sequence. Inspect uncertain operations with
`GET /v1/corpora/{id}/imports/{operation_id}`. For a new version, use
`POST /v1/corpora/{id}/edits/{operation_id}/reconcile` to check publication
without sending the archive again. An operation already admitted before logout may finish.

The import worker reads the stored object once, through one streaming HTTP range
request at a time, and sends it to the Hub's LFS storage: nothing is held in memory
beyond a 1 MiB network chunk and nothing is written to `/tmp`. `huggingface_hub`
would hash a file object in full before uploading it and its Xet path accepts only
paths and bytes, so the worker gives the SDK the size and SHA-256 that the upload's
`complete` step already checked and forces the LFS protocol (single part or
multipart). The worker hashes what it streams and refuses to commit unless the bytes
match. It commits the object to `.corpora-staging/<operation>/<claim>.corpus` on
`corpora-stage-<operation>`, reads the Hub's LFS pointer back, and only then persists
the publication claim. The retained branch `corpora-op-<operation>` then gets one
commit that copies that LFS object to `.corpora/source.corpus` and adds
`.gitattributes`; no bytes move again. After the branch, the commit's parent and both
LFS pointers (size and SHA-256) are read back, one database transaction records
version 1, advances the head, and marks metadata `ready`. This does not make the corpus public or expose its Hugging Face repository.
A confirmed first import returns 201. An identical completed retry returns 200;
an existing in-flight or uncertain operation returns 202 without dispatching
another worker. Changed input or revision for the same UUID returns 409.
`GET /v1/corpora/{id}/imports/{operation_id}` reads the durable status for the
owner or superadmin; foreign or missing operations return 404. Responses are
`Cache-Control: no-store` and never contain storage credentials or repository IDs.

There are two local worker slots. A streamed import or version-upload worker has a
240-second deadline, below the function's `maxDuration`; a 200 MB upload needs under
1 MB/s end to end to fit. Server-side inline edits (`PATCH /manifest`, `PATCH /nodes/{node}`),
version restores (`POST /versions/{sequence}/restore`), and inline version saves are
retired; edit locally and upload a new version through `/v1/corpus-uploads` and
`POST /v1/corpora/{id}/imports` with `expected_sequence`, `expected_parent_sha` and
`expected_revision`. Working-draft AI suggestion edits (`suggestion_archive.py`) remain
bounded to 3 MB pending a decision on moving them to `corpora-cli`.
corpora-data's import records still cap `archive_size` at 3,000,000 bytes, so a larger
import fails at admission with 503 until corpora-data raises that limit. Lost admission
acknowledgements, capacity exhaustion, and uncertain worker outcomes return 503;
check the operation status using the same UUID. Git branch creation and commit
publication are not automatically redispatched. The SDK may retry content-addressed
LFS transfers. An uncertain operation blocks a new import. After applying
`uncertain_import_recovery`, the owner or superadmin can POST to
`/v1/corpora/{id}/imports/{operation_id}/reconcile`: an unstaged operation can
be safely marked failed, while a staged operation completes only after its
published candidate is verified from the Hub's LFS pointers and commit parent,
without downloading the archive. Unavailable or ambiguous evidence leaves the
operation uncertain; reconciliation never redispatches a Hub write. If the
operation branch exists but still points to its original parent, the owner or
superadmin can explicitly POST to `/v1/corpora/{id}/imports/{operation_id}/resume`.
The retry copies the same staged LFS object with a Git parent check, so a changed
branch cannot be overwritten. Completion still requires the same read-back.

`GET /v1/corpora/{id}/versions` lists immutable content versions for the owner
or configured superadmin with a live session. Results are newest first; `limit`
is 1–100 and `next_before` can be passed as `before` for the next page. A
missing, deleted or unauthorized corpus returns 404. Version history remains
editor-only even when the corpus itself is public.

After applying `corpus_access_lifecycle`, `PATCH /v1/corpora/{id}/visibility`
accepts `expected_revision` and `visibility` (`private` or `public`) from an owner
or configured superadmin. Publishing requires ready content and a verified private
Hub commit. It changes API access only: the backing Hugging Face repository stays
private. A real change advances the metadata revision; a stale revision returns
409. `GET /v1/corpora/{id}/metadata` and `/visibility` permit anonymous reads of a
public ready corpus. Private, missing and deleted corpora return 404 to anonymous
or unshared readers. A supplied invalid or revoked token returns 401 even for a
public corpus. Owner listing, writes and operation receipts still require a live
session. These responses use `Cache-Control: no-store`; making a corpus private
again takes effect on subsequent reads. A read already admitted may finish.

After applying `corpus_reader_sharing`, an owner or superadmin can grant a
confirmed account read-only access with `POST /v1/corpora/{id}/readers` using
its email, or `PUT /v1/corpora/{id}/readers/{user_id}` using its Auth UUID.
No email is sent. List grants with `GET /v1/corpora/{id}/readers` and revoke
one with `DELETE /v1/corpora/{id}/readers/{user_id}`. Signed-in readers can
discover ready shared corpora with `GET /v1/corpora/shared`; sharing does not
grant editing or sharing rights, and revocation applies to subsequent reads.

After applying `protect_project_associations`, the old `project_references`
table is inaccessible to client roles. The legacy `corpora` catalog has no
verified visibility or ownership mapping, so client queries return no rows;
the managed corpus API is the replacement. Legacy project-corpus associations
are visible and editable only to the project owner or superadmin. Project
licence attachments remain publicly readable but only the owner or superadmin
may change them; a named agreement is not verified personal consent. Existing
Corpora Web project views need the managed-corpus
integration tracked in exegia/corpora-web#125.

After applying `secure_corpus_documents`, signed-in users own new legacy
document records and private-bucket uploads; superadmins can manage them.
Existing document records remain unassigned until a superadmin verifies and
claims them. After applying `restrict_legacy_bucket_reads`, direct client downloads
and new signed URLs are denied; owners may upload and remove their own objects,
and trusted service access remains available. Previously issued signed URLs
require separate revocation. Historical anonymous access means old object integrity
must be checked independently. The public licence catalogue remains readable;
only superadmins may change it.

After applying `protect_organization_writes`, organization names remain publicly
readable. Creating an organization requires a live signed-in session; direct
client updates are disabled because the current web app has no update flow.

After applying `project_linking_ledger`, project owners and superadmins can
save a draft with `POST /v1/projects/{project_id}/references`. Each endpoint
requires a corpus UUID, full immutable repository commit, asset path and exact
selection; short corpus references are rejected. Drafts remain unresolved: a
saved selection is not proof that the referenced asset or passage was resolved.
Use `GET /v1/projects/{project_id}/references/{reference_id}/history` for
revision history and POST to `/reject` or `/reopen` to record a decision.
Changes require the current `expected_version`. Project members can read only
when they also have access to every corpus represented in the requested
history; members cannot edit or decide.
Projects with recorded reference history cannot be deleted, preserving the
ledger and its project identity.

After applying `browser_selection_admission`, project members can map an unchanged
UTF-8 HTML source selection with `POST /v1/projects/{project_id}/browser-selection`.
The complete browser text-node capture must match the pinned source tree; UTF-16
offsets become exact scalar/native ranges. Changed DOM paths, split surrogate pairs
and stale revisions reject without relocation. The returned HTML range works with
reference resolution, retrieval, export and publication. See
[browser selection guide](https://docs.exegia.co/api/browser-selection)
and the browser capture helper in [browser-selection.js](https://docs.exegia.co/examples/browser-selection.js).

After applying `project_link_retrieval`, a project member with access to both
corpora can POST `{"side":"source"}` or `{"side":"target"}` to
`/v1/projects/{project_id}/references/{reference_id}/retrieve`. The response
identifies the reference version and endpoint and returns the selected text as
ordered fragments. Text-Fabric fragments use the core reference renderer;
EPUB and PDF fragments are checked against their exact quoted text. Retrieval checks the current
corpus revision and reports unsupported or unverifiable selections.

Historical C-USX references and discovery evidence remain accessible through history. New C-USX links, discovery registrations, approvals, and publications return HTTP 422. Existing storage archives remain available for download and deletion. New archive publications require a validated `.corpus` result.

After applying `project_link_export`, a member with access to every referenced
corpus can POST up to 10 distinct reference UUIDs to
`/v1/projects/{project_id}/references/export`. The JSON download contains each
current reference revision, including its provenance and review state, ordered
by reference UUID. Export does not change publication or review state; a missing
or inaccessible reference causes the entire request to fail.

After applying `project_link_import_preview`, a project owner or superadmin can
POST an existing export JSON document to
`/v1/projects/{project_id}/references/import-preview`. It returns `new`,
`unchanged`, or `conflict` for each reference, and the current destination
version when one exists. Unchanged compares the endpoints and relationship,
not imported review history. Both incoming and existing referenced corpora must
be accessible; inaccessible data causes a 404 for the whole request. The source
project ID and provenance are claims from the file, not verified authorship.
The preview makes no changes and is advisory: apply rechecks access and conflicts.

After applying `project_link_import`, POST an object containing that export as
`export` and a nonblank `reason` to
`/v1/projects/{project_id}/references/import`. New links are imported together
as unresolved drafts with pending review; matching links are reported unchanged.
A conflicting link prevents the whole batch from being written. New links record
the signed-in importer and retain source authorship, review state and provenance
as explicitly unverified evidence in the reference. Unchanged links retain their
existing provenance. A retry does not create duplicate revisions.

After applying `project_link_publication`, a project owner or superadmin can
POST to `/v1/projects/{project_id}/references/{reference_id}/publish` to mark an
approved, resolved reference published within that project. Its corpus revisions
must still be current. POST to `/withdraw` to remove that published status; an
approved, current reference can be published again. Every decision requires the
current `expected_version` and a reason, and is retained in history. Publication
does not grant project membership, corpus access, or public visibility.

Project owners and superadmins can register citation discoveries with an exact
source selection, matching quote, and cited name at
`POST /v1/projects/{project_id}/discoveries`. This records source evidence;
it does not identify a target corpus or create a reference. The same caller can
retry the same discovery ID and evidence safely. Authorized project members
can read its history; owners and superadmins can accept or reject it with the
current version and a reason. Reading or reviewing requires current access to
the source corpus, and accepting requires its revision still to be current.

After applying `project_link_resolution`, owners and superadmins can POST to
`/resolve` to verify both revision-pinned selections, then `/approve` to record
approval. Text-Fabric passages and EPUB CFI ranges with exact text evidence are
supported. The EPUB must be present in the corpus archive; its package, spine,
resource, UTF-16 offsets, and quoted text are checked. EPUB verification supports
a single-resource CFI range in XML without a DOCTYPE; unsupported selections stay
unresolved. Both operations reject a corpus whose current revision has changed.
PDF verification supports unencrypted, unrotated pages with extractable text in
documents of at most 1,000 pages and pages of at most 10,000 words.
Use `poppler-page-words-v1` for the text selector: it is the page's Poppler word
text joined with single spaces, with Unicode scalar offsets. Select complete,
contiguous words and provide one matching CropBox-relative rectangle per word.
Coordinates must match within 0.02 points. Quads, partial words, rotated pages,
scanned pages without text, and other unsupported selections remain unresolved.

`DELETE /v1/corpora/{id}` accepts a JSON body with `operation_id` (a client UUID)
and `expected_revision`. Admission rejects active or uncertain provisioning/import
operations with 409. It atomically hides the corpus before sending one bounded
deletion request to its verified private Hub repository. A successful Hub deletion
response followed by an authenticated 404 completes the receipt and returns 200.
Version and operation history is retained, and the corpus UUID/repository identity
cannot be reused. This removes the stored repository; it does not erase audit history.
The owner or superadmin may inspect `GET /v1/corpora/{id}/deletions/{operation_id}`
after normal reads return 404. An exact retry returns the receipt (200 completed,
202 executing/uncertain) without another Hub DELETE. Lost acknowledgements return
503; inspect the same receipt. An inaccessible repository before deletion is not
treated as proof of deletion. Unconfirmed outcomes stay hidden and require
reconciliation. Already-admitted deletion may finish after logout; new requests
from that revoked session are denied. Each Hub lifecycle operation has a 20-second
deadline and a 64 KiB per-response bound.

Read ready corpus content with `GET /v1/corpora/{id}/manifest`, `/index`,
`/sections`, `/content`, and `/nodes/{node}`. These five views use the same public
or owner/superadmin admission policy, including live-session checks for supplied
tokens. The server downloads `.corpora/source.corpus` only at the database's
current immutable commit, rechecks that the repository is private, and verifies
the recorded archive size and SHA-256 before opening it in the isolated reader.
Configure server-only `HF_CORPUS_READ_TOKEN` with access to the private corpus
repositories; it is never sent to API clients or forwarded to Hub CDN redirects.
The Hub transfer has a 20-second deadline; the reader has a separate 60-second
process limit. Responses use `Cache-Control: no-store`.

Sections accept `parent`, `offset` and `limit`; content accepts `ref`, `fmt`,
`offset` and `limit`. Offsets start at zero; limits range from 1 to 200, defaulting
to 50. Use section references returned by the index or section views. For example,
`GET /v1/corpora/{id}/content?offset=0&limit=20` reads the first page. Finer passages
are used only when they cover all selected source slots once and in order;
otherwise the core reader returns complete coarser sections or original slot nodes.
Node IDs and annotations are preserved. Private, missing, deleted or not-yet-ready
corpora return 404; missing nodes and sections also return 404. Unreadable archives
return 422, oversized view results return 413, and storage/integrity/worker failures
return 503. Errors do not expose the backing repository. Existing
`/v1/storage/...` reads use their existing backing store (`manifest` and `versions`
use bounded HTTP range reads for `manifest.yml` and `history.yml`). Owners and
superadmins upload edited archives as new versions through `/v1/corpus-uploads` and
`POST /v1/corpora/{id}/imports` with `expected_sequence` and `expected_parent_sha`.

The content schema records immutable versions and a current head separately
from the metadata revision. Imports, version uploads, and recovery of uncertain
writes verify the staged LFS pointer and published Git candidate before advancing the
head. Recorded commits must remain reachable through their retained Hub refs.

Corpus creation uses a one-shot dispatcher after live-session admission. An
accepted creation may finish after sign-out, but a new request requires an active
session. A lost Hub response is not automatically retried. Check the recorded
operation and use its documented recovery path when the outcome is uncertain.

The configured Hugging Face organization is part of each immutable repository
link. Changing it requires a coordinated transfer and metadata migration. Hub
administrators can change repository visibility or delete data, so the API checks
privacy at sensitive operations. Its server-only read and provisioning credentials
are never returned to API clients.

Authenticated `/v1/ai/drafts` endpoints create, list, inspect and export private
working drafts from a caller-owned completed conversion.
`GET /v1/ai/drafts/{draft_id}/manifest` returns the draft metadata in `draft`
and the manifest from that archive revision in `data`.
`GET /v1/ai/drafts/{draft_id}/index` returns the same revision metadata alongside
its table of contents (`toc`), section hierarchy (`sections`), and node-type
statistics (`node_types`) in `data`. If the archive omits `toc.yml`, `toc` is null.
`GET /v1/ai/drafts/{draft_id}/versions` returns the saved entries from that
revision's `history.yml` in archive order in `data.versions`. If the history is
missing, empty or unreadable, the response contains one `packaged` entry derived
from the manifest.
`GET /v1/ai/drafts/{draft_id}/sections` lists top-level sections. Pass an item's
`ref` as `parent` to list its children. Use `data.next_offset` as the next
`offset` until it is null. The default page size is 50 and the maximum is 200.
`GET /v1/ai/drafts/{draft_id}/content` pages through passages with optional `ref` and
`fmt`, using the same `offset` and `limit` bounds. Use a passage or token node ID
with `GET /v1/ai/drafts/{draft_id}/nodes/{node}` to inspect it in the same revision.
Each new request also
checks that its Supabase session remains active using `SUPABASE_INGEST_API_KEY`;
an unavailable session check fails closed. A request admitted before sign-out may
finish afterwards. These routes require the server-only
`corpora_ai_storage` RPC and `public.corpus_ai_drafts` registry from
the database migration `20261120090000_working_draft_registry.sql`, and a private
`corpus-ai-drafts` Storage bucket. Each draft records its owner, source
conversion job and source digest; another caller's draft and an unknown draft
return the same 404. Archives are staged under immutable
owner/document/revision keys and checked against their SHA-256 digest before
publication and download. The API requires the server-side Supabase service key;
no caller-supplied storage path is accepted. The API does not apply migrations
or create buckets; until both exist the draft routes return 503. Do not replay
the historical `20261115042900_legacy_ai_draft_registry.sql`.


Authenticated `/v1/ai/providers` lists the legacy provider guidance without
accepting API keys. `/v1/ai/validate` validates a version-pinned scope against
an accessible stored corpus or owned completed conversion, returning located
findings and rejecting stale version or content hashes.
For a Corpora-managed corpus, set `scope.corpus` to `corpus:<UUID>` and
`scope.corpus_revision` to its full current Hugging Face commit SHA. The caller
must have access to the corpus; a changed commit returns 409 before reading
the archive. `scope.version` remains the version recorded in the corpus
manifest, and an optional `content_hash` checks the selected text.
For conversion jobs, the API validates the downloaded archive again before
using it; a saved result from an earlier validation is not sufficient.
Corpus detail, reference, and scope reads run the native loader in a separate
short-lived process per request so its state cannot cross server worker threads.
Results exceeding the worker's 3.9 MB encoded JSON limit return 413 rather than
being truncated; request a smaller page where the route supports pagination.


The authenticated `/v1/refs` endpoints create and resolve versioned
Text-Fabric references and compact tokens from stored corpora. Resolution
rejects stale versions and ambiguous compact corpus names; access follows the
configured storage backend's rules.

## Local development

Requirements: Python 3.13+, uv, Git for the pinned core schema package, Rust 1.91+ to build the core executables, Node.js 22.23.4+ for docs. PDF conversion also needs Poppler and Tesseract.

1. Build the executable in a `corpora-core` checkout:

   ```sh
   cargo build --locked -p corpora-core --features spellcheck --bin corpora-text-check
   ```

2. Install and run this service:

   ```sh
   make doctor
   make setup
   export CORPORA_TEXT_CHECK_BIN=/absolute/path/to/corpora-core/target/debug/corpora-text-check
   uv run uvicorn corpora_api.app:app --reload
   ```

3. Open `http://localhost:8000/docs` or call an endpoint:

   ```sh
   curl -s http://localhost:8000/v1/checks/structure \
     -H 'Content-Type: application/json' \
     -d '{"source_id":"book.xml","text":"<root/>"}'
   ```

Set `CORPORA_DICTIONARIES_DIR` to a directory installed by [the core dictionary installer](https://github.com/exegia/corpora-core/tree/main/crates/corpora-core/tools) to enable spelling. Without it, the spelling endpoint returns 503; the other checks remain available. For a public API host, set `CORPORA_API_TOKEN`; check, conversion, and MCP requests then require `Authorization: Bearer <service token>`. `GET /v1/auth/me` instead requires a verified Supabase user access token and returns its user ID. Configure `PROJECT_REF` to select the project's JWKS and issuer, or set `SUPABASE_JWKS_URL` and `SUPABASE_JWT_ISSUER` for a self-hosted project. `SUPABASE_JWT_AUDIENCE` defaults to `authenticated`. Future user-owned routes must use `require_user` from `corpora_api.auth` and be added to the user-auth route policy. A service token never supplies a user identity; missing JWKS configuration rejects user tokens. Health, capabilities, OpenAPI, and the Swagger UI stay public.

The service limits text to one million characters. Each core request has a 10-second deadline (30 seconds for spelling). It rejects CLI errors, invalid JSON, unsupported diagnostic schema versions, and stale source hashes.

Conversion endpoints accept one multipart upload. The TEI route exposes choice, apparatus, witness, notes, and namespace policy as query parameters; EPUB offers audited `repair`; PDF offers installed OCR languages. Uploads are capped at 3 MB, TEI/EPUB at 200,000 slots, PDF at 10 pages, and returned ZIPs at 4 MB. The ZIP contains the converter's original report and bundle, including the uploaded source. PDF results with `X-Conversion-Status: gated` contain a report but no TF. These synchronous limits fit [Vercel's function payload limit](https://vercel.com/docs/functions/limitations); larger conversions need a storage-backed job API.

For local archive validation, install `packages/corpus-validate` from a matching `corpora-core` checkout into this API environment and set `CORPORA_VALIDATE_BIN` to its `corpora-validate` executable. The Vercel image installs it from the same pinned core commit as the Rust binaries.

## Docs and OpenAPI

Consult the [API documentation](https://docs.exegia.co/api) when working in this repository. Whenever a new feature merges to production, update the API section in [corpora-docs](https://github.com/exegia/corpora-docs) with the shipped behavior and examples. Link the docs change to the production merge and verify the published page. The central site refreshes its reference from the deployed `/v1/openapi.json`.

After changing Python routes or models, run `uv run python scripts/export_openapi.py` to regenerate `contracts/openapi.json`. Run `make ci` to check it against FastAPI. Set `CORPORA_TEXT_CHECK_BIN` to include the real-core integration test.

## Deploying

The root `Dockerfile.vercel` builds the API container from a pinned commit of `corpora-core`: its four Rust executables (the text checker, the EPUB checker, the PDF extractor and the segmenter), the converter packages, OCR system tools, and pinned dictionaries. Core is private and Vercel's build cannot read it, so `Dockerfile.vercel` starts from an image that the **Core image** workflow builds from `Dockerfile.core` and pushes to the Vercel Container Registry as `core:<core commit>`. To adopt a new core commit, run that workflow with the commit first, then change `CORPORA_CORE_REF`, the revision in `pyproject.toml` and `WORKER_VERSION` in `corpus_reports.py`, which keys the report cache; a commit whose image is missing fails on Vercel. The same workflow starts the API image and checks `/v1/health`, because preview deployments answer 404: the project route "Canonical API domain" serves only `api.exegia.co`. Vercel selects its container runtime from this file. Set `CORPORA_API_TOKEN` on the API project before public deployment. GitHub Pages serves the central reference at [docs.exegia.co/api](https://docs.exegia.co/api/).

The `corpora-api` project serves `https://api.exegia.co` directly. Check `/v1/health` and `/v1/openapi.json` after a deployment. Source-check MCP clients connect to `/v1/mcp/` with the hosted service token. The OpenAPI export must stay in sync with the Python app.

The [migration inventory](https://github.com/exegia/corpora-docs/blob/dev/docs/CORE-MIGRATION-CUTOVER.md) records the previous two-project deployment.

## Repository conventions

This repository was created from `exegia/corpora-template`. Work on `<type>/<slug>` branches and use Conventional Commit PR titles. Multiple feature branches are permitted only for related work in a dependent PR stack; otherwise merge the current feature into `dev` before starting another. The template release workflow and its branch policy remain in [AGENTS.md](AGENTS.md) and [`.github/WORKFLOW.md`](.github/WORKFLOW.md). Keep credentials out of Git and use `.env.example` only for placeholder configuration.

The release generator writes `CHANGELOG.md` with no trailing blank line so the release PR passes the pre-commit hygiene check. Run `make selftest` after changing that generator.

Promotion skips branches with matching trees. The release job builds Python distributions and attaches them when it creates the GitHub Release; later tag-triggered jobs handle registry publishing.

## API guides and QA cleanup

Start with the [API guide](https://docs.exegia.co/api). Keep examples aligned with
`contracts/openapi.json`; a local dummy service token never replaces a Supabase user
session. Use dedicated accounts and synthetic corpora for hosted QA. Record exact
fixture IDs before writes, delete through the product API, verify the receipt,
retire temporary accounts/sessions, and remove only run-specific credential files.
Keep sanitized evidence and report incomplete cleanup. Preserve production audit
history and permanent server configuration. See [QA testing](https://docs.exegia.co/core/qa-testing).

For a new disposable Supabase development database, see the [fresh bootstrap guide](https://github.com/exegia/corpora-data/blob/dev/supabase/bootstrap/README.md).

## Local EPUB handoff

Apply the pinned `corpora-data` migrations and create the private `epub-sidecar-bundles`
bucket using its bootstrap guide. Configure user JWT/session verification,
`SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` on the API. Configure the Storage
project's object size limit for the bundles you accept. The client uploads directly
to Storage and the API streams back the object to verify its SHA-256 before commit.
See [local EPUB jobs](https://docs.exegia.co/api/endpoints#local-epub-jobs) for the HTTP contract.

To run the real handoff test, set `CORPORA_EPUB_E2E_STACK` to a disposable native
Supabase start JSON file, `CORPORA_EPUB_E2E_SOURCE` to a valid EPUB and
`CORPORA_EPUB_E2E_CLI` to the matching CLI executable. Make the Core checker and
converter available to the CLI and run `uv run pytest -q tests/api/test_epub_sidecar_handoff.py`.

## Private corpus reports

Connect an MCP client to `/v1/corpus-reports/mcp/` with an active Supabase user bearer token. Use `create_corpus_report` to import a TF ZIP and `read_corpus_report` to retrieve the saved export. HTTP clients can use `POST /v1/corpus-reports` and `GET /v1/corpus-reports/{cache_key}`. Reports are stored per owner after applying the reports migration.

The report worker and generated report types share a separate core revision. The existing converter tools retain their established pin. The Docker build installs the report worker in a separate Python 3.13 environment because its Context-Fabric dependency differs from the API validator. Set `CORPORA_REPORT_WORKER_BIN` to the worker executable; it defaults to `corpora-report-worker` on `PATH`.

## Curation threads

Use `/v1/ai/threads` with an active user's bearer token. Create a thread with a pinned
scope, add sections, append user messages, and retrieve its messages and suggestions.
Pass a UUID in `Idempotency-Key` when creating a thread, section, or message to retry
safely. Reusing a key with different input returns 409. New messages require a current
section scope. Chat continues to return 501. Apply the owned-thread migration before
deploying these routes. The thread lifecycle CI job exercises all seven operations on
a disposable Supabase instance.

Database migrations and fresh-install tooling live in [corpora-data](https://github.com/exegia/corpora-data). For database integration tests, check out the commit named in `.corpora-db-revision` and set `CORPORA_DB_ROOT` to that checkout. Thread CI reads that revision with a read-only GitHub App token, installs dependencies (corpora-core included) through the `setup` action, and tests against a disposable Supabase instance. To verify a production release, run `gh workflow run ai-threads.yml --ref main`.
