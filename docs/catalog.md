# Catalog entry

A platform that keeps a catalog of its tool servers (in papAIa:
`platform/services.json`, rendered from `exposes:` declarations, schema
`exposes.v1`) needs to know, for each tool, its effect, input schema, highest
data class and, for a write, the resource it acts on. This page states all of
it for the MCP server of the ingester, and the change events it emits, as the
exact entry to declare.

The server itself carries the same declaration in
[`src/mcp_app/operations.json`](../src/mcp_app/operations.json): `tools/list`
reports exactly the declared input schemas, and every call is checked against
its schema before it runs. A test keeps this page and that file in step.

## Who may call, and with which token

The MCP endpoint (`QI_MCP_PATH`, default `/mcp`) accepts a bearer token that

- is signed by the configured issuer (`OIDC_ISSUER`) and not expired,
- carries the server's audience (`QI_OIDC_AUDIENCE`, default
  `mcp-qdrant-ingest`) in `aud`, alone or among others, and
- grants the operator role (`QI_OIDC_OPERATOR_ROLE`, default
  `qdrant-ingest-operator`) as a realm role or a client role. An empty setting
  admits every valid token.

Which client the token was issued to (`azp`) does not matter. A token that a
module obtained by token exchange for the server's audience (the person's
token exchanged for one that carries only `mcp-qdrant-ingest`) is therefore
accepted like a token of the chat client, and the same role check applies to
it: the exchanged token must still carry the person's operator role.

Every caller the gate admits has the same rights:

| Resource type | Ids | Rights | Tools |
|---|---|---|---|
| `job` | every configured job | `read` | `list_ingest_jobs`, `get_ingest_job`, `get_ingest_status`, `list_ingest_runs`, `get_ingest_run` |
| | | `write` | `trigger_reindex` |
| `collection` | the target collection of every enabled job | `read` | `list_ingest_collections` |

No tool deletes, so `delete` is held on nothing. Runs belong to their job and
are read with the job's `read` right.

## The standard operations

`describe_access` (effect `read`, no input) answers with the caller's own
rights, grouped per resource type:

```json
{
  "scopes": [
    {"resource_type": "job", "ids_or_pattern": ["contracts", "handbook"], "rights": ["read", "write"]},
    {"resource_type": "collection", "ids_or_pattern": ["documents"], "rights": ["read"]}
  ],
  "as_of": "2026-12-19T10:15:02Z"
}
```

`check_access` (effect `check`) takes up to 100 resources and one right and
answers, in the asked order, whether the caller holds it:

```json
{"resources": [{"type": "job", "id": "contracts"}, {"type": "job", "id": "gone"}], "right": "write"}
```

```json
{"results": [{"type": "job", "id": "contracts", "allowed": true}, {"type": "job", "id": "gone", "allowed": false}]}
```

A job that does not exist and one the caller may not use look the same. Both
operations read only the loaded job catalog: they call neither Qdrant nor the
state database, start nothing and carry ids and rights only.

## Effects and data classes

| Tool | Effect | Retry | Highest data class | Why |
|---|---|---|---|---|
| `list_ingest_jobs` | read | safe | confidential | each job's last run names the file it was working on |
| `get_ingest_job` | read | safe | confidential | the job's configuration (secrets redacted) and its recent runs |
| `trigger_reindex` | write (`job`, `job_id`) | idempotent | internal | answers with status, mode and run id |
| `get_ingest_status` | read | safe | confidential | as `list_ingest_jobs` |
| `list_ingest_runs` | read | safe | confidential | runs name the current file and carry error texts |
| `get_ingest_run` | read | safe | confidential | the run's event log names files |
| `list_ingest_collections` | read | safe | internal | collection names, point counts, embedding metadata |
| `reload_ingest_config` | read | safe | internal | validation errors of the job catalog |
| `describe_access` | read | safe | internal | ids and rights |
| `check_access` | check (`job`, `resources`) | safe | internal | ids and rights |

A file or folder name can name a person or a confidential matter, so every
tool that returns runs is declared `confidential`.

`trigger_reindex` acts on the job named by `job_id`. Repeating it is harmless:
while the job's run is still active the repeat answers `already_running`. A
later repeat starts another run that leaves the index as the first one did: an
`upsert` or `append` run skips every unchanged document, a `full` run writes
the job's points again with the same content. It never picks a mode more
destructive than the job allows (see [modes.md](modes.md)).

`reload_ingest_config` re-reads the connections and the job catalog the operator
maintains and writes nothing; a repeated call reads the same files again. It is
therefore declared as a read, like a cache refresh.

`list_ingest_runs` clamps `limit` to 1 to 100 rather than refusing a value
outside that range.

## The entry

The entry for a papAIa core whose profile `rag` runs the ingester as service
`qdrant-ingest` on port 8300 (`QI_HTTP_PORT`) with the MCP endpoint at `/mcp`.
For another deployment adjust `address`; everything else is what the server
serves.

<!-- entry -->
```yaml
exposes:
  - id: qdrant.ingest
    kind: mcp
    title: {de: "Dokumentaufnahme", en: "Document ingestion"}
    description:
      de: "Aufnahmeaufträge und ihre Läufe einsehen, eine Neuindizierung starten und über neue, geänderte und entfernte Dokumente benachrichtigen."
      en: "Inspect ingestion jobs and their runs, start a re-index and announce new, changed and removed documents."
    address: {service: qdrant-ingest, port: 8300, scheme: http, path: /mcp}
    audience: mcp-qdrant-ingest
    identity: [person]
    standard_operations: [describe_access, check_access]
    operations:
      - name: list_ingest_jobs
        version: 1
        title: {de: "Aufträge auflisten", en: "List jobs"}
        via: tools
        effect: read
        retry: safe
        input_schema:
          type: object
          additionalProperties: false
          properties: {}
        output_schema: {type: object}
        data_class_max: confidential
        rights_check: server
        role_hint: "Ingestion operators only"
      - name: get_ingest_job
        version: 1
        title: {de: "Auftrag anzeigen", en: "Show job"}
        via: tools
        effect: read
        retry: safe
        input_schema:
          type: object
          additionalProperties: false
          required: [job_id]
          properties:
            job_id: {type: string, minLength: 1, maxLength: 64}
        output_schema: {type: object}
        data_class_max: confidential
        rights_check: server
        role_hint: "Ingestion operators only"
      - name: trigger_reindex
        version: 1
        title: {de: "Neuindizierung starten", en: "Start re-index"}
        via: tools
        effect: write
        retry: idempotent
        input_schema:
          type: object
          additionalProperties: false
          required: [job_id]
          properties:
            job_id: {type: string, minLength: 1, maxLength: 64}
            mode: {enum: [full, append, upsert, null]}
        output_schema: {type: object}
        data_class_max: internal
        resource: {type: job, id_field: job_id}
        rights_check: server
        role_hint: "Ingestion operators only"
      - name: get_ingest_status
        version: 1
        title: {de: "Status anzeigen", en: "Show status"}
        via: tools
        effect: read
        retry: safe
        input_schema:
          type: object
          additionalProperties: false
          properties:
            job_id: {type: [string, "null"], minLength: 1, maxLength: 64}
        output_schema: {type: object}
        data_class_max: confidential
        rights_check: server
        role_hint: "Ingestion operators only"
      - name: list_ingest_runs
        version: 1
        title: {de: "Läufe auflisten", en: "List runs"}
        via: tools
        effect: read
        retry: safe
        input_schema:
          type: object
          additionalProperties: false
          properties:
            job_id: {type: [string, "null"], minLength: 1, maxLength: 64}
            limit: {type: integer}
        output_schema: {type: object}
        data_class_max: confidential
        rights_check: server
        role_hint: "Ingestion operators only"
      - name: get_ingest_run
        version: 1
        title: {de: "Lauf anzeigen", en: "Show run"}
        via: tools
        effect: read
        retry: safe
        input_schema:
          type: object
          additionalProperties: false
          required: [run_id]
          properties:
            run_id: {type: string, minLength: 1, maxLength: 64}
        output_schema: {type: object}
        data_class_max: confidential
        rights_check: server
        role_hint: "Ingestion operators only"
      - name: list_ingest_collections
        version: 1
        title: {de: "Sammlungen auflisten", en: "List collections"}
        via: tools
        effect: read
        retry: safe
        input_schema:
          type: object
          additionalProperties: false
          properties: {}
        output_schema: {type: object}
        data_class_max: internal
        rights_check: server
        role_hint: "Ingestion operators only"
      - name: reload_ingest_config
        version: 1
        title: {de: "Konfiguration neu laden", en: "Reload configuration"}
        via: tools
        effect: read
        retry: safe
        input_schema:
          type: object
          additionalProperties: false
          properties: {}
        output_schema: {type: object}
        data_class_max: internal
        rights_check: server
        role_hint: "Ingestion operators only"
      - name: describe_access
        version: 1
        title: {de: "Eigene Rechte anzeigen", en: "Describe own access"}
        via: tools
        effect: read
        retry: safe
        input_schema:
          type: object
          additionalProperties: false
          properties: {}
        output_schema: {type: object}
        data_class_max: internal
        rights_check: server
      - name: check_access
        version: 1
        title: {de: "Rechte prüfen", en: "Check access"}
        via: tools
        effect: check
        retry: safe
        input_schema:
          type: object
          additionalProperties: false
          required: [resources, right]
          properties:
            resources:
              type: array
              minItems: 1
              maxItems: 100
              items:
                type: object
                additionalProperties: false
                required: [type, id]
                properties:
                  type: {enum: [job, collection]}
                  id: {type: string, minLength: 1, maxLength: 255}
            right: {enum: [read, write, delete]}
        output_schema: {type: object}
        data_class_max: internal
        resource: {type: job, id_field: resources}
        rights_check: server
    events:
      - name: document.added
        version: 1
        title: {de: "Dokument aufgenommen", en: "Document added"}
        payload_schema:
          type: object
          additionalProperties: false
          required: [job, collection, document_id, content_sha256, run_id]
          properties:
            job: {type: string, minLength: 1, maxLength: 64}
            collection: {type: string, minLength: 1, maxLength: 128}
            document_id: {type: string, format: uuid}
            content_sha256: {type: string, pattern: "^[0-9a-f]{64}$"}
            run_id: {type: [string, "null"], maxLength: 64}
        data_class_max: internal
      - name: document.updated
        version: 1
        title: {de: "Dokument geändert", en: "Document updated"}
        payload_schema:
          type: object
          additionalProperties: false
          required: [job, collection, document_id, content_sha256, run_id]
          properties:
            job: {type: string, minLength: 1, maxLength: 64}
            collection: {type: string, minLength: 1, maxLength: 128}
            document_id: {type: string, format: uuid}
            content_sha256: {type: string, pattern: "^[0-9a-f]{64}$"}
            run_id: {type: [string, "null"], maxLength: 64}
        data_class_max: internal
      - name: document.removed
        version: 1
        title: {de: "Dokument entfernt", en: "Document removed"}
        payload_schema:
          type: object
          additionalProperties: false
          required: [job, collection, document_id, content_sha256, run_id]
          properties:
            job: {type: string, minLength: 1, maxLength: 64}
            collection: {type: string, minLength: 1, maxLength: 128}
            document_id: {type: string, format: uuid}
            content_sha256: {type: string, pattern: "^[0-9a-f]{64}$"}
            run_id: {type: [string, "null"], maxLength: 64}
        data_class_max: internal
```

## The events

The three events are the change events of the ingester (`document.added`,
`document.updated`, `document.removed`, each in version 1). Their
`payload_schema` describes the CloudEvents `data` member. They carry ids only:
the job, the collection, the opaque document id (the point id of the
document's first chunk), the content hash and the run, never a title, a text
or a path. That is why their highest data class is `internal`, whatever the
documents hold. A receiver resolves `document_id` with its own identity and
rights, for example by reading the point from `collection` through a search
server that enforces the reader's access; a reader without access finds
nothing. For `document.removed` the point is gone, and `content_sha256` is the
last announced hash.

The ingester sends events only while `QI_EVENTS_TARGET_URL` and
`QI_EVENTS_SECRET` are set: it posts each event to
`<QI_EVENTS_TARGET_URL>/<event name>`, signed with the secret (Standard
Webhooks headers, HMAC-SHA256). A platform that provisions event deliveries
writes the receiver's address and the shared secret into those two variables
of the ingester's service; nothing else is needed on the ingester's side.
