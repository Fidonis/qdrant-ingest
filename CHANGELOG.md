# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Release notes are generated automatically by [release-drafter](https://github.com/release-drafter/release-drafter)
based on merged pull requests; this file mirrors the published releases.

## [Unreleased]

<!-- Updated automatically by release-drafter as PRs are merged to `main`. -->

## [0.3.4] - 2026-12-16

A security release of the 0.3 line. It carries no feature of 1.x; the
configuration, the job catalog and the state database are unchanged.

### Security
- The image raises `login.defs` and `passwd` to exactly 1:4.17.5-0+deb13u1
  (CVE-2026-150246, HIGH; DSA-6714-1). Debian replaced the version pinned
  before in its archive, so 0.3.3 can no longer be built from its source.
- The image builds its `rclone` binary from the source of rclone v1.76.1 with
  Go 1.27.5 and `golang.org/x/net` v0.64.0 (CVE-2026-97044, CVE-2026-97047,
  CVE-2026-97048, CVE-2026-97049 and CVE-2026-97053, HIGH). 0.3.3 carries the
  published rclone 1.76.0, and the published 1.76.1 still has
  `golang.org/x/net` v0.62.0. Only the `golang.org/x` modules move, the source
  of rclone is unchanged, and `rclone version` reports `v1.76.1-papaia`. The
  license text is in the image at `/usr/share/licenses/rclone/COPYING`.
  The build goes away, and the image copies the published binary again, once
  an rclone release is built with `golang.org/x/net` v0.64.0 or later.
  Listing and copying were tested with this build against test servers for S3,
  WebDAV, SFTP, SMB, FTP, HTTP and Azure Blob. Google Drive was not tested, as
  that needs a real account. The image of 0.3.3 stays available for a way back.
- Nothing else changes: the base digests, the Python dependencies and the
  other package upgrades stay as in 0.3.3.

## [0.3.3] - 2026-12-12

A security release of the 0.3 line. It carries no feature of 1.x; the
configuration, the job catalog and the state database are unchanged.

### Security
- The image raises `libc6` and `libc-bin` to exactly 2.41-12+deb13u6, the
  fixed glibc of Debian 13: CVE-2026-136270 (HIGH) and CVE-2026-84243,
  CVE-2026-115819, CVE-2026-121757, CVE-2026-121758, CVE-2026-124024,
  CVE-2026-100290 and CVE-2026-126765 (MEDIUM and LOW).
- The image raises `login.defs` and `passwd` to exactly 1:4.17.4-2+deb13u1
  (CVE-2026-135901, LOW).
- The pinned `python:3.12-slim` base carries 2.41-12+deb13u5 and 1:4.17.4-2,
  and no rebuilt base image exists yet. Nothing else changes: the base
  digests, the dependencies, rclone and the OpenSSL and `libzstd1` upgrades
  stay as in 0.3.2.

## [0.3.2] - 2026-12-04

A security release of the 0.3 line. It carries no feature of 1.x; the
configuration, the job catalog and the state database are unchanged.

### Security
- The image raises `libssl3t64`, `openssl` and `openssl-provider-legacy` to
  exactly 3.5.10-1~deb13u1 (CVE-2026-107494 and CVE-2026-124709, HIGH;
  DSA-6682-1), the fixed OpenSSL of Debian 13. The `python:3.12-slim` base
  carries 3.5.9-1~deb13u1 and no rebuilt base image exists yet.
- The image now pins its base images by the digest of their image index, the
  index each tag pointed to on 2026-12-04, so a rebuild of this release starts
  from the same bases: `python:3.12-slim` in the three Python stages
  (`sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`) and `node:20-slim`
  in the CSS build stage (`sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0`).
  The dependencies and the `libzstd1` upgrade stay as in 0.3.1.

## [0.3.1] - 2026-11-30

A security release of the 0.3 line, which keeps the operator web interface
that 1.0.0 removed. It carries no feature of 1.x; the configuration, the job
catalog and the state database are unchanged.

### Security
- The image no longer ships dependencies with known critical or high
  vulnerabilities that have a fix. Authlib moves from 1.7.2 to 1.9.5
  (CVE-2026-96760), PyJWT from 2.13.0 to 2.15.1 (CVE-2026-102268) and
  certifi from 2026.7.22 to 2026.10.23 (GHSA-6q48-6c7w-9gw2), as in 1.0.1;
  dnspython moves from 2.8.0 to 2.9.2, mcp from 1.29.0 to 1.30.0, joserfc
  from 1.7.4 to 1.7.5 and urllib3 from 2.7.0 to 2.8.0. No other locked
  package changes.
- The bundled rclone binary moves from 1.71.1 to 1.76.0 (CVE-2026-41176,
  CVE-2026-41179, CVE-2026-49980, CVE-2026-88018, CVE-2026-88044), which
  also replaces the grpc and Go standard library versions compiled into it.
  1.75.2, the version of 1.0.1, still carries findings with a fix in its Go
  standard library and golang.org/x/net.
- The image is built on the current `python:3.12-slim` (Debian 13.8) and
  raises libzstd1 to the Debian security version 1.5.7+dfsg-1+deb13u1
  (CVE-2026-124851).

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

[Unreleased]: https://github.com/Fidonis/qdrant-ingest/compare/v0.3.4...main
[0.3.4]: https://github.com/Fidonis/qdrant-ingest/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/Fidonis/qdrant-ingest/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/Fidonis/qdrant-ingest/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/Fidonis/qdrant-ingest/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Fidonis/qdrant-ingest/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Fidonis/qdrant-ingest/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/Fidonis/qdrant-ingest/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Fidonis/qdrant-ingest/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Fidonis/qdrant-ingest/releases/tag/v0.1.0
