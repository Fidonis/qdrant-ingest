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
| `target` | — | `collection`, `connection` (**required** — a name from `connections.yaml`), `acl_tags`, `acl_users`, `acl_groups`, `acl_rules`, `extra_payload`, `hybrid`, `text_index`; see [Access fields](#access-fields), [Hybrid retrieval](#hybrid-retrieval) and [Full-text index](#full-text-index) |
| `mode` | — | `full`, `append`, or `upsert`, see [modes.md](modes.md) |
| `full_scope` | `job` | `job` or `collection` (full runs only) |
| `append_probe` | `auto` | `auto`, `state`, or `qdrant` (append runs only) |
| `schedule` | `{}` | `cron` *or* `every`, plus timezone and jitter |
| `chunking` | `{}` | `strategy`, `words`, `overlap`, `table` (see [Tables](#tables)), `max_chars` (hard cap per chunk in characters; unset = no cap) |
| `extraction` | `{}` | `engine` (`tika` or `docling`), `fallback`; see [Extraction](#extraction) |
| `embedding` | `{}` | `model`, `batch_size`. `model` comes from here or from `defaults.embedding.model`; there is no environment fallback, and an enabled job that resolves to no model is a load error |
| `safety` | `{}` | `max_delete_ratio`, `empty_source_guard` |
| `mcp_allow_full` | `false` | may an assistant trigger a full run for this job |
| `expand_embedded` | `false` | index mail attachments as separate documents |
| `expand_archives` | `false` | index the files inside a ZIP archive as separate documents; see [Archives](#archives) |
| `source_template` | `{scheme}://{label}/{rel_path}` | shape of the payload `source` |
| `review` | `off` | `off`, `new` or `flagged`: whether new documents wait for approval before they are indexed; see [curation.md](curation.md) |
| `document_metadata` | `[]` | `date`, `author`: document properties written as payload fields; see [Document date and author](#document-date-and-author) |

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
  them such files are readable by nobody. A group folder mounted inside
  another one is evaluated on its own: neither the outer folder's groups nor a
  share of a folder above its mount point apply to it.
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
  `full_scope: collection` rebuilds the collection. The old points stay
  searchable until the new ones are complete.
- A job without `hybrid` (or with `false`) writes exactly as before: no sparse
  vector, the same parameter hash, nothing re-embedded. Setting it changes the
  parameter hash, so every document of the job is embedded again.
- `GET /v1/collections` reports `hybrid` per collection; a search side reads
  it from the collection configuration (`config.params.sparse_vectors`).
- Payload numbering: `chunk_index` counts from 0, `page_start` and `page_end`
  from 1, both inclusive.

## Tables

Without `chunking.table`, spreadsheets (`.xlsx .xls .ods`) and delimited text
(`.csv .tsv`) are chunked as fixed groups of `QI_SHEET_ROWS` rows under the
first line of each block. A list of records answers a question about one record
better when each record is its own hit and carries the column names:

```yaml
chunking:
  table:
    header: auto        # auto | first_row | none
    unit: row           # row | group | sheet
    group_by: Article group   # only with unit: group
```

| Field | Default | Meaning |
|---|---|---|
| `header` | `auto` | `auto` takes the first of the top ten rows that is about as wide as the table, consists of labels rather than numbers and has rows below it. Rows above it (a title, a date) become a caption that every chunk of the sheet repeats. `first_row` always takes the first row, `none` reads the table as data only and names the columns `column 1`, `column 2`, … |
| `unit` | `row` | `row`: one chunk per data row, written as `column: value` lines. `group`: one chunk per value of the column `group_by`, its rows below the header. `sheet`: one chunk per sheet. A group or sheet longer than `chunking.words` is split, with the header repeated on every piece |
| `group_by` | — | the header of the key column, compared without regard to case. Required for `unit: group`, refused otherwise. A sheet without that column is chunked as a whole sheet |

CSV files are read as UTF-8; the delimiter is the one of `,` `;` tab `|` that
splits most lines into the same number of cells, and quoted cells may contain
delimiters and line breaks. `.tsv` is always split at tabs. Spreadsheets are
read from the text Tika returns: one block per sheet, the sheet name first.

A row, a group or a sheet is a **chunk of the file's document, not a document
of its own**. The file keeps one `source`, one state row, one set of access
fields and one change event; a changed cell re-indexes the file. That keeps
change detection, deletion and rights exactly as they are for every other
format. To find the row a hit came from, every table chunk carries filterable
payload fields (each with a payload index):

| Field | Written for | Meaning |
|---|---|---|
| `table_sheet` | every unit, spreadsheets | the sheet name |
| `table_row` | `unit: row` | 1-based number of the data row within its sheet, header excluded |
| `table_group` | `unit: group` | the key value; rows with an empty key form the group `(empty)` |

`chunking.max_chars` caps table chunks like any other; each piece of a split
chunk keeps the chunk's `table_*` fields. A spreadsheet converted by docling
(`extraction.engine: docling`) is markdown and keeps docling's row groups, which
repeat the table header; the `table` option does not apply to it.

The option applies when `chunking.strategy` is `auto` or `sheet_rows`. Setting
or changing it re-indexes the job's tables on the next run; a job without it
keeps its `params_sha`, so an upgrade re-embeds nothing.

## Document date and author

```yaml
document_metadata: [date, author]
```

| Name | Payload field | Taken from |
|---|---|---|
| `date` | `document_date` | the creation date the file records (`dcterms:created`, `meta:creation-date`, …); for a mail the date it was sent. Written as RFC 3339 in UTC, `2026-03-04T09:15:00Z`, with a datetime payload index for range filters |
| `author` | `document_author` | for a mail the sender (`Message-From`), otherwise the author (`dc:creator`, `meta:author`, …), whitespace collapsed, at most 200 characters; keyword index |

A property the file does not record is left out, not written empty, so a filter
never matches a made-up value. The modification time of the file is already in
every payload as `file_mtime`. Markdown, text and CSV files, which are read
without Tika, carry no such properties; neither do embedded documents
(`expand_embedded`) and files converted by docling (`extraction.engine: docling`).

The author is personal data. It is written only for jobs that ask for it, and a
consumer that filters on it should be one that may see it.

Setting or changing `document_metadata` re-indexes the job on the next run, like
a change of `chunking`. While one of the options is on, `extra_payload` may not
use the field names it writes; without it the names stay free.

## Archives

```yaml
expand_archives: true
```

Every file inside a `.zip` becomes a document of its own under
`<archive>!<path in the archive>`, extracted and chunked like a file of its
type. `filters.include` has to admit the archive itself; `filters.exclude`
applies to its files as well, matched against `<archive path>/<path in the archive>`.

- The files carry the **rights of the archive**: `acl_rules` match the folder
  the archive lies in, never a folder inside it.
- When an archive changes, only the files whose content changed are embedded
  again; a file that is gone from it is removed from the index. The same
  happens to all of them when the archive vanishes or the option is switched off.
- `review: new` holds a new archive back as a whole. `review: flagged` holds back
  single files with a quality flag.
- `mode: append` adds files of an archive it has not read and files approved
  after review; it updates and removes none.
- An archive inside an archive is not unpacked. Encrypted or damaged files,
  links, files above `max_file_bytes` and names that are no plain relative path
  are left out, each with a warning in the run log.

An archive is refused as a whole when it exceeds a limit of the service. What
was indexed of it before stays until the next `full` run:

| Variable | Default | Limit |
|---|---|---|
| `QI_ARCHIVE_MAX_ENTRIES` | `5000` | entries in the archive |
| `QI_ARCHIVE_MAX_BYTES` | `2147483648` | bytes of all files unpacked |
| `QI_ARCHIVE_MAX_RATIO` | `100` | unpacked size in relation to the archive, checked above 50 MiB unpacked |

One file at a time is unpacked, below `.archives` in the cache directory.

## Sections

Chunks of markdown, read directly or converted by docling, carry the payload
field `section`: the headings the start of the chunk stands under, joined with
` > ` (`Manual > Safety > Gloves`). Together with `page_start` it tells where
in a document a passage is. The field is no option and changes neither chunks
nor vectors: documents indexed before gain it when they change or at the next
`full` run. Text before the first heading has none.

## Full-text index

A collection the ingester creates or rebuilds gets a full-text index on the
chunk text. The keyword search of qdrant-mcp-rbac then finds whole words in any
order, regardless of case, and can look for an exact phrase (Qdrant 1.15 or
later). Without the index
the same search only finds the exact character sequence.

A collection that exists without the index keeps working as before. Set
`target.text_index: true` in one of its jobs to add it; the next run builds it
over all points, which takes time and memory on a large collection. An index
that is there is never replaced.

## Source types

`local` is scanned in place. `sharepoint`, `onedrive` and `imap` are read
through the system's own API (see below). Every other type is an rclone
backend, which makes a new source a configuration question rather than a code
change.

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
| `sharepoint` | `tenant_id`, `client_id`, `certificate`, `site` or `drive_id` | `certificate` |
| `onedrive` | `tenant_id`, `client_id`, `certificate`, `user` | `certificate` |
| `imap` | `host`, `user`, `pass` | `pass` |

Every source takes a `label` (the authority in the `source` URI). rclone
sources also take optional `rclone_flags`.

### SharePoint and OneDrive

```yaml
- id: team-docs
  source:
    type: sharepoint
    label: team-docs
    tenant_id: 00000000-0000-0000-0000-000000000000
    client_id: 11111111-1111-1111-1111-111111111111
    certificate: ${env:QI_SECRET_M365_CERT}   # PEM: private key + certificate
    site: contoso.sharepoint.com:/sites/Team
    library: Documents        # empty: the site's default library
    folder: Projects          # optional, below the library root
    rights:                   # optional, see below
      provider: graph
      group_map:
        6f1c2a1e-0000-4000-8000-000000000001: /team      # Entra group object id
        "sharepoint:Team Owners": /team-owners           # SharePoint group by name
  filters:
    include: ["**/*.pdf", "**/*.docx"]
  target: {collection: m365, connection: primary}
  mode: upsert
```

| Field | Default | Meaning |
|---|---|---|
| `tenant_id`, `client_id` | — | the app registration in Entra ID |
| `certificate` | — | secret reference to one PEM text holding the unencrypted private key (RSA) and the certificate registered for the app |
| `site` | — | `sharepoint` only: `<host>:/sites/<name>` or a site id |
| `library` | site default | `sharepoint` only: name of the document library |
| `drive_id` | — | `sharepoint` only: the drive id instead of `site` and `library` |
| `user` | — | `onedrive` only: user principal name or object id of the drive's owner |
| `folder` | whole drive | a folder below the drive root |
| `rights` | — | derive the access fields from the item permissions |
| `graph_url`, `login_url` | global cloud | other Microsoft clouds; https only |
| `timeout_seconds` | `60` | per request |

The source is read-only: the ingester sends only GET requests to Microsoft
Graph (plus the token request), authenticated with the certificate. Each run
continues the drive's delta query, so only changed files are downloaded.

Files are cached and identified by their drive item id: `source` looks like
`sharepoint://team-docs/01ABCDEF.docx`. A renamed or moved file keeps its
`source` and its points and is not embedded again; a file is downloaded and
embedded again only when its content changes. The payload carries the current
name and path in `item_name` and `item_path` and the browser link in
`web_url`; they are rewritten in place after a rename or move. `title` (when
the document has none of its own) and `file_name` are set when a document is
indexed.

`filters` and `folder` apply to the real paths in the library, not to the ids.
`acl_rules` are not available for these sources.

#### Rights from Microsoft 365

With `rights.provider: graph` the permissions of every file are read and turned
into `acl_users` and `acl_groups`, inherited permissions included:

| Permission | Becomes |
|---|---|
| a person | `acl_users`: the e-mail address (user principal name) in lower case |
| an Entra group | the `group_map` entry for its object id |
| a SharePoint group (Owners, Members, Visitors, …) | the `group_map` entry for `sharepoint:<name>` |
| a sharing link for specific people | those people and groups |
| an anonymous or organisation-wide link, "everyone" | nothing, reported as a run warning |

The mapping fails closed: a file that a group missing from `group_map` may read
is readable by nobody, and the run reports the group to map. A file whose
permissions could not be read fails the run instead of falling back to wider
rights. The identity provider must know persons by the same e-mail address.

The permissions of files the delta query reports as changed are read again
at the next run, and `rights.refresh_hours` (default 24) reads every file's
permissions again in any case. A permission change alone does not change a
file, so without further setup it is applied within `refresh_hours`. A moved
folder has the permissions of every file below it read at the next run. With
`rights.track_sharing_changes: true` the delta query reports sharing changes
too (a folder's change reaches the files below it) and they are applied at the
next run; Microsoft documents that this needs the application permission
`Sites.FullControl.All`, which is why it is off by default. Changed rights are rewritten in place, without re-embedding. A job
with a rights provider needs `mode: upsert` or `full` and sets neither
`acl_users`, `acl_groups` nor `acl_rules`; `acl_tags` are written as usual.

### IMAP mailboxes

```yaml
- id: archive-mail
  source:
    type: imap
    label: archive-mail
    host: imap.example.org
    security: tls             # or starttls; there is no unencrypted mode
    user: archive@example.org
    pass: ${env:QI_SECRET_ARCHIVE_MAIL}
    folders: [INBOX, Projects/2026]
    since: 2025-01-01         # optional: received on or after this day
  expand_embedded: true       # attachments become their own documents
  target:
    collection: mail
    connection: primary
    acl_groups: [/office]
  mode: upsert
```

| Field | Default | Meaning |
|---|---|---|
| `host`, `user`, `pass` | — | the mailbox; `pass` is a secret reference |
| `security` | `tls` | `tls` (port 993) or `starttls` (port 143); certificates are verified |
| `port` | by `security` | another port |
| `folders` | `[INBOX]` | the folders to index, as the server names them |
| `since` | — | only mails received on or after this day |
| `timeout_seconds` | `60` | per connection |

Folders are opened read-only and mails fetched without marking them as read.
Each mail is cached as `<folder>/<uidvalidity>-<uid>.eml` and extracted like any
`.eml` file. A run fetches only the mails it has not seen yet; mails deleted on
the server are deleted from the index. When the server changes a folder's
UIDVALIDITY, the folder is read again in full.

Every mail carries `document_date` (the `Date:` header, else the date the
server received it; RFC 3339 in UTC) and `mail_folder`, its attachments too.
The sender is personal data and is written only on request:
`document_metadata: [author]` adds `document_author` (the `From:` header),
the same opt-in as for other documents. Switching it on or off rewrites the
field in place without fetching or embedding again. Recipients are never
written to the payload. `filters` other than `max_file_bytes` and
`acl_rules` are not available for this source.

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
