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

## Top-level structure

```yaml
version: 1          # required, must be 1

defaults:           # merged under every job; job keys win
  embedding: {...}
  chunking:  {...}
  filters:   {...}
  schedule:  {...}
  safety:    {...}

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
| `target` | — | `collection`, `connection` (**required** — a name from `connections.yaml`), `acl_tags`, `acl_users`, `acl_groups`, `acl_rules`, `extra_payload`; see [Access fields](#access-fields) |
| `mode` | — | `full`, `append`, or `upsert`, see [modes.md](modes.md) |
| `full_scope` | `job` | `job` or `collection` (full runs only) |
| `append_probe` | `auto` | `auto`, `state`, or `qdrant` (append runs only) |
| `schedule` | `{}` | `cron` *or* `every`, plus timezone and jitter |
| `chunking` | `{}` | `strategy`, `words`, `overlap` |
| `embedding` | `{}` | `model`, `batch_size`. `model` comes from here or from `defaults.embedding.model`; there is no environment fallback, and an enabled job that resolves to no model is a load error |
| `safety` | `{}` | `max_delete_ratio`, `empty_source_guard` |
| `mcp_allow_full` | `false` | may an assistant trigger a full run for this job |
| `expand_embedded` | `false` | index mail attachments as separate documents |
| `source_template` | `{scheme}://{label}/{rel_path}` | shape of the payload `source` |

Unknown keys are rejected everywhere, so a typo surfaces as a named error
instead of a silently ignored setting.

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

Releases up to 1.1 kept no record of the access fields they wrote. If
`acl_tags` were removed from a job before the upgrade, documents indexed until
then still carry them; one `full` run drops them.

## Source types

`local` is scanned in place. `sharepoint`, `onedrive` and `imap` are read
through the system's own API (see below). Every other type is an rclone
backend, which makes a new source a configuration question rather than a code
change.

| Type | Required | Secret fields |
|---|---|---|
| `local` | `path` (below `/data/local`) | — |
| `s3` | `bucket` | `access_key_id`, `secret_access_key` |
| `webdav` | `url` | `pass` |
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
file, so without further setup it is applied within `refresh_hours`. With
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
