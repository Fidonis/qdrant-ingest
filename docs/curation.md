# Quality, review and the block list

Three tools decide what becomes searchable beyond "everything the filters
match": quality flags make bad extractions visible, review holds new documents
back until someone approves them, and the block list keeps removed documents
from coming back. All three live in the state database, apart from the
`documents` rows, so a `full` run does not forget them.

## Quality flags

Every extraction is checked. A document gets one flag with a reason:

| Flag | When | Indexed? |
|---|---|---|
| `empty` | the extraction has no text at all (any format but PDF) | no (`skipped_no_text`, as before) |
| `scanned` | a PDF without text or with fewer than `QI_MIN_CHARS_PER_PAGE` characters per page: pixels, not glyphs; only text recognition (the `-full` Tika image) changes that | no (`skipped_no_text`, as before) |
| `garbled` | at least 200 visible characters and one of: more than 1 % replacement characters (`�`, a file in another encoding than UTF-8), text decoded twice (`Ã¤` for `ä`), five or more glyphs without a character mapping (`(cid:12)`, a PDF font without a Unicode table), or fewer than half of the characters letters | yes, unless the job reviews flagged documents |
| `partial` | the extractor returned text but reported a part it could not read (a damaged embedded object, a page docling gave up on); the detail names the first report | yes, unless the job reviews flagged documents |

Which checks run depends on the format. Documents, web pages, mail, images and
presentations (read by Tika) get all four. Markdown and text files (read
directly) get the two encoding checks only: a log file or a README full of code
has few letters and no fault. Spreadsheets, CSV and data files are mostly
numbers by nature and are never flagged as garbled.

A flag is replaced when the document is extracted again and cleared when the
new version is fine. It is never written to the payload and does not change
`params_sha`. A dry run checks but stores nothing.

Where to see them:

- `GET /v1/jobs/{id}/documents`: every item carries `quality`, either `null` or
  `{"flags": ["scanned"], "detail": "4 characters of text; …", "flagged_at": …}`.
- `GET /v1/jobs/{id}/quality?limit=50&offset=0`: only the flagged documents,
  by path, with `source`, `rel_path`, `status`, `flags`, `detail`,
  `flagged_at` and `run_id`, and the `total`.

## Duplicates

`GET /v1/jobs/{id}/duplicates?limit=50&offset=0` lists the texts of the job
that its collection holds more than once, with the `job_id`, `source`,
`rel_path` and `chunk_count` of every copy (at most 50 per text, `truncated`
says whether there are more). Compared is the extracted text, so a copy under
another name counts, and so do the documents of other jobs in the same
collection. A duplicate crowds other documents out of the search results; the
block list takes one out. Nothing is removed by itself: which copy is the right
one, and who may read it, is not in the text.

## Review before indexing

```yaml
jobs:
  - id: contracts
    review: new          # off (default) | new | flagged
```

| Value | Effect |
|---|---|
| `off` | everything that extracts well is indexed, as before |
| `new` | a document that was never indexed is extracted and checked, then waits with status `pending_review` until it is approved; nothing of it is embedded or written to Qdrant |
| `flagged` | as `new`, but only for documents with a quality flag; the others are indexed at once |

Only new documents wait. A new version of a document that is already indexed
replaces it as before. A document that vanished from the source and comes back
is new again and waits again. When review is switched on, every document that is
indexed at that moment counts as approved, so the first run in review mode (a
`full` run too) takes nothing out of search. An approval belongs to the
document's `source`, not to one version of it.

Approving does not start a run. The next run (scheduled or triggered) indexes
the approved documents, also when the file did not change; `append` runs
included. The same holds for documents a job no longer holds back: switching
`review` to `off` releases every waiting document, switching it to `flagged`
the ones without a quality flag. `review` is no reason to re-embed anything: it is not part of
`params_sha`.

```http
POST /v1/jobs/{id}/review
{"sources": ["webdav://contracts/2026/a.pdf"], "decision": "approve", "by": "jdoe"}
→ {"approved": 1}

POST /v1/jobs/{id}/review
{"sources": ["webdav://contracts/2026/b.pdf"], "decision": "reject", "by": "jdoe",
 "reason": "draft"}
→ {"rejected": 1, "removed": 0}
```

`sources` takes 1 to 500 sources of the job; `by` (who decided, at most 200
characters) and `reason` (at most 500) are optional and stored. A rejected
document goes onto the block list (reason `rejected in review` unless one is
given). The documents waiting for a decision are listed by
`GET /v1/jobs/{id}/documents?status=pending_review`. A source the job neither
tracks nor could produce (it does not start with the job's source prefix) is a
422, an unknown job a 404.

## The block list

Deleting a file from the index is not enough: the next run would find it in the
source and index it again. A blocked document is removed now and skipped by
every later run, in every mode, until it is unblocked.

```http
POST /v1/jobs/{id}/blocks
{"sources": ["webdav://hr/old/salaries.xlsx"], "reason": "outdated", "by": "jdoe"}
→ {"blocked": 1, "removed": 1}

GET /v1/jobs/{id}/blocks
→ {"items": [{"source": "…", "reason": "outdated", "blocked_by": "jdoe",
              "blocked_at": "2026-12-18T10:00:00+00:00"}]}

DELETE /v1/jobs/{id}/blocks?source=webdav%3A%2F%2Fhr%2Fold%2Fsalaries.xlsx
→ {"unblocked": "…"}            (404 when it was not blocked)
```

- Blocking deletes the points of the document and of its embedded documents
  (`expand_embedded`) at once, and forgets their state rows, quality flags and
  approvals. `removed` counts the documents that were indexed.
- A run skips a blocked file before extracting it and reports
  `skipped N blocked documents` in its log. The file still counts as seen, so it
  is no reason for the deletion guards. A block set while a run works applies
  from the next file on; if the run was writing that very document, the next
  run removes what it wrote.
- An embedded document can be blocked on its own (`…/mail.eml!invoice.pdf`);
  its container stays indexed.
- Unblocking does not start a run. The next run indexes the file as a new
  document (in review mode: it waits for approval again).
- Blocks and approvals stay when a job is renamed or removed; they belong to the
  job id. The orphan cleanup does not remove them.

The routes are part of the REST control plane (bearer token), not of the MCP
tools. `/health` announces them with the features `quality`, `review` and
`blocks`.
