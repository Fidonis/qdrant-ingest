# Change events

A workflow that should react when documents of a collection are added, changed
or removed does not have to poll. The ingester records one event per change,
right after the change is committed, into an outbox in its state database, and
delivers the outbox to one configured address. Events that cannot be delivered
stay in the outbox and are tried again.

Change events are **off** unless `QI_EVENTS_TARGET_URL` is set. While they are
off nothing is recorded, not even into the outbox.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `QI_EVENTS_TARGET_URL` | — | the receiver's address; `/<type>` is appended per event. Empty: events are off |
| `QI_EVENTS_SECRET` | — | the signing secret in base64, at least 32 bytes once decoded |
| `QI_EVENTS_SOURCE` | derived | the CloudEvents `source`. Empty: `urn:papaia:addon:<link>` when the target ends in `/links/<link>/events`, otherwise `urn:qdrant-ingest` |
| `QI_EVENTS_CA_FILE` | — | a CA bundle inside the container for an `https` receiver with a private CA |
| `QI_EVENTS_TIMEOUT` | `10` | seconds per delivery attempt |
| `QI_EVENTS_MAX_AGE` | `259200` | seconds (three days) an event is retried before it expires |

A target or secret that cannot be used (not `http`/`https`, a user, query or
fragment in the address, a secret that is not base64 or too short) switches
events off; the log and `GET /v1/outbox` name the reason. Nothing is recorded
while that is so.

In a papAIa stack the platform can provision the address and the secret into these
two variables; no operator types either.

## The events

Three types, each in version 1 of its payload. The version is part of the
declaration a receiver approves (`document.added@1`); on the wire the type is
the plain name, as CloudEvents and the receiving path expect it.

| Type | When |
|---|---|
| `document.added` | a document is indexed and was not announced before |
| `document.updated` | a document is indexed again with other content (another file hash) |
| `document.removed` | the points of an announced document were deleted: it vanished from the source (`upsert`), a `full` run's sweep removed it, an embedded document left its container, or it was put on the [block list](curation.md#the-block-list) |

What does not change what is searchable emits nothing: a file that was only
touched, a file whose binary changed but whose text did not, a rewrite of the
access fields, a `full` re-index of unchanged content, a dry run, a document
waiting for review (it is announced once it is indexed), a skipped or failed
file (its earlier version stays searchable).

One delivery is one structured CloudEvent:

```json
{
  "specversion": "1.0",
  "id": "added-3f0c9e5b1d0a4c7e8b6f2a9d1c3e5f70",
  "source": "urn:papaia:addon:rag-documents",
  "type": "document.added",
  "subject": "5d0f6c2e-8a41-5b7e-9c3d-1f2a4b6c8e90",
  "time": "2026-12-18T10:15:02.118Z",
  "datacontenttype": "application/json",
  "data": {
    "job": "contracts",
    "collection": "contracts",
    "document_id": "5d0f6c2e-8a41-5b7e-9c3d-1f2a4b6c8e90",
    "content_sha256": "9b74c9897bac770ffc029102a200c5de…",
    "run_id": "0b1e8f2c-5a7d-4d0e-9a51-6f3c2b8e7d14"
  }
}
```

| Field | Meaning |
|---|---|
| `id` | stable for one change: the same on every attempt, so the receiver removes repeats by it |
| `subject`, `data.document_id` | the opaque document id: the point id of the document's first chunk (see below) |
| `data.job`, `data.collection` | the job that wrote it and the collection it lives in |
| `data.content_sha256` | the hash of the file's bytes; for `removed` the last announced one |
| `data.run_id` | the run that made the change; `null` for a removal through the block list |

### Ids only

An event carries identifiers, never content: no title, no text, no author, no
path and no file name. Titles, text and paths (a folder or file name can name a
person) can contain personal or confidential data, and an event that carried
them would have to be classified like the documents themselves, so that no
workflow below that class could receive it.

The document is named by `document_id`, the Qdrant point id of its first chunk
(chunk 0). It is a UUID derived from the job and the document's `source`, so it
is stable for as long as the document keeps its path, but it reveals neither.
A consumer resolves it with its own identity and rights:

1. fetch the point by id from `data.collection` (any read path that retrieves a
   point by id and enforces the reader's access, such as a `get_document` or
   `read_document` tool over the collection);
2. its payload carries `source`, `title`, `rel_path` and the rest; every chunk
   of the document shares that `source`, so filtering on it (and
   `ingest_job` = `data.job`) yields the whole document.

A reader without access to the document finds nothing, exactly as in a search.
For `document.removed` the point is already gone; a consumer matches the id
against what it kept from the earlier `added` or `updated` event. A renamed or
moved file is a removal and an addition under a new id.

## Delivery

Each event is `POST <QI_EVENTS_TARGET_URL>/<type>` with the event as body
(`content-type: application/cloudevents+json`) and the headers of the Standard
Webhooks profile:

| Header | Value |
|---|---|
| `webhook-id` | the event id |
| `webhook-timestamp` | Unix seconds of this attempt (a retry is signed afresh) |
| `webhook-signature` | `v1,` and the base64 HMAC-SHA256, keyed with the base64-decoded secret |

The signed content is `<webhook-id>.<webhook-timestamp>.<body>`. When the
target ends in `/links/<link>/events`, the receiver serves several senders under
one address scheme and the delivery is bound to its target: the signed content
is then `<webhook-id>.<webhook-timestamp>.<link>/<type>`, a line feed (`\n`) and
the body. A delivery signed for one event type verifies for no other.

| Answer | What happens |
|---|---|
| 2xx | delivered; the event leaves the outbox |
| 408, 429, 5xx, no answer | tried again after 5 s, 15 s, 1 min, 5 min, then every 15 min, longer when `Retry-After` asks for it (at most 15 min), until the event is older than `QI_EVENTS_MAX_AGE`; then it **expires** |
| anything else, a redirect included | **refused**, not tried again |

Delivery is at least once and in the order the changes were recorded, but a
receiver must not rely on the order: an event that waits for a retry does not
hold back the ones after it. One background thread delivers; it looks at the
outbox every five seconds. Refused and expired events stay in the outbox for a
week, then they are pruned. Delivery problems do not degrade `/health`: the
ingester itself is fine, the receiver is not.

## The outbox

`GET /v1/outbox` (bearer token):

```json
{
  "enabled": true,
  "problem": null,
  "target": "http://receiver:8446/links/rag-documents/events",
  "source": "urn:papaia:addon:rag-documents",
  "pending": 3,
  "refused": 0,
  "expired": 1,
  "oldest_pending_at": "2026-12-18T10:15:02.118000+00:00",
  "recent_failures": [
    {"event_id": "…", "job_id": "contracts", "type": "document.added",
     "state": "expired", "attempts": 41, "last_status": 503,
     "last_error": "answered 503"}
  ]
}
```

The secret never appears in it, in a log line or in an error.

## How a change is recognised

The ingester keeps, per job and document, the content hash it last announced
(the change ledger). `added` means the document is not in the ledger, `updated`
that the hash differs, and `removed` takes the document out of it. Recording an
event and moving the ledger happen in one transaction.

- When events are switched on, every document indexed at that moment enters the
  ledger at the start of the job's next run, without an event: its next change
  is an `updated`, not an `added`.
- A `full` run announces what its sweep removed: every document of the ledger
  that the run did not index again. With `full_scope: collection`, documents of
  the other jobs on the collection are removed by the sweep but are not
  announced; each is announced as added again when its own job indexes it, if
  its content changed meanwhile.
- A run that rebuilds the collection for another model announces nothing until
  the switch: only then can the documents be found. A rebuild that is given up
  announces nothing.
- The cleanup of a renamed job's leftovers (`DELETE /v1/orphans/{job_id}`)
  announces nothing.
