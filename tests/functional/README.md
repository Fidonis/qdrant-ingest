# Functional test harness

A fully isolated end-to-end verification of the service: a real Qdrant, a
real Apache Tika, a deterministic OpenAI-shaped embeddings stub, and the
ingest image built from this repository — no external services, no metered
embeddings.

Not collected by pytest and not run in CI (it needs Docker). Run it from the
repository root:

```bash
uv run --project src python tests/functional/verify.py
```

The driver generates the test documents (Markdown, PDF, DOCX, XLSX) into
`work/`, starts the stack, and walks through every mode:

1. Startup without `jobs.yaml` → `/health` answers 200 with `degraded`.
2. Config install + reload → three jobs; unauthenticated `/v1` calls → 401.
3. `fx-full` run → payload contract, KEYWORD indexes, `_collection_meta`
   point id.
4. Change detection on `fx-upsert`: unchanged and touch-only re-runs must
   not re-embed (asserted via the stub's request counter).
5. Generation sweep: a deleted file's points vanish after the next full run.
6. Upsert guards: vanished-source deletion, `empty_source_guard`, and the
   `max_delete_ratio` abort.
7. Append semantics: only new documents embed; changed documents are counted
   as `skipped_changed` and keep their old text.

The driver writes `config-live/catalog/connections.yaml` with the stack's
Qdrant as connection `primary` (api-key encrypted with the
`QI_CONNECTIONS_SECRET` of the ingest service); the jobs in `jobs.yaml`
write to it. `work/` and `config-live/` are runtime state and gitignored. The stack is
torn down with volumes at the end of a successful run; after a failure it is
left up for inspection (`docker compose down -v` in this directory cleans
up).

Host ports are chosen to avoid clashes: ingest on 18300, Qdrant on 16333,
the embeddings stub on 18090.

## Docling extraction

`docling.compose.yml` checks the docling path against a real docling-serve
(pinned by digest) and a real Tika. docling-serve sits on an internal network
without a route out, so the check also proves that no model is downloaded at
runtime. The checker generates a DOCX, a 60-row XLSX, a PDF and a scanned PNG
with German text, converts each through `process_file` with
`extraction.engine: docling`, and asserts that the sheet is cut into row groups
that each repeat the header, that no row is lost, and that OCR reads the scan.

```bash
docker compose -f tests/functional/docling.compose.yml --profile check run --rm checker
docker compose -f tests/functional/docling.compose.yml --profile check down -v
```

The docling-serve image is about 8 GB.
