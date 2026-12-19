# The job catalog (`jobs.yaml`)

One file declares every ingestion job. It is read at startup, on
`POST /v1/config/reload`, and by an mtime+size poll every
`QI_JOBS_RELOAD_INTERVAL` seconds (`0` disables the poll). There is no
inotify watch — inotify propagation across bind mounts is unreliable.

Each job names the Qdrant it writes to through `target.connection`; the
connections themselves are declared in a sibling `connections.yaml` — see
[connections.md](connections.md). The same poll picks up changes to either
file.

## Reload semantics

Parse → validate → build the new registry → diff it against the scheduler.

- A **running job is never interrupted**; a changed definition takes effect
  at its next firing.
- A job whose **schedule did not change keeps its timer**. Only a changed
  schedule is applied again, so editing the catalog (or reloading it) does not
  push back an `every:` job by a whole interval, and a paused job stays
  paused.
- If validation fails, the **previous registry keeps serving**. Errors appear
  under `GET /v1/config` and in `/health.config_error`. Not running at all
  because of a typo would be worse than running the last valid catalog.
- At the very first load there is no previous registry, so the valid subset
  is accepted and the failing jobs are reported.

## Secrets

Every secret-typed **source** field accepts exactly one form:

```yaml
secret_access_key: ${env:QI_SECRET_S3_SECRET_KEY}
```

A literal in such a field is a hard validation error naming the job and the
field. Only names matching `QI_SECRET_[A-Z0-9_]+` resolve, so a manipulated
catalog can read neither the connection keys nor `QI_API_TOKEN`.

Qdrant api-keys are handled differently: they live in `connections.yaml`,
encrypted at rest — see [connections.md](connections.md).

### Where the value comes from

A reference is answered from the **process environment first** and from the
**encrypted secret store second**. Both homes use the same reference, so a file
written for the environment keeps working and nothing about the syntax changes.
A variable that is set but empty does not hide a stored value.

The store is `secrets.yaml` next to `jobs.yaml` (`QI_SECRETS_FILE`, default
`/config/catalog/secrets.yaml`):

```yaml
version: 1
secrets:
  - name: QI_SECRET_S3_KEY
    value: enc:1:gAAAA...
```

- Names follow the same rule as the references: `QI_SECRET_[A-Z0-9_]+`.
- Values are stored encrypted like the connection api-keys (Fernet, the key is
  derived from `QI_CONNECTIONS_SECRET`). A plaintext value is a validation
  error, and so is an unknown key.
- The file is read when a secret is needed, and the catalog poll watches it:
  a secret that is added makes the jobs that were waiting for it valid
  without a restart. Nothing has to be put into the container environment.
- **Rotating `QI_CONNECTIONS_SECRET` makes every stored value unreadable**, the
  same as it does for the connection api-keys. A job that references an
  unreadable secret is reported as such (`the stored secret 'X' cannot be
  decrypted`), not as "not set", and `/health` is `degraded` while the store
  has an unreadable entry.

What this does and does not protect: the key sits in the same `.env` as
`QI_API_TOKEN`, and a backup carries both files. The store keeps a credential
out of casual sight (a copy of the file, a diff, a screenshot, a log). It does
not keep it from someone who can read both files, which is the same level as
the api-keys in `connections.yaml`.

### From a connection registry

A secret field may instead name an account of a connection registry, the
central place where the credentials of target systems are stored, rotated and
audited:

```yaml
source:
  type: webdav
  label: nextcloud-hr
  url: https://cloud.example.com/remote.php/dav/files/svc-ingest/HR
  vendor: nextcloud
  pass: ${connect:svc-rag-ingest}
```

- The account is fetched at every run with the ingester's own service
  identity, for the sync (and once more when the source derives its rights
  from Nextcloud), and kept in memory only. The run id
  travels with the request, so the registry's audit entry of the read leads
  back to the run.
- The value never reaches `jobs.yaml`, `rclone.conf`, the state database, a
  run event or a log line: rclone gets it through the environment of its own
  process (`RCLONE_CONFIG_<LABEL>_<OPTION>`), not through its config file.
- Each field takes the account's value of the same meaning: `pass` takes
  `password`, `key_file` takes `private_key`, the S3, Azure and Drive fields
  take the value of their own name. When the source sets no `user`, the
  account's username is used.
- A refused, unknown or unreachable account fails the run before anything is
  synced, with the account and the registry's reason in the run's error
  (`connection registry: registry refused account 'svc-rag-ingest': ...`).
- A credential is bound to the host the registry names for it: a source
  that connects elsewhere is refused (`registry account 'x' belongs to host
  ...`), so an edited catalog cannot send it to another server.
- An S3 access key id is the account's username; `secret_access_key` is its
  value of that name.
- The registry is papaia Connect. The ingester reads the company accounts
  its own service account owns (`POST /api/v1/use/own`) with a token of that
  service account, and opens the hand-over, sealed to a key made for the one
  call (HPKE with ML-KEM-1024 and P-384), in memory. The settings are
  `QI_CONNECT_*`, see [operations.md](operations.md#connection-registry).
  Without `QI_CONNECT_URL` there is no registry: the environment and the
  store above serve every credential, and a job that references the registry
  is a load error. `/health` lists `connect_registry` under `features` when
  the registry is configured, and `GET /v1/sources` shows `origin: connect`
  for such a credential.

## Top-level structure

```yaml
version: 1          # required, must be 1

defaults:           # merged under every job; job keys win
  embedding: {...}
  chunking:  {...}
  filters:   {...}
  schedule:  {...}
  safety:    {...}

sources:            # optional, see Named sources
  - name: ...

jobs:
  - id: ...
```

## Job fields

| Field | Default | Meaning |
|---|---|---|
| `id` | — | lowercase slug, unique, appears in every point's payload |
| `enabled` | `true` | disabled jobs are neither scheduled nor validated against siblings |
| `description` | `""` | free text |
| `source` | — | see below |
| `filters` | `{}` | `include` / `exclude` globs, `max_file_bytes` |
| `target` | — | `collection`, `connection` (**required** — a name from `connections.yaml`), `acl_tags`, `acl_users`, `acl_groups`, `acl_rules`, `extra_payload`, `hybrid`; see [Access fields](#access-fields) and [Hybrid retrieval](#hybrid-retrieval) |
| `mode` | — | `full`, `append`, or `upsert`, see [modes.md](modes.md) |
| `full_scope` | `job` | `job` or `collection` (full runs only) |
| `append_probe` | `auto` | `auto`, `state`, or `qdrant` (append runs only) |
| `schedule` | `{}` | `cron` *or* `every`, plus timezone and jitter |
| `chunking` | `{}` | `strategy`, `words`, `overlap`, `max_chars` (hard cap per chunk in characters; unset = no cap) |
| `extraction` | `{}` | `engine` (`tika` or `docling`), `fallback`; see [Extraction](#extraction) |
| `embedding` | `{}` | `model`, `batch_size`. `model` comes from here or from `defaults.embedding.model`; there is no environment fallback, and an enabled job that resolves to no model is a load error |
| `safety` | `{}` | `max_delete_ratio`, `empty_source_guard` |
| `mcp_allow_full` | `false` | may an assistant trigger a full run for this job |
| `expand_embedded` | `false` | index mail attachments as separate documents |
| `source_template` | `{scheme}://{label}/{rel_path}` | shape of the payload `source` |

Unknown keys are rejected everywhere, so a typo surfaces as a named error
instead of a silently ignored setting.

## Extraction

```yaml
defaults:
  extraction:
    engine: docling      # tika (default) | docling
    fallback: true       # on a docling failure, extract the file with Tika
```

`docling` needs `QI_DOCLING_URL` ([operations.md](operations.md#docling-optional));
without it the job is a load error. It applies to documents, spreadsheets,
presentations, HTML and images. Mail and the formats read directly (markdown,
text, data, CSV) are unaffected. `extraction` can be set under `defaults:` or
per job.

Switching a job from `tika` to `docling` (or back) changes the text of every
document it converts, so its next `upsert` or `full` run re-embeds them. A job
that sets neither `extraction` nor `chunking.max_chars` keeps the parameter
hash of earlier releases and is not re-embedded by an upgrade.

## Access fields

Three payload fields describe who may read a point. The ingester writes them;
whether they are enforced is up to the consumer (for example a gateway that
narrows every search to the points listing the caller).

| Field | Meaning |
|---|---|
| `acl_tags` | free-form tags, written exactly as configured |
| `acl_users` | the persons who may read the document |
| `acl_groups` | the groups whose members may read the document |

`acl_users` and `acl_groups` on the target apply to every file of the job.
`acl_rules` narrow or widen them per folder:

```yaml
target:
  collection: team-files
  connection: primary
  acl_groups: ["/team"]
  acl_rules:
    - prefix: management             # this folder and everything below it
      groups: ["/management"]
    - prefix: management/personnel
      users: ["jdoe"]
      groups: []
```

- A rule matches a path relative to the source root that equals its `prefix`
  or lies below it, by whole segments: `management` does not match
  `management-old/x.pdf`.
- The rule with the **longest** matching prefix replaces the job-wide lists
  entirely; it does not add to them. A rule naming nobody makes its folder
  readable by no one.
- Prefixes are written without leading or trailing `/`, may not contain `.`
  or `..` segments, and may appear only once. They are compared exactly,
  upper and lower case included. A prefix that no scanned file falls under is
  reported as a warning in the run log: its folder would keep the job-wide
  rights.
- Names are compared exactly by the consumer as well, so write them as its
  identity provider does (Keycloak user names are lower case; a group may be
  a full path such as `/team`). They are sorted and de-duplicated here.
- Embedded documents (`expand_embedded`) carry the rights of the file that
  contains them.
- A job without `acl_users`, `acl_groups` and `acl_rules` writes neither
  field, exactly as before.

A change to any of these settings does not change the files, so it is not a
reason to re-embed. In `upsert` runs the ingester notices that the rights of
an indexed document differ from the ones it last wrote and rewrites only those
payload fields, in place; the run log reports how many documents were updated,
and a dry run reports how many would be. This includes documents whose current
version cannot be indexed (extraction fails, the file is too large now): the
last good version stays searchable, with the new rights. A `full` run re-indexes
everything anyway. `append` runs never touch existing documents, so a rights
change in an append job reaches only documents added afterwards; run the job
once in `upsert` or `full` mode to apply it to the rest.

### Rights from Nextcloud

Instead of writing `acl_rules` by hand, a `webdav` source with
`vendor: nextcloud` can derive them from Nextcloud at every run:

```yaml
source:
  type: webdav
  label: team
  url: https://cloud.example.com/remote.php/dav/files/svc-ingest
  path: Team
  vendor: nextcloud
  user: svc-ingest
  pass: ${env:QI_SECRET_NEXTCLOUD_APP_PASSWORD}
  rights:
    provider: nextcloud
    group_map:                 # Nextcloud group -> identity provider group
      HR: /hr
      Management: /management
    timeout_seconds: 30        # per request, optional
```

At every run, after the sync and before any document is written, the
ingester reads with the source's own credentials, read-only (`GET` and
`PROPFIND` only):

- the group folders and the groups each one grants reading to
  (`/index.php/apps/groupfolders/folders`);
- the advanced permissions of the group folders that use them (WebDAV
  property `nc:acl-list`) for the folders above the root and every folder of
  the synced tree;
- the user and group shares on the root, the folders above it and every item
  below it (`/ocs/v2.php/apps/files_sharing/api/v1/shares`).

From that it writes `acl_users` and `acl_groups` per folder, exactly as
`acl_rules` would, so a change in Nextcloud reaches the points at the next
`upsert` run without re-embedding (see above). The rules:

- **Inside a group folder** the groups that may read it. Outside group
  folders the job-wide `acl_users`/`acl_groups` of the target apply; without
  them such files are readable by nobody.
- **Shares** add the user or group they name to the shared file or folder and
  everything below it. Public links, e-mail, federated, team and talk shares
  grant nothing in search and are reported as warnings.
- **Group names** are translated with `group_map`. A file or folder whose
  rights involve a Nextcloud group missing from the map is **readable by
  nobody** and appears in the run's warnings until the group is mapped.
  User ids are written as Nextcloud has them, which matches when Nextcloud
  takes its user ids from the identity provider's user names.
- **Advanced permissions** are evaluated per level, as Nextcloud does. A level
  that denies reading to a group or person keeps only the groups it allows
  explicitly, because a member of the denied group may also be a member of an
  inherited one; that can be narrower than Nextcloud, never wider. Rules for
  single persons or teams are not turned into grants.
- **Failing closed.** A group folder whose advanced permissions the service
  user may not manage (and therefore not read in full) is readable by nobody.
  When Nextcloud cannot be reached or answers with an error, the run fails
  before anything is written; it never falls back to other rights.

Requirements and limits:

- Shares made by other users are listed only where the service user may
  share the folder itself (in a group folder: one of its groups has the
  share permission, or the folder uses advanced permissions it manages);
  otherwise Nextcloud lists only the shares the service user made. Missed
  shares make the rights narrower than in Nextcloud, never wider.
- The service user needs group folder administration rights (an
  administrator, or delegated administration of the group folders app);
  otherwise Nextcloud lists the folders without their groups and the run
  fails with that message. For folders with advanced permissions it must be
  allowed to manage them.
- The `url` must have the form `.../remote.php/dav/files/<user>/...` (or the
  older `.../remote.php/webdav/...` with `user` set).
- `acl_rules` and a rights provider exclude each other, and the job's mode
  must be `upsert` or `full`: `append` never updates indexed documents.
- `GET /v1/jobs/{id}/rights` returns what the last run derived: the rights of
  the root, every folder with its own rights (`prefix`, `users`, `groups`)
  and the warnings. A dry run reads and reports, but does not store them.

Releases up to 1.1 kept no record of the access fields they wrote. If
`acl_tags` were removed from a job before the upgrade, documents indexed until
then still carry them; one `full` run drops them.

## Hybrid retrieval

```yaml
target:
  collection: parts-catalog
  connection: primary
  hybrid: true
```

Dense vectors find what a text is about and miss exact terms such as article
numbers, names and codes. With `hybrid: true` every chunk gets a second,
sparse vector `text-sparse` next to the dense one, with one entry per term, so
a search side can fuse both (for example by reciprocal rank fusion).

- The collection is created with `text-sparse` declared and Qdrant's IDF
  modifier. The sparse vector itself is computed by Qdrant: every chunk is
  sent as a `Document` for Qdrant's built-in `qdrant/bm25` model with its
  default options, and a search side builds its queries the same way, so
  documents and queries are tokenised by the same implementation. This needs
  Qdrant 1.15.3 or later; on an older server a hybrid job fails before it
  writes anything, naming the version it found.
- Hybrid is a property of the collection: every enabled job serving it must
  set the same value, and Qdrant cannot add or drop the sparse vector of an
  existing collection. Turning it on (or off) for a collection that exists
  fails the run with a message, until one `full` run with
  `full_scope: collection` rebuilds the collection.
- A job without `hybrid` (or with `false`) writes exactly as before: no sparse
  vector, the same parameter hash, nothing re-embedded. Setting it changes the
  parameter hash, so every document of the job is embedded again.
- `GET /v1/collections` reports `hybrid` per collection; a search side reads
  it from the collection configuration (`config.params.sparse_vectors`).
- Payload numbering: `chunk_index` counts from 0, `page_start` and `page_end`
  from 1, both inclusive.

## Source types

`local` is scanned in place; every other type is an rclone backend, which
makes a new source a configuration question rather than a code change.

| Type | Required | Secret fields |
|---|---|---|
| `local` | `path` (below `/data/local`) | — |
| `s3` | `bucket` | `access_key_id`, `secret_access_key` |
| `webdav` | `url` (`path` optional, a folder below it) | `pass` |
| `sftp` | `host` | `pass`, `key_file` (PEM content, not a path) |
| `smb` | `host`, `share` | `pass` |
| `ftp` | `host` | `pass` |
| `gdrive` | — | `service_account_json`, `token` |
| `azureblob` | `account`, `container` | `key`, `sas_url` |
| `http` | `url` | — |

Every source takes a `label` (the authority in the `source` URI) and
optional `rclone_flags`.

## Named sources

When several jobs read from one system (ten folders of one Nextcloud, say),
the source can be declared once under `sources` and referenced by name:

```yaml
sources:
  - name: company-cloud
    type: webdav
    url: https://cloud.example.com/remote.php/dav/files/svc-ingest
    vendor: nextcloud
    user: svc-ingest
    pass: ${env:QI_SECRET_NEXTCLOUD_APP_PASSWORD}

jobs:
  - id: hr-policies
    source:
      ref: company-cloud
      path: HR                # optional, below the source
    # ...
  - id: sales-offers
    source:
      ref: company-cloud
      path: Sales/Offers
      label: offers           # optional, defaults to the job id
    # ...
```

- A named source takes every field of its type except `label`, plus a unique
  `name` (same rule as a job id).
- A job's `source` is either an inline definition, exactly as before, or a
  reference with `ref`, an optional `path` and an optional `label`.
- The loader replaces the reference with the definition it stands for before
  the job is validated, so the job behaves exactly like one that carries the
  same definition inline. Changing the named source, its URL or its
  credential, changes every job that references it at the next load.
- `path` is appended to the type's own folder field: `prefix` for `s3` and
  `azureblob`, `path` for `webdav`, `sftp`, `smb`, `ftp` and `local`. `gdrive`
  and `http` take no path. It may not contain `.` or `..` segments.
- `label` stays per job and defaults to the job id. It names the directory a
  sync lands in and appears in every `source` URI, so jobs never share it.
- A named source that does not validate is reported under `sources.<name>`,
  and every job that references it fails with it.
- `GET /v1/jobs/{id}` shows such a job's `source` as the reference and the
  definition it resolved to as `resolved_source` (secrets masked).
  `GET /v1/sources` lists the named sources as written (references only,
  never a value), where each credential comes from, and the jobs that use
  them.

## Filters

```yaml
filters:
  include: ["**/*.pdf", "**/*.docx"]
  exclude: ["**/drafts/**", "**/~$*"]
  max_file_bytes: 209715200
```

`*` matches within one path segment, `?` one character, `**` crosses
segments, and a leading `**/` also matches zero segments. Excludes win; a
non-empty `include` list acts as a whitelist. The same patterns become
rclone `--filter` rules, so the sync and the scan see the same file set by
construction.

## Scheduling

```yaml
schedule:
  cron: "0 2 * * *"        # or: every: 15m
  timezone: Europe/Berlin
  jitter_seconds: 30
  misfire_grace_seconds: 300
  run_on_startup: if_missed  # never | if_missed | always
```

`cron` and `every` are mutually exclusive; omitting both makes the job
manual-only. `if_missed` fires once at startup when the last success is older
than 1.5× the nominal interval — that catches up a nightly window the
container slept through.

`cron` is parsed by APScheduler's `from_crontab`, whose day-of-week field
counts **from Monday**: `0` is Monday, `6` is Sunday, and `7` is rejected. The
names `mon`–`sun` work too and are less easy to misread.

## Cross-job validation

Checked at load time, before any run:

- job ids are unique;
- no job targets a system collection;
- every `target.connection` names a connection that exists in `connections.yaml`;
- two enabled jobs serving the same collection must use different `label`s,
  so their `source` URIs stay disjoint;
- all enabled jobs serving one collection must agree on the embedding model —
  a collection records exactly one model;
- all enabled jobs serving one collection must name the same `connection` —
  a collection lives in exactly one Qdrant.

## Worked example

```yaml
version: 1

defaults:
  embedding:
    model: nomic-embed-text
    batch_size: 32
  chunking:
    words: 400
    overlap: 50
  filters:
    exclude: ["**/.DS_Store", "**/*.tmp", "**/*.part", "**/~$*", "**/.git/**"]
  schedule:
    timezone: Europe/Berlin
    jitter_seconds: 30
  safety:
    max_delete_ratio: 0.25
    empty_source_guard: true

jobs:

  # S3 bucket into a shared knowledge base, nightly upsert.
  - id: acme-reports
    description: "Quarterly reports from the corporate S3 bucket"
    source:
      type: s3
      label: acme-reports
      bucket: acme-corp-reports
      prefix: published/
      region: eu-central-1
      access_key_id: ${env:QI_SECRET_S3_ACCESS_KEY}
      secret_access_key: ${env:QI_SECRET_S3_SECRET_KEY}
      rclone_flags: ["--s3-no-check-bucket"]
    filters:
      include: ["**/*.pdf", "**/*.docx", "**/*.xlsx", "**/*.pptx"]
      exclude: ["**/drafts/**"]
    target:
      collection: corporate-knowledge
      connection: primary
      acl_tags: ["dept:finance", "confidentiality:internal"]
      extra_payload:
        origin: "s3"
    mode: upsert
    schedule:
      cron: "0 2 * * *"
    chunking:
      words: 512
      overlap: 64

  # WebDAV into the same collection, a different slice of it.
  - id: hr-policies
    source:
      type: webdav
      label: nextcloud-hr
      url: https://cloud.example.com/remote.php/dav/files/svc-ingest/HR
      vendor: nextcloud
      user: svc-ingest
      pass: ${env:QI_SECRET_NEXTCLOUD_APP_PASSWORD}
    filters:
      include: ["**/*.md", "**/*.pdf", "**/*.docx"]
    target:
      collection: corporate-knowledge
      connection: primary
      acl_tags: ["dept:hr", "confidentiality:internal"]
    mode: upsert
    schedule:
      every: 30m
    mcp_allow_full: false

  # Local mount, its own collection, weekly rebuild.
  - id: ops-runbooks
    source:
      type: local
      label: ops-runbooks
      path: /data/local/runbooks
    filters:
      include: ["**/*.md", "**/*.txt", "**/*.csv"]
    target:
      collection: ops-runbooks
      connection: primary
    mode: full
    full_scope: job
    schedule:
      cron: "0 4 * * 0"
    chunking:
      strategy: markdown
    mcp_allow_full: true

  # SFTP archive, append-only, manual trigger only.
  - id: legal-archive
    source:
      type: sftp
      label: legal-archive
      host: sftp.partner.example.com
      user: fidonis
      key_file: ${env:QI_SECRET_SFTP_PRIVATE_KEY}
      path: /export/legal
    target:
      collection: legal-archive
      connection: primary
      acl_tags: ["dept:legal", "confidentiality:restricted"]
    mode: append
    append_probe: auto
    schedule: {}
```
