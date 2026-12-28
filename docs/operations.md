# Operations

## Environment catalog

All variables carry the `QI_` prefix; `OIDC_ISSUER` is the one exception, so
it can be shared verbatim with the surrounding stack.

### Required

| Variable | Meaning |
|---|---|
| `QI_EMBEDDING_API_URL` | OpenAI-compatible base URL |
| `QI_EMBEDDING_API_KEY` | bearer token for the embeddings endpoint |
| `QI_API_TOKEN` | bearer token required on every REST `/v1` call |

The Qdrant instances jobs write to are **not** environment variables. They are
declared in `connections.yaml` — see [connections.md](connections.md). The embedding model is a `jobs.yaml` concern
too (`defaults.embedding.model` or per job).

### Common

| Variable | Default | Meaning |
|---|---|---|
| `QI_CONNECTIONS_SECRET` | — | key the encryption of the connection api-keys and of the source credentials in `secrets.yaml` is derived from; needed to store and to read such a value; a catalog that stores none works without it |
| `QI_TIKA_URL` | `http://qdrant-ingest-tika:9998` | Tika server |
| `QI_JOBS_FILE` | `/config/catalog/jobs.yaml` | job catalog path |
| `QI_JOBS_FILE_LEGACY` | `/config/jobs.yaml` | older catalog location, served only while `QI_JOBS_FILE` does not exist |
| `QI_SECRETS_FILE` | `/config/catalog/secrets.yaml` | encrypted source credentials, read at run time (needs `QI_CONNECTIONS_SECRET`) |
| `QI_CONNECTIONS_FILE` | `/config/catalog/connections.yaml` | connection list path |
| `QI_JOBS_RELOAD_INTERVAL` | `30` | poll of the catalog, connections and secrets files in seconds, `0` disables it |
| `QI_EMBED_META_COLLECTION` | `_collection_meta` | collection that holds the embedding contract record of every collection; a job cannot target it |
| `QI_RBAC_ACL_COLLECTION` | `_rbac_acl` | access-control collection of the surrounding RBAC layer; a job cannot target it |
| `QI_TIMEZONE` | `UTC` | scheduler timezone (IANA name) |
| `QI_HTTP_HOST` / `QI_HTTP_PORT` | `0.0.0.0` / `8300` | control-plane bind |
| `QI_MCP_PATH` | `/mcp` | MCP endpoint path |
| `QI_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

`QI_STATE_DIR` (`/data/state`), `QI_CACHE_DIR` (`/data/cache`) and
`QI_LOCAL_DIR` (`/data/local`) are the container's data paths. They are fixed in
the image and meant to be reached through volume mounts, not changed: local
sources must live below `QI_LOCAL_DIR`.

The compose file reads two more variables that the service never sees:
`QI_CONFIG_DIR` (default `./config`) is the host directory mounted at `/config`,
and `QI_TIKA_HEAP` (default `2g`) sizes the Tika sidecar's Java heap.

### Connection registry

Needed only for `${connect:<account>}` references in `jobs.yaml` (see
[jobs-yaml.md](jobs-yaml.md#from-a-connection-registry)).

| Variable | Default | Meaning |
|---|---|---|
| `QI_CONNECT_URL` | — | base URL of papaia Connect; unset means no registry |
| `QI_CONNECT_TOKEN_URL` | — | token endpoint of the identity provider (client credentials) |
| `QI_CONNECT_CLIENT_ID` | `svc-rag-ingest` | the service account the accounts belong to |
| `QI_CONNECT_CLIENT_SECRET` | — | its client secret |
| `QI_CONNECT_SERVICE` | `rag` | the service the registry maps that client to |
| `QI_CONNECT_CA_FILE` | — | CA bundle for the registry and the token endpoint, if not public |
| `QI_CONNECT_CLIENT_CERT` / `QI_CONNECT_CLIENT_KEY` | — | client certificate when the registry requires mutual TLS |
| `QI_CONNECT_TIMEOUT` | `15` | seconds per request |

The token must carry the registry's audience (`papaia-connect`); the
identity provider's client sets that. With `QI_CONNECT_URL` set but the token
endpoint or secret missing, the service starts without a registry and logs
why.

### Throughput and limits

| Variable | Default | Meaning |
|---|---|---|
| `QI_MAX_CONCURRENT_JOBS` | `2` | scheduler worker threads |
| `QI_EMBED_CONCURRENCY` | `2` | concurrent embedding requests, globally |
| `QI_EMBED_BATCH_SIZE` | `32` | chunks per embedding request |
| `QI_EMBED_RETRIES` | `3` | retries before a run fails |
| `QI_EMBED_RPS` | `0` | token-bucket rate limit, `0` disables it |
| `QI_MAX_FILE_BYTES` | `209715200` | larger files become `skipped_too_large` |
| `QI_ARCHIVE_MAX_ENTRIES` | `5000` | entries of a ZIP archive a job expands; beyond a limit it is refused ([Archives](jobs-yaml.md#archives)) |
| `QI_ARCHIVE_MAX_BYTES` | `2147483648` | bytes of all its files unpacked |
| `QI_ARCHIVE_MAX_RATIO` | `100` | its unpacked size in relation to the archive |
| `QI_SHEET_ROWS` | `40` | data rows per spreadsheet chunk |
| `QI_MIN_CHARS_PER_PAGE` | `100` | scanned-PDF heuristic |
| `QI_LOCK_TIMEOUT` | `60` | seconds to wait for the collection lock |
| `QI_RUN_HISTORY_LIMIT` | `200` | runs kept per job |
| `QI_SHUTDOWN_GRACE` | `30` | seconds to let running jobs finish |

Job parallelism and embedding parallelism are separate axes on purpose: the
embeddings endpoint is one shared bottleneck no matter how many jobs run, so
four jobs may sync and extract at once while only two embed.

### Extraction

| Variable | Default | Meaning |
|---|---|---|
| `QI_TIKA_TIMEOUT` | `300` | client timeout in seconds |
| `QI_TIKA_OCR_LANGUAGE` | `deu+eng` | OCR languages (needs the `-full` image; Tika 3.x only, see below) |
| `QI_TIKA_PDF_OCR_STRATEGY` | `auto` | Tika PDF OCR strategy (Tika 3.x only, see below) |
| `QI_TIKA_SNIFF_UNKNOWN` | `false` | send unknown extensions to Tika and route by detected type |

The client works against Tika 3.x and 4.x servers. The two OCR settings travel
as `X-Tika-*` request headers, which Tika 4.x no longer reads: against a 4.x
server, OCR languages and the PDF OCR strategy are set in the Tika server's own
configuration (the tesseract engine under `engines`, named in
`text-recognizers`, and `pdf-parser` for the strategy). Both settings still
count towards the extraction parameters, so changing them re-extracts
documents either way.

#### Docling (optional)

A job with `extraction.engine: docling` (see [jobs-yaml.md](jobs-yaml.md#extraction))
sends documents, spreadsheets, presentations, HTML and images to a
[docling-serve](https://github.com/docling-project/docling-serve) instance
instead of Tika. docling-serve recognises the layout: reading order, heading
levels and tables come back as markdown. A chunker for converted markdown then
splits it at headings and blocks; a long table is cut into groups of whole
rows, each repeating the table header. Only the conversion of docling-serve is used; its own chunker would
load a tokenizer from the network and is never called.

| Variable | Default | Meaning |
|---|---|---|
| `QI_DOCLING_URL` | — | base URL of docling-serve, e.g. `http://docling:5001`; unset = no job may use docling |
| `QI_DOCLING_API_KEY` | — | sent as `X-Api-Key` when docling-serve sets `DOCLING_SERVE_API_KEY` |
| `QI_DOCLING_TIMEOUT` | `900` | seconds one document may take, submit to result |
| `QI_DOCLING_POLL_WAIT` | `5` | seconds each status poll waits on the server |
| `QI_DOCLING_OCR_LANGUAGES` | `de,en` | OCR languages as BCP-47 tags, comma-separated |

The conversion runs over the asynchronous endpoints of docling-serve, so a
long PDF on a CPU-only host is not cut off by the server's synchronous wait.
Pictures are replaced by a placeholder and never sent to a model. Mail stays
with Tika, which also returns the attachments; markdown, text and data files
are read directly as before. Tested against docling-serve 1.40.0.

OCR uses the engine docling-serve picks by default (RapidOCR in the CPU image,
which handles one language and takes the first of `QI_DOCLING_OCR_LANGUAGES`).
It reads German umlauts and ß correctly. The image ships no German model for
Tesseract.

After every run that used docling, the ingester asks docling-serve to drop
results older than `QI_DOCLING_TIMEOUT` + 60 s: the result of a task it gave
up on would otherwise stay in the server's memory. Below `DEBUG`, request URLs
are kept out of the log, because a task id is all it takes to fetch a result.

**Running docling-serve.** docling-serve authorises with one static key and
does not tie a result to the caller who submitted it, so it belongs on a
network only the ingester can reach, with no published port and no route out.
Its defaults are made for a shared, interactive service; for this use, set:

| Variable | Value | Why |
|---|---|---|
| `DOCLING_SERVE_API_KEY` | generated per installation | the key the ingester sends |
| `DOCLING_SERVE_ENABLE_UI` | `false` | no browser UI |
| `DOCLING_SERVE_ENABLE_CALLBACKS` | `false` | defaults to `true`; would let a caller make the server send requests to any address |
| `DOCLING_SERVE_ENABLE_REMOTE_SERVICES` | `false` | no calls to external model APIs |
| `DOCLING_SERVE_ALLOW_EXTERNAL_PLUGINS` | `false` | no plugins beyond the image |
| `DOCLING_SERVE_SINGLE_USE_RESULTS` | `true` | a result is removed once fetched |
| `DOCLING_SERVE_RESULT_REMOVAL_DELAY` | `30` | seconds until a fetched result is removed (default 300) |
| `DOCLING_SERVE_MAX_DOCUMENT_TIMEOUT` | `900` | matches `QI_DOCLING_TIMEOUT` (default seven days) |
| `DOCLING_SERVE_MAX_FILE_SIZE`, `DOCLING_SERVE_MAX_NUM_PAGES` | e.g. `104857600`, `1000` | unlimited by default |
| `DOCLING_SERVE_ENG_LOC_NUM_WORKERS`, `UVICORN_WORKERS` | `1` | bounded CPU; asynchronous tasks need a single uvicorn worker |
| `DOCLING_SERVE_SCRATCH_PATH` | a tmpfs mount | uploads never touch a disk or a backup |

Give the container memory, CPU and process limits, so a large PDF cannot
starve the embedding model on the same host. The CPU image is about 8 GB and
holds all models it uses (`artifacts_path is set … No model weights will be
downloaded at runtime` in its log). `tests/functional/docling.compose.yml`
runs it with exactly this configuration.

### Change events

Off unless `QI_EVENTS_TARGET_URL` is set; see [change-events.md](change-events.md).

| Variable | Default | Meaning |
|---|---|---|
| `QI_EVENTS_TARGET_URL` | — | receiver address, `/<event type>` is appended |
| `QI_EVENTS_SECRET` | — | signing secret, base64, at least 32 bytes decoded |
| `QI_EVENTS_SOURCE` | derived | CloudEvents `source` |
| `QI_EVENTS_CA_FILE` | — | CA bundle for an `https` receiver with a private CA |
| `QI_EVENTS_TIMEOUT` | `10` | seconds per delivery attempt |
| `QI_EVENTS_MAX_AGE` | `259200` | seconds an undeliverable event is retried before it expires |

### Security

| Variable | Default | Meaning |
|---|---|---|
| `QI_REST_AUTH` | `token` | reserved axis; `token` is the only implemented value |
| `QI_METRICS_ENABLED` | `true` | expose `/metrics` |
| `QI_METRICS_AUTH` | `true` | require the bearer token on `/metrics` |
| `OIDC_ISSUER` | — | issuer URL; **unset disables the MCP endpoint** |
| `QI_OIDC_AUDIENCE` | `mcp-qdrant-ingest` | expected `aud` claim |
| `QI_OIDC_OPERATOR_ROLE` | `qdrant-ingest-operator` | required realm role |
| `QI_OIDC_JWKS_CACHE_TTL` | `3600` | discovery and JWKS cache TTL |
| `QI_OIDC_JWKS_URL` | — | internal address of the signing keys (for example `https://keycloak:8443/realms/papaia/protocol/openid-connect/certs`); set, the keys are fetched from there and no discovery document is read. An unprefixed `OIDC_JWKS_URL` is ignored |
| `QI_OIDC_DISCOVERY_URL` | — | internal address of the discovery document, used to find the keys when `QI_OIDC_JWKS_URL` is not set |

Without either internal address the discovery document and the keys are
fetched through `OIDC_ISSUER`, as before. With one of them the container needs
no route to the public issuer URL. The `iss` claim is still checked against
`OIDC_ISSUER` exactly, never against the issuer an internal discovery document
names, since the tokens carry the public one. An internal address with a
certificate of a private authority needs that authority in the container's
trust store (`SSL_CERT_FILE`).

Do not publish the control plane on a public hostname. It is a mutation API
authenticated by a static token; its threat model is "another container on
this bridge", not the open internet.

#### Data class on embedding requests

Every embedding request of a run, the dimension probe included, carries the
header `x-papaia-data-class` with the data class of the target collection. A
gateway in front of the embeddings endpoint can use it to refuse a model that
is not cleared for that data. The scale, in ascending order:

`public` < `internal` < `partner_contact` < `personal` < `employee` <
`confidential` < `special` < `professional_secret`

The class is read once per run from the field `data_class` of the
collection's `_collection_meta` record. The side that manages the collection
writes it; the ingester only reads it and keeps it when it rewrites the
record after a run. There is no job setting and no environment variable for
it.

| Record | Class sent |
|---|---|
| no record, or no `data_class` field | `internal` |
| one of the eight values above | that value |
| anything else (unknown name, other case, empty, not a string) | `professional_secret`, and a warning event on the run |

The class of every run is logged at `INFO`:
`[job-a] run <id> embeds for collection 'col-a' with data class 'internal'`.
The class is not written into the point payloads.

## Format coverage

| Class | Formats | Extraction | Chunker |
|---|---|---|---|
| markdown | `.md .markdown .mdx` | direct UTF-8 read, **never Tika** | heading-aware |
| plaintext | `.txt .log .rst .adoc` | direct read | paragraph window |
| data | `.json .yaml .yml` | direct read, pretty-printed | paragraph window |
| document | `.pdf .doc .docx .odt .rtf .epub` | Tika `/rmeta/text` | paragraph window |
| spreadsheet | `.xlsx .xls .ods` / `.csv .tsv` | Tika / direct | row groups with a repeated header; with `chunking.table` one chunk per row, group or sheet ([jobs-yaml.md](jobs-yaml.md#tables)) |
| presentation | `.pptx .ppt .odp` | Tika | one chunk per slide, deck title prefixed |
| web | `.html .htm .xml` | Tika | paragraph window |
| email | `.eml .msg` | Tika | body; attachments with `expand_embedded` |
| image | `.png .jpg .jpeg .tiff` | Tika OCR (`-full` only) | paragraph window |
| archive | `.zip` | its files, each by its own class, with [`expand_archives`](jobs-yaml.md#archives); otherwise not ingested | per file |
| archive | `.tar .7z` | not ingested | — |

A PDF is requested from Tika as `/rmeta/xml` instead of `/rmeta/text`: the
same parse as XHTML, in which every page is a `<div class="page">`. The text
read from it is identical to the plain text, so nothing is re-embedded for it;
what it adds is `page_start` and `page_end` on every chunk, the pages the
chunk's first and last word stand on. Documents indexed before this keep their
points as they are and gain the two fields when they change or at the next
`full` run. A chunk whose words cannot be found in the text again carries
neither field, never a guessed page.

With `extraction.engine: docling`, the classes document, spreadsheet
(`.xlsx .xls .ods`), presentation, web (`.html .htm`) and image are converted
by docling-serve instead. The markdown it returns is split at headings and
blocks, and a long table into row groups that repeat its header (chunk
strategy `auto`). The payload field `extraction` names the extractor of every point:
`native`, `tika` or `docling`.

`chunking.max_chars` caps every chunk at a number of characters after the
chunker has run, cutting at paragraph, line or word breaks where it can.
Word counts alone do not bound the tokens: a spreadsheet row or table line
without spaces is a single "word" of thousands of characters.

Markdown bypassing Tika is a correctness requirement, not an optimisation:
Tika's plaintext handler strips the `#` markers, which are the only signal
the heading-aware chunker has.

`CHUNKER_VERSION` is a module constant that feeds `params_sha`. Bumping it in
a release forces a clean re-embedding on the next run.

## Failure scenarios

| Scenario | Behaviour |
|---|---|
| **A chunk is longer than the model's context** | the endpoint rejects it (llama.cpp and LocalAI answer `larger than the max context size`, OpenAI `maximum context length`). The batch is embedded chunk by chunk, and a rejected chunk is halved and embedded again, at most six times. Only if a piece still does not fit is that one document recorded as `failed_embed`; the run continues. Set `chunking.max_chars` to avoid the extra requests |
| **docling-serve fails on a document** | with `extraction.fallback: true` (the default) the same file is extracted with Tika and a warning names the reason; with `false` the document becomes `failed_extract`. The run continues either way |
| **Embeddings endpoint dies mid-run** | the batch is retried `QI_EMBED_RETRIES` times, then the run fails. Committed documents stay; **no sweep, no delete phase**. The next run resumes at the first uncommitted document |
| **Dimension conflict** | `ensure_collection` raises before any write, naming the existing dimension, the model's dimension, and the way out (`full_scope: collection`) |
| **Rebuild for another model fails, or the container stops** | the collection is searched as before; `_rebuild_<hash>` is removed at the end of the run or at the next startup. If the stop hit the switch itself, the next startup finishes it ([modes.md](modes.md#changing-the-model-without-an-empty-collection)) |
| **A searched document fails during a rebuild for another model** | the run ends as `aborted_guard` and the collection is searched as before; remove the cause and run again, or force the run ([modes.md](modes.md#changing-the-model-without-an-empty-collection)) |
| **Collection declares an unknown data class** | the run embeds with `professional_secret` (fail closed) and records a warning event naming the value; a gateway that does not clear the model for that class rejects the requests, and the run fails like any embedding failure |
| **Two jobs, one collection, different models** | a validation error at load time, visible under `GET /v1/config`. Second line of defense: `ensure_collection` compares against `_collection_meta` |
| **rclone auth failure** | non-zero exit ⇒ `status=failed`, `sync_stderr_tail` stored, the scan phase is never entered, **nothing is deleted** |
| **Tika OOM on a huge PDF** | never reached — `QI_MAX_FILE_BYTES` skips it. For smaller files the forked parser child dies, the server survives, the ingester sees a 5xx, retries twice, and records `failed_extract` for that one document |
| **Tika hangs** | `QI_TIKA_TIMEOUT` client-side; the document becomes `failed_extract` and the run continues |
| **Tika busy** | a 4.x server answers 429 when all of its forked parsers are in use. The ingester waits as long as `Retry-After` says (at most 30 s per attempt), retries twice, and otherwise records `failed_extract` for that document |
| **Full run collides with a scheduled upsert** | the exclusive collection lock serialises them. The upsert waits `QI_LOCK_TIMEOUT`, then records `aborted_lock` and runs at the next tick |
| **Container restart mid-run** | SIGTERM stops cooperatively between documents and marks the run `interrupted`. SIGKILL leaves a `running` row, which is reconciled to `interrupted` at the next startup. At most one document's work is lost, and that document is detected as changed next time |
| **State volume lost** | `upsert` re-extracts and re-embeds everything (correct, expensive) and deletes nothing (an empty state means nothing vanished). `append` with `append_probe: auto` detects it and rebuilds from the source facet. `full` is unaffected by construction |
| **Cache volume lost** | rclone re-downloads with fresh modtimes ⇒ stage 1 says "changed" ⇒ stage 2 says "unchanged" ⇒ modtimes are advanced and **nothing is re-embedded** |
| **Nextcloud rights cannot be read** | the run fails before it writes anything (`rights: Nextcloud answered GET ... with 403`); the points keep the rights of the last successful run |
| **A Nextcloud group is not mapped** | the folders it may read are readable by nobody; the run warns with the group's name until `group_map` names it |
| **A stored secret cannot be decrypted** | the jobs that reference it are not valid (`the stored secret 'X' cannot be decrypted`), `/health` is `degraded` and names `secrets.yaml`. Usually `QI_CONNECTIONS_SECRET` changed; store the secret again |
| **`jobs.yaml` edited badly** | the previous registry keeps serving; errors under `GET /v1/config` and `/health.config_error` |
| **Job renamed** | its old points become orphans, are detected at reload, listed under `GET /v1/orphans`, and cleaned with `DELETE /v1/orphans/{job_id}?confirm=true` |
| **The egress proxy refuses a source** | with `HTTPS_PROXY` set (see [Behind an egress proxy](#behind-an-egress-proxy)) a 403 of the proxy fails the sync with its own error code: `egress_refused: <reason> <host>:<port>: <step>`, where `<reason>` is the proxy's `X-Papaia-Error` (`not_allowed`, `blocked_address`, `protected_host`, `unresolvable`) and `<step>` names what the operator does. **Nothing is deleted** |
| **Microsoft Graph or IMAP refuses or is unreachable** | the sync fails like an rclone sync: `status=failed`, the reason in `sync_stderr_tail` (never a credential), **nothing is deleted** |
| **Delta link expired (HTTP 410)** | the drive is listed in full; unchanged files are not downloaded again |
| **UIDVALIDITY changed** | the folder is read again in full; the old mails' points are deleted as vanished, subject to `max_delete_ratio` |
| **Qdrant unreachable at startup** | the API stays up in `degraded` state so operators can read configuration and history; jobs fail with a clear message rather than crash-looping |

## Behind an egress proxy

With `HTTPS_PROXY` (or `https_proxy`) set, every connection to a source goes
through that proxy as an HTTP `CONNECT` tunnel, except for the hosts in
`NO_PROXY` (names, `.domain` suffixes, addresses and CIDR ranges). A proxy that
only tunnels, such as papaia's egress proxy, is enough for every source type
except plain `http`:

| Source | How it passes the proxy |
|---|---|
| `webdav`, `s3`, `azureblob`, `gdrive`, `http` over https | rclone's HTTP client reads `HTTPS_PROXY` |
| `sharepoint`, `onedrive` | the Graph client reads `HTTPS_PROXY` |
| `sftp`, `ftp` | the remote gets rclone's `http_proxy` option, set to the proxy |
| `smb` | rclone's smb backend has no proxy option: for the duration of the sync the ingester listens on a loopback port and opens one tunnel to the share's `host:445` per connection rclone makes there |
| `imap` | the session's socket is a tunnel to `host:port`; TLS or STARTTLS runs end to end inside it and the server's certificate is checked against `host` as without a proxy |

The proxy decides each tunnel by `host:port`, so its allow list needs the
source's host and port (`ftp` in passive mode also its data ports: the server
announces them, and they are opened through the proxy as well). When the proxy
refuses a tunnel (403), the run fails with `egress_refused` and the proxy's
reason; for sources rclone reads, the ingester asks the proxy once more for the
source's host after the failed sync, since rclone reports a refusal only as
text.

## Microsoft 365 and IMAP sources

The `sharepoint`, `onedrive` and `imap` sources (see
[jobs-yaml.md](jobs-yaml.md#sharepoint-and-onedrive)) keep their position —
the delta link, the drive item tree, the UIDs per folder — in
`<state_dir>/<type>-<job id>.json`, next to the state database. Deleting that
file makes the next run read the source in full; nothing is embedded again
for files whose content did not change. If the cache directory is lost, the
next run notices and reads everything again as well.

### App registration in Entra ID

1. Register an application (single tenant) and upload the certificate's public
   part under *Certificates & secrets*. Do not create a client secret; the
   ingester signs its token requests with the private key.
2. Grant **application** permissions on Microsoft Graph and give admin
   consent. The API reference lists `Files.Read.All` as the least privileged
   application permission for everything the source calls (drive delta,
   content download, item permissions); `Sites.Read.All` works as well.
   Resolving a site by its path (`site:`) also needs `Sites.Read.All`; with
   `drive_id` it does not.
   - `Sites.Selected` (read access to chosen sites only) is not listed for
     these calls in the API reference; test it before relying on it.
   - `rights.track_sharing_changes: true` is documented to need
     `Sites.FullControl.All`. Without it, permission changes are picked up by
     `rights.refresh_hours`.
3. Store the private key and the certificate as one PEM secret and reference
   it as `certificate`.

No write permission is needed or used.

### IMAP mailbox

Use a dedicated account, or a mailbox the account may read, with IMAP enabled
and TLS on port 993 (or STARTTLS on 143). The account only needs to read the
configured folders; the ingester never changes flags, moves or deletes.
Servers that allow IMAP only with OAuth (for example Exchange Online) are not
supported by this source yet.

## Renamed jobs and orphans

A job id is part of every point's payload and of its point ids. Renaming a
job in `jobs.yaml` therefore leaves points behind that no job will ever
sweep. The reload detects any `job_id` present in the state but absent from
the catalog and logs it; `GET /v1/orphans` lists them with collection, point
count, and state rows, and `DELETE /v1/orphans/{job_id}?confirm=true` removes
both. This is deliberately **not** exposed over MCP. The job's run history is not
part of it; see [Deleting run history](#deleting-run-history).

An orphan's job is gone from the catalog, so which connection it used is
unknown. Orphan point counts and deletions are therefore attempted across
**every** connection currently defined in `connections.yaml`; a connection
that has since been removed leaves its orphan points untouched (the state
rows are still cleaned).

## Deleting run history

Every run keeps a row and an event log in the state database. After each run a
job is cut back to its newest `QI_RUN_HISTORY_LIMIT` runs (200 by default), but
only by one of its own runs, so a job that was removed from the catalog keeps
its history for good. `DELETE /v1/jobs/{job_id}/runs` removes it on request:

```
DELETE /v1/jobs/{job_id}/runs?since=2026-01-01T00:00:00Z&until=2026-04-01T00:00:00Z&confirm=true
```

- `since` is inclusive, `until` exclusive, and both compare the time a run
  *started*. Leave both out for the whole history of the job. A `since` later
  than `until` is a 422.
- Without `confirm=true` the call is refused. With `dry_run=true` it counts and
  deletes nothing: `matched` runs and `matched_events` events would go.
- A run that is `running` is never deleted (the answer counts it as
  `skipped_running`); abort it first with `DELETE /v1/runs/{id}` and delete it
  afterwards.
- Qdrant and the `documents` table are not touched. What a job embedded is
  removed with the leftovers flow above, and deleting it is a different act:
  change detection relies on those rows.

What changes for a job that is still in the catalog: its last run and its last
successful run are the newest ones that are left, so a job with
`run_on_startup: if_missed` whose successful runs are all gone is treated as
never run and starts at the next start of the service. `last_run_id` of a
document, and the `run_id` filter of `GET /v1/jobs/{id}/documents`, can name a
run that no longer exists; that is cosmetic.

## State database

`ingest.db` below `QI_STATE_DIR` holds the documents a job tracks and the run
history. Its schema migrates **forward only**: at startup every step the
database has not received is applied in one transaction, and a database written
by a newer release is refused instead of read. If one step fails, none is kept.
Going back to an older release therefore means restoring the state volume from
before the upgrade (or starting with an empty one, see the failure scenarios
above).

| Version | Change |
|---|---|
| 1 | `documents`, `runs`, `run_events`, `schema_meta` |
| 2 | progress columns of a run (`dry_run`, `files_done`, `phase`, `current`) |
| 3 | `documents.rights_sha`, the access fields last written |
| 4 | `job_rights`, the rights a rights provider derived at a job's last run |
| 5 | `documents.extraction`, the extractor of a document (`native`, `tika`, `docling`); `NULL` for rows written before |
| 6 | `document_quality`, `document_approvals`, `document_blocks`, `change_ledger`, `change_outbox` |
| 7 | `documents_parked`, the rows of a collection while it is rebuilt |

No step changes `params_sha`, so an upgrade never
re-embeds a document by itself.

## Tuning the chunking

Two endpoints try chunking and extraction settings on a few files of a job without touching
its collection, its state or its run history. Both read the files as the
job's last sync left them (a local source as it is), so a remote source needs
one run or dry run first; without any file the answer is `409`. Files are
named by their path relative to the source root, as the document listing names
them, and only paths the job's own scan yields are accepted (`422` otherwise).
At most 10 files per request; without `files`, `sample` files (default 3) are
spread over the scan. `chunking` is laid over the job's own settings, so
`{"words": 300}` keeps the job's overlap; the result must still be valid.
`chunking.max_chars` sets a cap (at least 200), and `"max_chars": null`
removes the job's cap for the variant. `extraction` (`engine`, `fallback`) is
laid over the job's `extraction` the same way and checked like a job's:
`{"engine": "docling"}` is refused with `422` unless `QI_DOCLING_URL` is set.
A file that docling fails on is skipped (`failed_extract`) when the variant
turns `fallback` off, and extracted with Tika otherwise.

### Preview

```
POST /v1/jobs/{job_id}/chunk-preview
{"files": ["manuals/pump.pdf"], "chunking": {"words": 300, "overlap": 30},
 "extraction": {"engine": "docling"}, "max_chunks": 50}
```

Extracts and chunks, embeds and writes nothing:

```json
{
  "job_id": "manuals",
  "chunking": {"strategy": "auto", "words": 300, "overlap": 30, "max_chars": null},
  "extraction": {"engine": "docling", "fallback": true},
  "files": [
    {"rel_path": "manuals/pump.pdf", "size": 48211, "status": "ok", "error": null,
     "media_type": "application/pdf", "extraction": "docling", "notes": [],
     "chunk_count": 14, "truncated": false,
     "chunks": [{"index": 0, "text": "...", "chars": 1841, "words": 300,
                 "page_start": 1, "page_end": 2}]}
  ],
  "summary": {"files": 1, "chunks": 14, "min_chars": 402, "max_chars": 1985, "avg_chars": 1710}
}
```

`status` is `ok`, `no_text`, `unsupported`, `too_large` or `failed_extract`
(with `error`). Per file, `extraction` names the extractor that produced the
text (`native`, `tika` or `docling`, after any fallback) and `notes` says why
docling fell back to Tika.

### Sandbox

```
POST /v1/sandbox
{"job_id": "manuals", "files": [], "sample": 5, "chunking": {"words": 300},
 "extraction": {"engine": "docling", "fallback": true}, "ttl_seconds": 3600}
```

answers `202` and builds, in the background, a temporary collection
`_tune_<id>` on the job's connection: the sample, extracted and chunked with
the variant, embedded with the job's model and written with the job's access fields
(`acl_tags`, `acl_users`, `acl_groups`, per folder as a run would write them),
with the job's `hybrid` setting. A job whose source derives its rights per
folder (`rights.provider`) is the exception: its sandbox points carry
`acl_tags` and empty `acl_users` and `acl_groups`, so they are readable by
nobody instead of by everyone the job-wide lists name; the record says so with
`"rights": "none"` (otherwise `"job"`).

For a SharePoint, OneDrive or IMAP job the sample comes from the files the
last run cached; they are extracted under their real names, and the sandbox
points carry the source's own fields (`item_name`, `item_path`, `web_url`,
`mail_folder`, …) as a run writes them. A graph source with
`rights.provider: graph` counts as deriving its rights, like Nextcloud.

A request may name the sandbox's readers explicitly:

```
POST /v1/sandbox
{"job_id": "manuals", "readers": {"users": ["jdoe"], "groups": ["/tuning"]}}
```

Every sandbox point then carries exactly these values in `acl_users` and
`acl_groups` (sorted, without duplicates), in place of the job's rights or a
provider's empty lists; `acl_tags` stay the job's. The record reports
`"rights": "readers"` and the lists under `readers` (`null` without them).
`readers` needs at least one user or group: `{}` or two empty lists are refused
with `422`, as is an unknown field. This lets a measurement search the sandbox
under its own identity on a search side that filters by `acl_users` and
`acl_groups`, also for a job with a rights provider. The sandbox lives at most
`ttl_seconds` and holds only the sample, so the readers should be the person
running the measurement. `GET /health` lists the feature `sandbox_readers`
when the build accepts `readers` (an older build refuses the field with `422`).

Its `_collection_meta` record carries the target collection's `data_class` and
a `sandbox` record:

```json
{"id": "3f9c0a1b2d4e", "collection": "_tune_3f9c0a1b2d4e", "job_id": "manuals",
 "target_collection": "manuals", "connection": "primary", "status": "building",
 "created_at": "...", "expires_at": "...", "chunking": {...},
 "extraction": {"engine": "docling", "fallback": true}, "hybrid": false,
 "rights": "job", "readers": null, "files": ["..."], "documents": 0, "chunks": 0, "indexed": [], "skipped": [],
 "error": null, "data_class": "internal", "embedding_model": "nomic-embed-text"}
```

`indexed` grows by one entry per document written,
`{"rel_path": "...", "extraction": "docling", "chunks": 12, "notes": []}`, and
every point carries the payload field `extraction` as a run writes it.

`GET /v1/sandbox/{id}` shows the same object; `status` becomes `ready` or
`failed` (with `error`). `GET /v1/sandbox` lists all sandboxes,
`DELETE /v1/sandbox/{id}` removes one at once. `ttl_seconds` lies between 60
and 86400 (default 3600); a sweep removes expired sandboxes, collection and
meta record, at startup and every minute. It reads the meta records, so a
restart forgets none. At most 5 sandboxes exist at a time (`409` beyond) and
one holds at most 5000 chunks. Neither endpoint is offered over MCP.

## Metrics

`GET /metrics` (Prometheus text format):

- `qdrant_ingest_runs_total{job,status}`
- `qdrant_ingest_docs_indexed_total{job}`
- `qdrant_ingest_docs_failed_total{job}`
- `qdrant_ingest_chunks_upserted_total{job}`
- `qdrant_ingest_jobs_loaded`

## Health

`/health` answers `200` whenever the process can serve, so a degraded
container is never restart-looped by its own healthcheck. Read the body:

```json
{
  "status": "degraded",
  "version": "1.5.0",
  "jobs_loaded": 0,
  "config_error": "jobs_file: jobs.yaml not found",
  "deps": {"qdrant": true, "embeddings": true, "tika": false},
  "deps_checked_at": "2026-08-14T10:58:23.112000+00:00",
  "features": ["run_progress", "documents", "validate", "delete_runs", "named_sources",
               "rights_provider", "graph_sources", "imap_source", "secret_store"]
}
```

`features` lists what this build offers beyond the original REST surface, so a
client can adapt to an older release without comparing version numbers.

`status` is `degraded` when the catalog has errors or any dependency probe
fails.

The dependency probes do **not** run on the request path. A background thread
refreshes them every 15 seconds and `/health` returns the cached snapshot, so
the endpoint answers in milliseconds no matter how slow an unreachable
dependency is. That is what keeps the container healthcheck meaningful: it
reports whether this process is serving, not whether every external system is
up. `deps_checked_at` is the timestamp of the last probe, and it is `null`
until the first one completes — dependencies are then *unknown* rather than
down, which is why a freshly started container does not report itself
degraded on that basis.

## Debugging a job

1. `GET /v1/jobs/{id}/preview` — what the filters actually match, without
   running anything.
2. `POST /v1/jobs/{id}/run {"dry_run": true}` — sync, scan, change detection,
   and extraction with a full report, but no embedding and no writes. This is
   what makes the mode semantics debuggable.
3. `GET /v1/runs/{run_id}` — counters plus the per-document event log.
   While the run works the row also carries `phase`, `files_seen`, `files_done`
   and `current`; `dry_run` marks a dry run.
4. `GET /v1/jobs/{id}/documents` — what happened to each file the job tracks:
   `indexed`, `skipped_no_text`, `skipped_too_large`, `skipped_unsupported`,
   `failed_extract`, `failed_embed` or `pending_review`, with the last error,
   the quality flag (`quality`, see [curation.md](curation.md)) and `extraction`,
   the extractor that read it (`native`, `tika`, `docling`; `null` for documents
   last indexed by a release before 1.4). `status=` filters,
   `q=` searches the path, `run_id=` lists what one run touched (a file the run
   found unchanged is not touched and is not listed).
5. `GET /v1/jobs/{id}/rights` — for a job whose source derives its rights
   from Nextcloud, which folder the last run made readable by whom, and why
   not (unmapped groups, unreadable permissions).
6. `GET /v1/sources` — the named sources of the catalog and which jobs use
   each of them.
7. `POST /v1/config/validate` with `{"raw": "<catalog text>"}` — whether a
   candidate catalog would load, with the errors per job and field. Nothing is
   written and the running catalog is not touched.
