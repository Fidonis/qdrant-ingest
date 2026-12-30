# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Release notes are generated automatically by [release-drafter](https://github.com/release-drafter/release-drafter)
based on merged pull requests; this file mirrors the published releases.

## [Unreleased]

<!-- Updated automatically by release-drafter as PRs are merged to `main`. -->

## [1.5.0] - 2026-12-29

A feature release. **The state database moves from schema version 6 to 7,
forward only: 1.4 and earlier refuse it afterwards.** Going back means restoring
the state volume from before the upgrade, so save it first. A 1.4 catalog loads
unchanged and keeps its `params_sha`, so the upgrade embeds nothing again. No
setting is removed or changes its meaning; the new ones are optional.

Coming from 0.3, the schema moves from version 1 to 7 in one step, and the
operator web interface is gone: 1.0.0 removed it together with the `QI_UI_*`
settings, which are ignored now, and the OIDC client `qdrant-ingest-ui`, which
can be deleted. Jobs and connections are managed in the catalog files. A job
whose `extra_payload` sets `acl_users` or `acl_groups` no longer loads; both are
fields of the target now.

### Added
- `expand_archives` indexes the files inside a ZIP archive as documents of
  their own, with the rights of the archive. Entries, unpacked size and
  compression ratio are limited (`QI_ARCHIVE_MAX_ENTRIES`,
  `QI_ARCHIVE_MAX_BYTES`, `QI_ARCHIVE_MAX_RATIO`) (#110).
- The payload field `section` names the headings a chunk of markdown stands
  under. Chunks and vectors do not change; documents indexed before gain it when
  they change or at the next `full` run (#110).
- A full-text index with phrase matching on the chunk text of every collection
  the ingester creates; `target.text_index: true` adds it to an existing one
  (#110).
- The quality flag `partial` for documents the extractor could only read in
  part. With `review: flagged` such new documents now wait for approval (#110).
- `GET /v1/jobs/{id}/duplicates` lists texts a collection holds more than once
  (#110).

### Changed
- A full run with `full_scope: collection` no longer empties the collection
  before it embeds. With an unchanged model the points are overwritten in place;
  for another model, dimension or `hybrid` the new points are built in a
  collection of their own (`_rebuild_<hash>`) and replace the old ones at the
  end. Such a rebuild leaves the collection as it was when it fails or is
  stopped, and also when a searched document fails to extract or embed, unless
  the run is forced (`aborted_guard`). Qdrant needs room for both (#111, #112).

### Fixed
- Two jobs that start at the same time on a new Qdrant no longer fail with
  `409 Conflict` when both create `_collection_meta` or the same collection
  (#111).
- A YAML syntax error in `jobs.yaml`, `connections.yaml` or `secrets.yaml` is
  reported by its line and column.
- `POST /v1/config/reload` and the MCP tool `reload_ingest_config` read
  `connections.yaml` again too, not only `jobs.yaml`.
- The documentation of the state database lists every schema version.

## [1.4.0] - 2026-12-23

A feature release, the first after 1.1.3; the versions 1.2.0 and 1.3.0 were
not released on their own and are part of it. The state database moves from
schema version 2 to 6 (migrations 3 to 6, forward only); a 1.1 build refuses
a database written by 1.4. Every applied migration is now recorded on its own,
so a step is never skipped. A 1.1 catalog loads unchanged and keeps its
`params_sha`, so the upgrade embeds nothing again. The first upsert run of a
job with access fields writes its rights hash with one payload-only update per
document. Every new option is off until configured.

### Added
- Per-document rights: `target.acl_users` and `target.acl_groups` name the
  persons and groups allowed to read a job's documents, job-wide, and
  `target.acl_rules` per folder (the longest matching prefix wins). The fields
  are written into every point and keyword-indexed. An upsert run compares a
  rights hash per document and rewrites only the access fields in place,
  without re-embedding; this also reaches documents indexed before and the
  last good version of a document that can no longer be indexed (#64).
- Optional extraction through docling-serve per job
  (`extraction: {engine: docling, fallback: true}`, settings `QI_DOCLING_*`),
  with Tika as the fallback. Converted markdown is chunked at headings and
  blocks; a long table becomes groups of whole rows that repeat the header.
  Every point carries `extraction` (`native`, `tika` or `docling`) (#82).
- `chunking.max_chars` caps every chunk in characters. A chunk the embedding
  endpoint rejects as too long is halved and embedded again (at most six
  times); only a document whose pieces never fit becomes `failed_embed`, and
  the run goes on (#82).
- Every embedding request carries the header `x-papaia-data-class` with the
  data class of the target collection, read from the `data_class` field of
  its `_collection_meta` record: missing means `internal`, an unknown value
  means `professional_secret`. A run logs its class at `INFO`. Rewriting the
  meta record after a run keeps fields the ingester does not own, so a class
  set by the managing side survives. The class is not written into the
  points (#82).
- Named sources: a top-level `sources:` list that jobs reference with
  `source: {ref, path?, label?}`; `GET /v1/sources` lists them with the
  origin of each credential and the jobs using them (#84).
- Nextcloud rights provider: `rights: {provider: nextcloud, group_map}` on a
  webdav source derives `acl_users` and `acl_groups` per folder from group
  folders, their advanced permissions and shares at every run, read-only and
  fail-closed; `GET /v1/jobs/{id}/rights` shows the last result (#85).
- Source credentials can reference a company account in papaia Connect with
  `${connect:<account>}` (settings `QI_CONNECT_*`, client certificate in
  `QI_CONNECT_CLIENT_CERT` and `QI_CONNECT_CLIENT_KEY`); the values reach
  rclone through its process environment only (#83).
- `QI_OIDC_JWKS_URL` / `QI_OIDC_DISCOVERY_URL` for an internal JWKS address of
  the MCP token check (#96).
- The documents API reports the extractor of each document (#94).
- Page numbers: PDF chunks carry `page_start` and `page_end` (#90).
- Hybrid retrieval: `target.hybrid: true` writes a sparse vector `text-sparse`
  computed by Qdrant's `qdrant/bm25` (Qdrant 1.15.3 or later) (#89).
- Tuning: `POST /v1/jobs/{id}/chunk-preview` and temporary sandbox
  collections (`/v1/sandbox`) with chunking and extraction variants and
  explicit readers; sandboxes of jobs with a rights provider are readable by
  nobody unless readers are named (#88, #98, #100, #103).
- Change events: `document.added`, `document.updated` and `document.removed`
  as signed CloudEvents with ids only, from an outbox in the state database
  (`QI_EVENTS_*`, `GET /v1/outbox`) (#93).
- Extraction quality flags, review before indexing (`review: new|flagged`)
  and a per-job block list (#91).
- Row-aware tables (`chunking.table`) and the document fields
  `document_date` and `document_author` (`document_metadata`) (#92).
- The MCP server declares every tool as a catalog operation, validates
  inputs against the declared schemas and offers `describe_access` and
  `check_access` (#62).
- SharePoint document libraries and OneDrive folders as sources
  (`type: sharepoint`, `type: onedrive`), read through Microsoft Graph with a
  certificate-signed app registration and GET requests only. Files are cached
  by item id, so a rename or move is rewritten in place (`item_name`,
  `item_path`, `web_url`) without downloading or embedding again; changes come
  from the drive's delta query (#86).
- `rights: {provider: graph, group_map}` maps item permissions, inherited ones
  included, to `acl_users` and `acl_groups`, fail-closed; anonymous and
  organisation-wide links grant nothing (#86).
- IMAP mailbox folders as a source (`type: imap`, TLS or STARTTLS only),
  incremental by UID and UIDVALIDITY, without changing flags. `document_date`
  and `mail_folder` are written by default; the sender only with
  `document_metadata: [author]`, switched in place without embedding
  again (#87).
- Both source types take credentials from papaia Connect
  (`${connect:<account>}`) like the rclone sources, and the chunk preview
  and the sandbox read their cached files under the real names.
- Behind an egress proxy that only tunnels (`HTTPS_PROXY`, `NO_PROXY`),
  sftp, ftp, smb and imap sources open a `CONNECT` tunnel themselves: rclone's
  `http_proxy` for sftp and ftp, a loopback relay for smb, a tunnelled socket
  with TLS end to end for imap. A refusal of the proxy fails the run with
  `egress_refused: <reason> <host>:<port>: <step>`, and the tunnel sends
  `X-Papaia-Correlation-Id` with the run id.

### Security
- The rights providers never keep or derive wider rights in these cases: a
  group folder mounted inside another Nextcloud group folder is evaluated on
  its own, without the outer folder's groups or shares; a moved SharePoint or
  OneDrive folder has the permissions below it read again at the next run; and
  permissions read earlier are dropped while a job derives no rights.
- The image keeps the rclone build and the `login.defs` / `passwd` raise of
  1.1.3: rclone 1.76.1 from its pinned source with Go 1.27.5 and
  `golang.org/x/net` v0.64.0 (`docker/rclone-x-net.patch`), and shadow at
  exactly 1:4.17.5-0+deb13u1 (CVE-2026-135901, CVE-2026-150246).

## [1.1.3] - 2026-12-16

A security release of the 1.1 line. The configuration, the job catalog and
the state database are unchanged.

### Security
- The image raises `login.defs` and `passwd` to exactly 1:4.17.5-0+deb13u1
  (CVE-2026-150246, HIGH; DSA-6714-1). Debian replaced the version pinned
  before in its archive, so 1.1.2 can no longer be built from its source.
- The image builds its `rclone` binary from the source of rclone v1.76.1 with
  Go 1.27.5 and `golang.org/x/net` v0.64.0 (CVE-2026-97044, CVE-2026-97047,
  CVE-2026-97048, CVE-2026-97049 and CVE-2026-97053, HIGH). 1.1.2 carries the
  published rclone 1.76.0, and the published 1.76.1 still has
  `golang.org/x/net` v0.62.0. Only the `golang.org/x` modules move, the source
  of rclone is unchanged, and `rclone version` reports `v1.76.1-papaia`. The
  license text is in the image at `/usr/share/licenses/rclone/COPYING`.
  The build goes away, and the image copies the published binary again, once
  an rclone release is built with `golang.org/x/net` v0.64.0 or later.
  Listing and copying were tested with this build against test servers for S3,
  WebDAV, SFTP, SMB, FTP, HTTP and Azure Blob. Google Drive was not tested, as
  that needs a real account. The image of 1.1.2 stays available for a way back.
- Nothing else changes: the base digest, the Python dependencies and the
  other package upgrades stay as in 1.1.2.

## [1.1.2] - 2026-12-12

A security release of the 1.1 line. The configuration, the job catalog and
the state database are unchanged.

### Security
- The image raises `libc6` and `libc-bin` to exactly 2.41-12+deb13u6, the
  fixed glibc of Debian 13: CVE-2026-136270 (HIGH) and CVE-2026-84243,
  CVE-2026-115819, CVE-2026-121757, CVE-2026-121758, CVE-2026-124024,
  CVE-2026-100290 and CVE-2026-126765 (MEDIUM and LOW), and `login.defs` and
  `passwd` to exactly 1:4.17.4-2+deb13u1 (CVE-2026-135901, LOW). The pinned
  `python:3.12-slim` base carries 2.41-12+deb13u5 and 1:4.17.4-2.
- Four locked Python dependencies with high vulnerabilities move to the
  versions the 0.3 line has carried since 0.3.1: dnspython 2.8.0 → 2.9.2
  (CVE-2026-114605, CVE-2026-128089), joserfc 1.7.4 → 1.7.5
  (CVE-2026-119283), mcp 1.29.0 → 1.30.0 (CVE-2026-115563) and urllib3
  2.7.0 → 2.8.0 (CVE-2026-97687, CVE-2026-97689). No other locked package
  changes; the base digest and rclone 1.76.0 stay as in 1.1.1.

## [1.1.1] - 2026-12-05

A security release of the 1.1 line. The image takes the operating system and
rclone fixes of 0.3.1 and 0.3.2; the Python dependencies, the configuration,
the job catalog and the state database are unchanged.

### Security
- The image raises `libssl3t64`, `openssl` and `openssl-provider-legacy` to
  exactly 3.5.10-1~deb13u1 (CVE-2026-107494 and CVE-2026-124709, HIGH;
  DSA-6682-1), the fixed OpenSSL of Debian 13, and `libzstd1` to
  1.5.7+dfsg-1+deb13u1 (CVE-2026-124851). The `python:3.12-slim` base
  carries OpenSSL 3.5.9-1~deb13u1.
- The bundled rclone binary moves from 1.75.2 to 1.76.0. 1.75.2 carries
  findings with a fix in its Go standard library and `golang.org/x/net`;
  1.76.0 is the version that 0.3.1 and 0.3.2 ship.
- The image now pins its `python:3.12-slim` base by the digest of its image
  index, the same index as 0.3.2, so a rebuild of this release starts from
  the same base: `sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` in both stages.

## [1.1.0] - 2026-11-21

### Added
- Apache Tika 4.x servers are supported. Tika 4.0 moved the metadata keys it
  sets itself under a `tk:` prefix (`X-TIKA:content` became `tk:content`,
  `resourceName` became `tk:resource-name`, …), so up to 1.0.1 the ingester got
  an empty text back for every document from a 4.x server and recorded the
  document as having no text, without an error. The client now reads both
  spellings and works against 3.x and 4.x servers. (#56)

### Changed
- The bundled Tika sidecar in `docker/docker-compose.yml` moves from
  `apache/tika:3.2.3.0` to `apache/tika:4.2.0-1`. (#56)
- A busy Tika server (`429`, which 4.x sends while all of its parser processes
  are in use) is retried like a transient failure instead of failing the
  document at once. `Retry-After` is honoured for `429` and `5xx` answers,
  capped at 30 seconds per attempt; without a usable value the previous backoff
  applies. (#56)
- `QI_TIKA_OCR_LANGUAGE` and `QI_TIKA_PDF_OCR_STRATEGY` only take effect against
  a 3.x server. They are sent as request headers, which 4.x ignores; against a
  4.x server, OCR is configured in the Tika server's own configuration. (#56)

### Upgrade notes
- Upgrade the ingester before, or together with, the Tika server. An ingester up
  to 1.0.1 cannot read the answers of a 4.x server, and a rollback to 1.0.1 has
  to take the sidecar back to a 3.x image as well.
- Documents that an earlier ingester already processed against a 4.x server
  were stored without text. Change detection does not pick them up again while
  the files are unchanged; a `full` run extracts them again.

## [1.0.1] - 2026-11-07

### Security
- The image no longer ships dependencies with known critical vulnerabilities
  that have a fix. Authlib moves from 1.7.2 to 1.9.5 (CVE-2026-96760), PyJWT
  from 2.13.0 to 2.15.1 (CVE-2026-102268) and certifi from 2026.7.22 to
  2026.10.23 (GHSA-6q48-6c7w-9gw2). The bundled rclone binary moves from 1.71.1
  to 1.75.2 (CVE-2026-41176, CVE-2026-41179, CVE-2026-49980, CVE-2026-88018,
  CVE-2026-88044), which also replaces the grpc (CVE-2026-33186) and Go
  standard library (CVE-2025-68121) versions compiled into it. (#52)

### Changed
- The `fastmcp` requirement now admits the 4.x series (`>=3.0,<5`). The locked
  version stays at 3.4.7, so the image is unchanged by this. (#38)

## [1.0.0] - 2026-10-08

### Added
- `delete_vanished` on `POST /v1/jobs/{id}/run`. With `false`, an `upsert` run
  adds new documents and replaces changed ones but removes nothing that is
  missing from the scan, and neither deletion guard applies because there is no
  deletion to guard. It defaults to `true`, any other mode is refused with 422,
  and the MCP tools do not offer it. It is meant for callers that hand documents
  over in batches and remove the files afterwards. (#41)
- Run progress. A run row reports `phase` (`syncing`, `scanning`, `embedding`,
  `cleaning up`), `files_seen`, `files_done` and the file in hand (`current`),
  written at every phase change and at most every two seconds in between. A
  dry run is marked `dry_run`. (#43)
- `GET /v1/jobs/{id}/documents` lists the documents a job tracks and what
  happened to each, filterable by `status`, `q` and `run_id`, with paging. A job
  summary carries `documents: {total, chunks}`. (#43)
- `POST /v1/config/validate` runs catalog text through the real loader (known
  connections, resolvable secrets, cross-job rules) and returns the errors
  without writing or applying anything. (#43)
- An encrypted secret store, `secrets.yaml` next to `jobs.yaml`
  (`QI_SECRETS_FILE`, default `/config/catalog/secrets.yaml`), encrypted like the
  connection api-keys with `QI_CONNECTIONS_SECRET`. A `${env:QI_SECRET_<NAME>}`
  reference is answered from the process environment first and from the store
  second, so the syntax of `jobs.yaml` does not change. The catalog poll watches
  the file, so a new credential makes the jobs that wait for it valid without a
  restart. A store that cannot be decrypted is reported as that and marks
  `/health` as degraded. (#43)
- `features` in the `/health` body (`run_progress`, `documents`, `validate`,
  `delete_runs`, `secret_store`), so a client can adapt to an older release
  without comparing version numbers. (#43, #47)
- `DELETE /v1/jobs/{id}/runs` deletes the runs of a job with their event logs,
  either all of them or those that started within `[since, until)`. It needs
  `confirm=true` (or `dry_run=true`, which only counts), works for a job that is
  no longer in the catalog, and never deletes a run that is still working. Points
  in Qdrant and the tracked documents are left alone. It is not an MCP tool. (#47)

### Changed
- A catalog reload no longer restarts every interval timer. Only jobs whose
  schedule changed are scheduled again, so editing the catalog does not push an
  `every:` job back by a whole interval, and a paused job stays paused.
- The standalone `docker/docker-compose.yml` mounts the config bundle read-only;
  nothing in the service writes there any more.
- A job catalog still served from the legacy `/config/jobs.yaml` logs a hint to
  move it to `/config/catalog/jobs.yaml` instead of offering a migration.

### Removed
- **Breaking.** The operator web interface (`QI_UI_PATH`, default `/ui`) is gone,
  together with its `QI_UI_*` settings, the `qdrant-ingest-ui` OIDC client it
  logged in with, the Node and Tailwind build stages of the image, and the
  `jinja2` and `itsdangerous` dependencies. `/ui` answers `404`; REST, MCP,
  `/health` and `/metrics` are unchanged. Jobs, runs, connections and source
  credentials are managed from
  [`papaia-manager`](https://github.com/Fidonis/papaia-manager) or by editing the
  catalog files. `QI_UI_*` values left in an existing environment are ignored, so
  a deployment that still sets them starts as before; the OIDC client can be
  deleted from the identity provider.

### Upgrade notes
- The state database migrates forward only. Once this release has opened it, an
  older ingester refuses to open it (`SchemaVersionError`), so take a copy of the
  state volume before upgrading if a rollback has to stay possible.
- Without the web interface there is no form that stores a connection api-key.
  `docs/connections.md` shows how to produce the `enc:1:` token on the command
  line.

## [0.3.0] - 2026-09-04

### Added
- Named Qdrant connections. Every Qdrant a job writes to is declared once in a
  new `connections.yaml` next to `jobs.yaml` (`QI_CONNECTIONS_FILE`, default
  `/config/catalog/connections.yaml`), by a unique name; a job selects one
  through a required `target.connection`. The file is managed entirely from the
  operator web interface -- list, create, edit, delete, and a **Test
  connection** button that reaches the instance with a short timeout. Each
  api-key is encrypted at rest (Fernet, keyed from a new
  `QI_CONNECTIONS_SECRET`); a literal key in the file is refused. Reloads and
  the mtime poll now watch both catalog files, and a `connections.yaml` that
  fails to validate leaves the previous set serving.

### Changed
- The embedding model is now purely a job-catalog concern:
  `defaults.embedding.model` or a per-job value, with an enabled job that
  resolves to no model treated as a load error. Only the embeddings endpoint
  (`QI_EMBEDDING_API_URL` / `QI_EMBEDDING_API_KEY`) stays global.
- The operator web interface moves to `papaia-manager`'s `fidonis-brand: 2`
  design system: retuned light/dark token sets, a global focus-visible ring,
  raised `base-100` panels on a `base-200` page, one filled primary action per
  page with the rest behind an overflow menu, destructive verbs confirming in a
  native dialog, and a fixed-width health status chip that no longer reflows the
  header on every poll. No REST or MCP behaviour change.

### Removed
- **Breaking.** `QI_QDRANT_URL`, `QI_QDRANT_API_KEY` and `QI_EMBEDDING_MODEL`
  are gone. A catalog without `target.connection` no longer loads: an operator
  must create `connections.yaml` through the interface, add `target.connection`
  to every job, and set `QI_CONNECTIONS_SECRET` in the environment. There is no
  compatibility shim.

## [0.2.0] - 2026-08-18

### Added
- An optional operator web interface at `QI_UI_PATH` (default `/ui`), served
  by the same process as REST and MCP: dashboard, job catalog editor, run
  history, collections, and orphans. OIDC login via a confidential
  `qdrant-ingest-ui` client, authorized by the existing
  `QI_OIDC_OPERATOR_ROLE` -- no second realm role needed. The job catalog
  moves to `/config/catalog/jobs.yaml`, the one part of the bundle directory
  the container may now write; an installation still carrying it at the old
  `/config/jobs.yaml` keeps being served from there, read-only, until
  migrated.

## [0.1.2] - 2026-08-18

### Fixed
- The MCP endpoint now answers `QI_MCP_PATH` itself. It used to be reachable
  only with a trailing slash: the transport was mounted under the configured
  path, so the path itself fell through to the router's redirect handling and
  returned `307`. MCP clients that guard against SSRF refuse to follow a
  redirect whose target resolves to a private address and abort before sending
  their bearer token, which surfaced as a transport error rather than as an
  authentication failure. The transport now answers `QI_MCP_PATH` and only that
  path; the trailing-slash form, which was the one that happened to work
  before, is redirected to it. No shipped artifact ever referenced that form,
  but a deployment that worked around the bug by adding the slash has to drop
  it again
- The build context no longer carries the development state. `.dockerignore`
  listed `.venv`, `__pycache__`, the tool caches and `.env` by their bare
  names, which Docker matches against the context root only -- unlike git,
  where the same spelling matches at any depth. Every one of those lives under
  `src/` here, so `COPY src/ /app/` copied them into the image: a locally built
  image was 849 MB against 490 MB from CI, 273 MB of it a host virtualenv and
  stale caches under `/app`. The patterns are now depth-independent, which also
  closes the path by which a developer's `src/.env` could have been built in

## [0.1.1] - 2026-08-14

### Fixed
- `/health` no longer probes Qdrant, the embeddings endpoint, and Tika on the
  request path. With an unreachable dependency the endpoint took several
  seconds to answer, well past the container healthcheck's own timeout, so a
  service that was running correctly was marked `unhealthy` indefinitely. The
  probes now run on a background thread and `/health` returns the cached
  snapshot in milliseconds
- REST handlers are no longer declared `async` while calling the synchronous
  engine. Those calls ran on the event loop and stalled unrelated requests,
  including the mounted MCP endpoint; they now run in a worker thread

### Added
- `deps_checked_at` in the `/health` body: the timestamp of the last
  dependency probe, `null` until the first one completes. Until then
  dependencies count as unknown rather than down, so a freshly started
  container does not report itself degraded on that basis

## [0.1.0] - 2026-08-14

First release.

### Added
- Job catalog (`jobs.yaml`) with a strict schema, `defaults` merging, and
  cross-job validation (unique labels per collection, one embedding model per
  collection, no system collections as targets)
- Env-only secret references: secret fields accept `${env:QI_SECRET_<NAME>}`
  and reject literals, which makes the catalog commit-safe by construction
- SQLite state store with WAL, per-thread connections, run history, retention,
  and reconciliation of runs interrupted by a hard restart
- Source synchronisation through an embedded `rclone` binary (S3, WebDAV,
  SFTP, SMB, FTP, Google Drive, Azure Blob, HTTP) plus in-place local scanning,
  with `--max-delete` derived from `max_delete_ratio`
- Text extraction via Apache Tika `/rmeta/text` with streaming uploads,
  bounded retries, and terminal handling of unsupported or encrypted files;
  Markdown is read directly so its heading structure survives
- Four format-aware chunkers: heading-aware markdown, paragraph window,
  spreadsheet row groups with a repeated header, and per-slide presentation
- Qdrant writer with job-scoped, generation-tagged points, the
  `_collection_meta` contract record, and the four keyword payload indexes
- Ingestion modes `full` (generation sweep), `append` (add-only with a
  state-loss probe), and `upsert` (update plus vanished-source deletion)
- Four-stage change detection: stat, content hash, extracted-text hash, and a
  parameter hash that forces a re-embed when chunking or model settings change
- Deletion guards: `empty_source_guard` and `max_delete_ratio`, overridable
  with `force`
- APScheduler-based run engine with cron and interval triggers, three overlap
  layers (coalescing, a per-job lock, a per-collection reader/writer lock),
  a global embedding semaphore and optional rate limit, `run_on_startup`
  catch-up, and cooperative shutdown
- Token-authenticated REST control plane with job, run, collection, config,
  orphan, preview, and dry-run endpoints, Prometheus metrics, and a `/health`
  endpoint that reports `degraded` instead of failing
- OIDC-secured MCP server exposing eight non-destructive tools; a triggered
  reindex can never pick a mode more destructive than the configured one
- Signed multi-arch images published to GHCR on release, and MCP registry
  publication under `de.fidonis/qdrant-ingest`

[Unreleased]: https://github.com/Fidonis/qdrant-ingest/compare/v1.5.0...main
[1.5.0]: https://github.com/Fidonis/qdrant-ingest/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/Fidonis/qdrant-ingest/compare/v1.1.3...v1.4.0
[1.1.3]: https://github.com/Fidonis/qdrant-ingest/compare/v1.1.2...v1.1.3
[1.1.2]: https://github.com/Fidonis/qdrant-ingest/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/Fidonis/qdrant-ingest/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/Fidonis/qdrant-ingest/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/Fidonis/qdrant-ingest/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/Fidonis/qdrant-ingest/compare/v0.3.0...v1.0.0
[0.3.0]: https://github.com/Fidonis/qdrant-ingest/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Fidonis/qdrant-ingest/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/Fidonis/qdrant-ingest/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Fidonis/qdrant-ingest/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Fidonis/qdrant-ingest/releases/tag/v0.1.0
