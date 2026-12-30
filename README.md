# qdrant-ingest

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Scheduled multi-source document ingestion into an existing Qdrant.
Maintained by **Fidonis**.

`qdrant-ingest` synchronises documents from remote or local sources (S3,
WebDAV, SFTP, SMB, FTP, Google Drive, Azure Blob, HTTP, local directories),
extracts their text through an Apache Tika sidecar, chunks them
format-aware, embeds them against any OpenAI-compatible endpoint, and writes
the vectors into a Qdrant collection. Jobs are declared in a single
`jobs.yaml`, run on cron schedules or manual triggers, and support three
modes: `full`, `append`, and `upsert`.

The catalog is plain YAML, edited in the files themselves. In a papAIa stack,
[`papaia-manager`](https://github.com/Fidonis/papaia-manager) offers pages for
the jobs, their runs, the Qdrant connections and the source credentials; it
writes the same files and has this service reload them.

It ships the ingestion pipeline, not the database: Qdrant, the embeddings
endpoint, and the Tika server are external and reached over their URLs.

```text
                    ┌──────────────────────────────────────┐
   jobs.yaml ──────▶│            qdrant-ingest             │
                    │                                      │
   S3 / WebDAV ────▶│  rclone ▶ Tika ▶ chunk ▶ embed ▶ ──┐ │
   SFTP / local     │  scheduler · SQLite state · guards │ │
                    │                                    │ │
                    │  REST /v1        MCP /mcp          │ │
                    └────────────────────────────────────┼─┘
                          ▲               ▲              │
                    bearer token     OIDC token          ▼
                     (operators)      (assistants)     Qdrant
```

## Quick start (Docker)

```bash
cp docker/.env.example docker/.env       # fill in the CHANGE_ME values
mkdir -p docker/config/catalog
cp docs/jobs.example.yaml docker/config/catalog/jobs.yaml
cp docs/connections.example.yaml docker/config/catalog/connections.yaml
docker compose -f docker/docker-compose.yml up -d
curl -H "Authorization: Bearer $QI_API_TOKEN" http://localhost:8300/v1/jobs
```

The container starts cleanly even without a catalog: `/health` answers `200`
with `{"status": "degraded"}` so missing files never turn into a restart loop.
The example `connections.yaml` declares one Qdrant instance. Adjust its `url`
and, for an instance that needs one, add an encrypted `api_key` (see
[docs/connections.md](docs/connections.md#api-keys-are-encrypted-at-rest)),
then point each job at a connection with `target.connection`.

## How it works

A **run** is one execution of one job and always follows the same phases:

1. **Sync** — `rclone` copies the source into a per-job cache directory. The
   sync is part of the run's causal chain, so a failed sync aborts the run
   before the scan phase can see a half-synchronised tree. Local sources are
   scanned in place and skip this phase.
2. **Prepare** — the embedding dimension is probed, the collection is created
   or verified (dimension and recorded model must match), and the four
   payload indexes are (re-)created.
3. **Scan** — the tree is walked, include/exclude filters are applied, and
   each file passes the four-stage change detection (see
   [docs/modes.md](docs/modes.md)).
4. **Extract, chunk, embed, write** — per document, in that order. A
   document's state row is committed only after all of its chunks are
   upserted, so an aborted run always resumes cleanly.
5. **Reconcile** — the generation sweep (`full`) or the vanished-source
   deletion (`upsert`). Destructive phases run only after a clean scan.

Every point carries `ingest_job` and `ingest_run` in its payload. That is
what lets several jobs share one collection: a job's scope is
`ingest_job == <job.id>`, and no job ever touches another job's points.

### Payload contract

| Field | Meaning |
|---|---|
| `text` | the chunk itself |
| `source` | canonical document URI, unique per collection, keyword-indexed |
| `acl_tags` | optional access tags, keyword-indexed |
| `acl_users` / `acl_groups` | optional persons and groups allowed to read the document, keyword-indexed; set per job or per folder, see [Access fields](docs/jobs-yaml.md#access-fields) |
| `ingest_job` / `ingest_run` | job scope and generation, keyword-indexed |
| `title`, `file_name`, `rel_path`, `source_label` | provenance |
| `chunk_index`, `total_chunks`, `file_type`, `media_type` | chunk metadata; `chunk_index` counts from 0 |
| `page_start`, `page_end` | the first and the last page (1-based) the chunk comes from; PDF only, absent where the page cannot be told |
| `file_mtime`, `file_size`, `content_sha256`, `ingested_at` | change tracking |
| `embedding_model`, `collection` | which model wrote this |

A collection created with `target.hybrid: true` also carries a sparse vector
`text-sparse` per point (computed by Qdrant's built-in `qdrant/bm25` model, IDF
applied at query time; Qdrant 1.15.3 or later); see
[Hybrid retrieval](docs/jobs-yaml.md#hybrid-retrieval).

A single `_collection_meta` point per collection records the embedding model
and vector dimension for query-time vectorisation. Its id is
`uuid5(9e3a5c2f-8b7d-4f1e-a6b3-2d8c9e4f1a02, <collection>)` — the one
constant that must match the consuming side bit for bit. The record may also
carry a `data_class` set by the side that manages the collection; the ingester
sends it as `x-papaia-data-class` on every embedding request and keeps it
when it rewrites the record (see
[Data class on embedding requests](docs/operations.md#data-class-on-embedding-requests)).

## Layout

`src/` is its own [uv](https://docs.astral.sh/uv/) project; there is no
virtual environment in the repository root.

```text
src/
  main.py  config.py            entry point and the QI_* settings catalog
  catalog/                      jobs.yaml schema, loader, ${env:} secrets
  connections/                  connections.yaml schema, loader, at-rest crypto, registry
  sources/                      rclone config and calls, filters, local scan
  extract/  chunk/              Tika client, format router, four chunkers
  embed/                        batch embedding client and rate limiting
  store/                        Qdrant writer, point ids, meta, indexes
  state/                        SQLite documents and run history
  engine/                       run execution, modes, guards, locks, service
  scheduler/                    APScheduler wiring and startup catch-up
  api/                          REST control plane
  mcp_app/                      MCP server, tools, OIDC validation
tests/                          pytest suite plus tests/functional/
docker/                         Dockerfile, compose file, .env.example
```

## Setup

### Prerequisites

- One or more reachable **Qdrant** instances and their api-keys. The ingester
  writes points and collection metadata directly. Instances are declared as
  named connections in `connections.yaml`, not in the environment.
- An **OpenAI-compatible embeddings endpoint** with the model enabled. Many
  self-hosted stacks ship their embedding model disabled by default — verify
  the model answers before the first run, or the dimension probe fails with a
  confusing 404.
- An **Apache Tika** server (`apache/tika:4.2.0-1`; 3.x servers work as
  well). OCR for scanned PDFs requires the larger `-full` variant; the
  standard image cannot do OCR and those documents are recorded as
  `skipped_no_text`.

### Install

```bash
cd src
uv sync
```

### Configure

Every setting is an environment variable with the `QI_` prefix; see
[docs/operations.md](docs/operations.md) for the full catalog. The minimum:

```bash
QI_EMBEDDING_API_URL=http://litellm:4000/v1
QI_EMBEDDING_API_KEY=…
QI_CONNECTIONS_SECRET=…   # encrypts the api-keys in connections.yaml and secrets.yaml
QI_TIKA_URL=http://tika:9998
QI_API_TOKEN=…            # required on every REST /v1 call
```

The embedding model is set per job in `jobs.yaml` (`defaults.embedding.model`
or per job), not in the environment. The job catalog lives at `QI_JOBS_FILE`
(default `/config/catalog/jobs.yaml`), the connection list at
`QI_CONNECTIONS_FILE` (default `/config/catalog/connections.yaml`) and the
encrypted source credentials at `QI_SECRETS_FILE` (default
`/config/catalog/secrets.yaml`); they are documented in
[docs/jobs-yaml.md](docs/jobs-yaml.md) and
[docs/connections.md](docs/connections.md).

### Run

```bash
cd src
uv run python main.py
```

### Run with Docker

`docker/docker-compose.yml` starts the ingester together with its Tika
sidecar and expects the embeddings endpoint to be reachable. The Qdrant
instances are declared in `connections.yaml`.

## `jobs.yaml`

```yaml
version: 1

defaults:
  embedding: {model: nomic-embed-text}
  chunking:  {words: 400, overlap: 50}
  safety:    {max_delete_ratio: 0.25, empty_source_guard: true}

jobs:
  - id: acme-reports
    source:
      type: s3
      label: acme-reports
      bucket: acme-corp-reports
      prefix: published/
      access_key_id: ${env:QI_SECRET_S3_ACCESS_KEY}
      secret_access_key: ${env:QI_SECRET_S3_SECRET_KEY}
    filters:
      include: ["**/*.pdf", "**/*.docx", "**/*.xlsx"]
    target:
      collection: corporate-knowledge
      connection: primary          # a name from connections.yaml
      acl_tags: ["dept:finance"]
    mode: upsert
    schedule:
      cron: "0 2 * * *"
```

**No credential value ever appears in `jobs.yaml`.** Every secret-typed field
accepts only the form `${env:QI_SECRET_<NAME>}`; a literal is a hard
validation error naming the job and field. That makes the file commit-safe by
construction, and a manipulated catalog cannot read other process variables.
The value behind a reference is looked up in the process environment first and
in the encrypted secret store `secrets.yaml` second, so a credential can be
added at runtime without a restart; see
[docs/jobs-yaml.md](docs/jobs-yaml.md#secrets).

The catalog lives at `QI_JOBS_FILE`, default `/config/catalog/jobs.yaml` —
a subdirectory of the config bundle, next to `connections.yaml` and
`secrets.yaml`; the bundle root holds the `.env`. The service only reads these
files. An installation that still keeps the file at the older
`/config/jobs.yaml` goes on working; move it to the new path when convenient.

Editing the file is safe at runtime: the catalog is re-read on a poll, on
`POST /v1/config/reload`, and at startup, each time against the current
`connections.yaml`. A catalog that fails validation
never replaces a working one — the previous registry keeps serving and the
errors appear under `GET /v1/config` and in `/health`. `POST /v1/config/validate`
answers "would this text load?" without writing or applying anything. A job
whose schedule did not change keeps its timer across a reload, so editing the
catalog does not push back an `every:` job.

## REST control plane

Every `/v1` route requires `Authorization: Bearer $QI_API_TOKEN`. `/health`
is free; `/metrics` follows `QI_METRICS_AUTH`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | status, loaded jobs, config error, dependency probes, `features` |
| GET | `/metrics` | Prometheus metrics |
| GET | `/v1/jobs` · `/v1/jobs/{id}` | catalog view, secrets redacted |
| POST | `/v1/jobs/{id}/run` | trigger a run (`mode`, `full_scope`, `dry_run`, `skip_sync`, `force`, `queue`, `delete_vanished`) |
| POST | `/v1/jobs/{id}/pause` · `/resume` | runtime-only scheduling switch |
| GET | `/v1/jobs/{id}/preview` | what a run would ingest, without running (`limit`) |
| GET | `/v1/jobs/{id}/documents` | the documents a job tracks and what happened to each (`status`, `q`, `run_id`, `order`, `limit`, `offset`) |
| GET | `/v1/jobs/{id}/quality` | documents whose extraction looks empty, scanned, garbled or incomplete ([curation](docs/curation.md)) |
| GET | `/v1/jobs/{id}/duplicates` | texts of the job the collection holds more than once ([curation](docs/curation.md#duplicates)) |
| POST | `/v1/jobs/{id}/review` | approve or reject documents waiting for review (`sources`, `decision`, `by`, `reason`) |
| GET · POST · DELETE | `/v1/jobs/{id}/blocks` | the block list: documents removed from the index that no run brings back |
| GET | `/v1/outbox` | change events waiting for delivery and the ones that failed ([change events](docs/change-events.md)) |
| GET | `/v1/runs` · `/v1/runs/{id}` | run history with counters, progress and events (`job_id`, `status`, `since`, `limit`) |
| DELETE | `/v1/runs/{id}` | cooperative abort |
| DELETE | `/v1/jobs/{id}/runs` | delete a job's run history, optionally for a period (`since`, `until`, `dry_run`, `confirm`) |
| GET | `/v1/collections` | points, indexes, embedding metadata |
| GET | `/v1/config` · POST `/v1/config/reload` | catalog state and reload |
| POST | `/v1/config/validate` | check catalog text (`{"raw": "..."}`) without writing it |
| GET | `/v1/orphans` · DELETE `/v1/orphans/{job_id}` | leftovers of renamed jobs |

`dry_run` runs sync, scan, change detection, and extraction and reports the
plan without embedding or writing anything. A run row says so (`dry_run`).
`skip_sync` leaves out the sync phase and scans the per-job cache directory as
it is; a local source is never synchronised anyway.

A run reports where it is while it works: `phase` (`syncing`, `scanning`,
`embedding`, `cleaning up`), `files_seen`, `files_done` and the file in hand
(`current`), written at every phase change and at most every two seconds in
between. The final counters are written when the run ends, as before.

`GET /v1/jobs/{id}/documents` answers `total` (over the filter), `counts` per
status (over the whole job) and one page of `items`, each with `source`,
`rel_path`, `status`, `last_error`, `indexed_at`, `chunk_count`, `size`,
`media_type`, `last_run_id` and `quality` (the quality flag or `null`). `order` is `path` (default) or `recent`; an
unknown `status` or `order` is a 422, an unknown job a 404.

`POST /v1/config/validate` takes `{"raw": "<catalog text>"}`, runs it through the
real loader against the connections and secrets this process has right now, and
answers `ok`, `errors` (`job_id`, `field`, `message`) and `jobs`. A catalog with
errors is still a 200; nothing is written or applied.

`GET /health` lists `features`, what this build offers beyond the original
surface (`run_progress`, `documents`, `validate`, `delete_runs`, `quality`,
`review`, `blocks`, `tables`, `change_events`, `secret_store`). A client that
talks to several releases checks the list instead of comparing versions.

`DELETE /v1/jobs/{id}/runs` deletes the runs of a job, with their event logs.
`since` (inclusive) and `until` (exclusive) limit it to the runs that started in
that period; both are ISO 8601 instants, a time without an offset is read as
UTC, and leaving both out means every run of the job. Without `confirm=true` it
answers 400, unless `dry_run=true`, which only counts. The job does not have to
be in the catalog, so the history of a removed job can be cleaned up. A run that
is still working is never deleted and is reported as `skipped_running`. The
answer is `matched`, `matched_events`, `deleted_runs`, `deleted_events`,
`skipped_running` and `dry_run`. It is not an MCP tool; see
[`docs/operations.md`](docs/operations.md#deleting-run-history).

`delete_vanished: false` skips the deletion phase of an `upsert` run: new
documents are added and changed ones replaced, but nothing that is missing
from the scan is removed. It is meant for callers that feed documents in
batches and remove the files afterwards. It defaults to `true` and is refused
with 422 for any other mode; see [`docs/modes.md`](docs/modes.md#upsert--add-and-update).

## Managing the catalog

`jobs.yaml`, `connections.yaml` and `secrets.yaml` are plain files: edit them
on the host and the service picks the change up (see above). In a papAIa stack,
[`papaia-manager`](https://github.com/Fidonis/papaia-manager) manages them from
the browser. The service itself has no web interface; the `/ui` path that
earlier releases served is gone and answers `404`. `QI_UI_*` values left in an
existing environment are ignored, so a deployment that still sets them starts as
before, and the `qdrant-ingest-ui` OIDC client can be deleted from the identity
provider.

## MCP tools

The MCP endpoint is served at `QI_MCP_PATH` (default `/mcp`) and is secured
with OIDC: a bearer token validated against the issuer's JWKS, carrying the
configured audience and the operator role (realm or client role). A token a
module obtained by token exchange for that audience is accepted on the same
terms.

`list_ingest_jobs` · `get_ingest_job` · `trigger_reindex` ·
`get_ingest_status` · `list_ingest_runs` · `get_ingest_run` ·
`list_ingest_collections` · `reload_ingest_config` · `describe_access` ·
`check_access`

`describe_access` and `check_access` answer with the caller's own rights on
jobs and collections, without side effects. Every tool's input is checked
against a declared schema; effects, data classes and the catalog entry to
declare are in [docs/catalog.md](docs/catalog.md).

There is deliberately **no destructive tool**: no orphan cleanup, no
collection deletion, no run cancellation, no deletion of run history. `trigger_reindex` may only pick a
mode that is no more destructive than the configured one — `append` always,
`upsert` for upsert and full jobs, and `full` only where the job sets
`mcp_allow_full: true`. An assistant should be able to start a reindex, never
to destroy an index.

## Local development

```bash
cd src
uv run ruff check ..
uv run mypy .
uv run pytest -q
yamllint .                 # from the repository root
```

`tests/functional/` holds a self-contained Docker stack (Qdrant, Tika, a
deterministic embeddings stub, and the built image) that walks every mode
end to end. See its README; it is not part of the CI run.

## About Fidonis

Fidonis builds and operates self-hosted, OIDC-secured AI infrastructure.
More at [fidonis.de](https://fidonis.de).

## License

MIT — see [LICENSE](LICENSE).

- Trademarks: [TRADEMARK.md](TRADEMARK.md)
- Third-party licenses: [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)
- Contributions are Inbound = Outbound, see [CONTRIBUTING.md](CONTRIBUTING.md)
