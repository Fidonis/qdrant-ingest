"""Pydantic schema for ``jobs.yaml``.

Unknown keys are rejected everywhere (``extra="forbid"``) so a typo in an
operator-edited file surfaces as a named validation error instead of a
silently ignored setting.
"""

import re
import unicodedata
from datetime import date
from typing import Annotated, ClassVar, Literal
from urllib.parse import unquote, urlsplit, urlunsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

from catalog.secrets import SecretRef

SLUG_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
COLLECTION_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$"

Slug = Annotated[str, Field(pattern=SLUG_PATTERN)]

# Payload keys owned by the ingestion contract; extra_payload may not shadow
# them because qdrant-mcp-rbac and the generation sweep depend on their values.
RESERVED_PAYLOAD_KEYS = frozenset(
    {"text", "source", "ingest_job", "ingest_run", "acl_tags", "acl_users", "acl_groups"}
)

# The payload fields that decide who may read a point. Kept apart from the
# other payload so a change to them alone is applied without re-embedding.
ACCESS_FIELDS: tuple[str, ...] = ("acl_tags", "acl_users", "acl_groups")

_EVERY_RE = re.compile(r"^(\d+)(s|m|h|d)$")
_EVERY_FACTORS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# A person or group as the consumer compares it: exactly, so stray blanks would
# silently match nobody.
AclName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def nextcloud_location(url: str, user: str, path: str) -> tuple[str, str, str]:
    """Split a Nextcloud WebDAV URL into (server base URL, user id, root folder).

    The root folder is relative to the user's files, decoded, without slashes
    at either end, and includes the source's own ``path``.
    """
    parts = urlsplit(url)
    marker_files, marker_legacy = "/remote.php/dav/files/", "/remote.php/webdav"
    if marker_files in parts.path:
        prefix, rest = parts.path.split(marker_files, 1)
        dav_user, _, folder = rest.partition("/")
        dav_user = unquote(dav_user)
    elif marker_legacy in parts.path:
        prefix, folder = parts.path.split(marker_legacy, 1)
        dav_user = user
    else:
        raise ValueError(
            "a Nextcloud rights provider needs a url of the form "
            "https://<host>/remote.php/dav/files/<user>/<folder>"
        )
    if not dav_user:
        raise ValueError("the Nextcloud user is neither in the url nor in user")
    base = urlunsplit((parts.scheme, parts.netloc, prefix.rstrip("/"), "", ""))
    root = "/".join(
        segment
        for segment in (unquote(folder).strip("/"), path.strip("/"))
        if segment
    )
    return base, dav_user, unicodedata.normalize("NFC", root)


# ── Sources ───────────────────────────────────────────────────────────────────


class _SourceBase(_StrictModel):
    # Names of fields holding SecretRef values; the loader walks this to check
    # that every referenced environment variable actually exists.
    secret_fields: ClassVar[frozenset[str]] = frozenset()

    label: Slug
    rclone_flags: list[str] = Field(default_factory=list)

    def secret_env_names(self) -> dict[str, str]:
        """Map of field name -> referenced environment variable name."""
        result: dict[str, str] = {}
        for field_name in self.secret_fields:
            value = getattr(self, field_name)
            if value is not None:
                result[field_name] = value
        return result


class S3Source(_SourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"access_key_id", "secret_access_key"})

    type: Literal["s3"]
    bucket: str = Field(min_length=1)
    prefix: str = ""
    provider: str = "AWS"
    region: str = ""
    endpoint: str = ""
    access_key_id: SecretRef | None = None
    secret_access_key: SecretRef | None = None


class NextcloudRightsConfig(_StrictModel):
    """Derive document rights from Nextcloud at every run (see rights.nextcloud)."""

    provider: Literal["nextcloud"]
    # Nextcloud group -> identity provider group. A group that grants read
    # access and is missing here makes its folder readable by nobody.
    group_map: dict[str, AclName] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=30.0, gt=0)


class WebdavSource(_SourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"password"})

    type: Literal["webdav"]
    url: str = Field(min_length=1)
    vendor: str = "other"
    user: str = ""
    password: SecretRef | None = Field(default=None, alias="pass")
    # Folder below the URL, as rclone's remote path; a job that references a
    # named source appends its own path here.
    path: str = ""
    rights: NextcloudRightsConfig | None = None

    @model_validator(mode="after")
    def _rights_need_nextcloud(self) -> "WebdavSource":
        if self.rights is not None:
            if self.vendor != "nextcloud":
                raise ValueError("rights.provider nextcloud needs vendor: nextcloud")
            nextcloud_location(self.url, self.user, self.path)
        return self


class SftpSource(_SourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"password", "key_file"})

    type: Literal["sftp"]
    host: str = Field(min_length=1)
    port: int = Field(default=22, ge=1, le=65535)
    user: str = ""
    password: SecretRef | None = Field(default=None, alias="pass")
    # PEM content resolved from the environment, never a filesystem path.
    key_file: SecretRef | None = None
    path: str = "/"


class SmbSource(_SourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"password"})

    type: Literal["smb"]
    host: str = Field(min_length=1)
    share: str = Field(min_length=1)
    user: str = ""
    password: SecretRef | None = Field(default=None, alias="pass")
    path: str = ""


class FtpSource(_SourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"password"})

    type: Literal["ftp"]
    host: str = Field(min_length=1)
    port: int = Field(default=21, ge=1, le=65535)
    user: str = ""
    password: SecretRef | None = Field(default=None, alias="pass")
    path: str = ""
    tls: bool = False


class LocalSource(_SourceBase):
    type: Literal["local"]
    # Container-absolute path below the read-only /data/local bind mount; the
    # loader validates the prefix against the configured mount point.
    path: str = Field(min_length=1)


class GdriveSource(_SourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"service_account_json", "token"})

    type: Literal["gdrive"]
    service_account_json: SecretRef | None = None
    token: SecretRef | None = None
    root_folder_id: str = ""


class AzureBlobSource(_SourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"key", "sas_url"})

    type: Literal["azureblob"]
    account: str = Field(min_length=1)
    container: str = Field(min_length=1)
    key: SecretRef | None = None
    sas_url: SecretRef | None = None
    prefix: str = ""


class HttpSource(_SourceBase):
    type: Literal["http"]
    url: str = Field(min_length=1)


# ── Sources read by the ingester itself (no rclone) ───────────────────────────


def _plain_folder(value: str) -> str:
    folder = unicodedata.normalize("NFC", value.strip("/"))
    if folder and any(part in ("", ".", "..") for part in folder.split("/")):
        raise ValueError("folder must be a plain relative path without '.' or '..'")
    return folder


class _NativeSourceBase(_SourceBase):
    """A source the ingester reads through the system's own API.

    Its files land in the cache landing zone like an rclone sync, so the scan,
    the change detection and the deletion of vanished documents stay the same.
    ``item_fields`` are payload fields the source writes per document; they are
    rewritten in place when they change, like the access fields.
    """

    item_fields: ClassVar[tuple[str, ...]] = ()

    @field_validator("rclone_flags")
    @classmethod
    def _no_rclone_flags(cls, value: list[str]) -> list[str]:
        if value:
            raise ValueError("rclone_flags apply to rclone sources only")
        return value


class GraphRightsConfig(_StrictModel):
    """Derive document rights from the item permissions in Microsoft 365."""

    provider: Literal["graph"]
    # Entra group object id, or "sharepoint:<SharePoint group name>" ->
    # identity provider group. A group that grants reading and is missing here
    # makes the document readable by nobody.
    group_map: dict[str, AclName] = Field(default_factory=dict)
    # Permissions of unchanged items are read again after this many hours;
    # items the delta query reports as changed are read at every run.
    refresh_hours: float = Field(default=24.0, gt=0)
    # Ask the delta query to report sharing changes as well. Microsoft documents
    # that this needs Sites.FullControl.All, so it is off unless asked for.
    track_sharing_changes: bool = False


class _GraphSourceBase(_NativeSourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"certificate"})
    item_fields: ClassVar[tuple[str, ...]] = ("item_name", "item_path", "web_url")

    tenant_id: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    # PEM with the private key and the certificate of the app registration.
    certificate: SecretRef
    # Folder below the drive root; empty reads the whole drive.
    folder: str = ""
    rights: GraphRightsConfig | None = None
    graph_url: str = "https://graph.microsoft.com"
    login_url: str = "https://login.microsoftonline.com"
    timeout_seconds: float = Field(default=60.0, gt=0)

    @field_validator("folder")
    @classmethod
    def _plain_relative_folder(cls, value: str) -> str:
        return _plain_folder(value)

    @field_validator("graph_url", "login_url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("Microsoft Graph is reached over https only")
        return value.rstrip("/")


class SharepointSource(_GraphSourceBase):
    type: Literal["sharepoint"]
    # "<host>:/sites/<name>" or a site id.
    site: str = ""
    # Name of the document library; empty takes the site's default library.
    library: str = ""
    # The drive id instead of site and library.
    drive_id: str = ""

    @model_validator(mode="after")
    def _site_or_drive(self) -> "SharepointSource":
        if not self.site and not self.drive_id:
            raise ValueError("a sharepoint source needs site or drive_id")
        if self.drive_id and (self.site or self.library):
            raise ValueError("drive_id excludes site and library")
        return self


class OnedriveSource(_GraphSourceBase):
    type: Literal["onedrive"]
    # User principal name or object id of the drive's owner.
    user: str = Field(min_length=1)


class ImapSource(_NativeSourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"password"})
    item_fields: ClassVar[tuple[str, ...]] = ("document_date", "document_author", "mail_folder")

    type: Literal["imap"]
    host: str = Field(min_length=1)
    # tls: TLS from the first byte (port 993); starttls: upgrade on port 143.
    # There is no unencrypted mode.
    security: Literal["tls", "starttls"] = "tls"
    port: int | None = Field(default=None, ge=1, le=65535)
    user: str = Field(min_length=1)
    password: SecretRef = Field(alias="pass")
    folders: list[str] = Field(default_factory=lambda: ["INBOX"], min_length=1)
    # Only mails received on or after this day.
    since: date | None = None
    timeout_seconds: float = Field(default=60.0, gt=0)

    @field_validator("folders")
    @classmethod
    def _unique_folders(cls, value: list[str]) -> list[str]:
        if any(not folder.strip() for folder in value):
            raise ValueError("folders must not contain an empty name")
        if len(set(value)) != len(value):
            raise ValueError("folders names a folder twice")
        return value

    @property
    def effective_port(self) -> int:
        if self.port is not None:
            return self.port
        return 993 if self.security == "tls" else 143


NATIVE_SOURCE_TYPES = (SharepointSource, OnedriveSource, ImapSource)


SourceConfig = Annotated[
    S3Source
    | WebdavSource
    | SftpSource
    | SmbSource
    | FtpSource
    | LocalSource
    | GdriveSource
    | AzureBlobSource
    | HttpSource
    | SharepointSource
    | OnedriveSource
    | ImapSource,
    Field(discriminator="type"),
]


class SourceRefConfig(_StrictModel):
    """A job's reference to a named source (see catalog.named_sources)."""

    ref: Slug
    # Below the named source's own path, prefix or bucket folder.
    path: str = ""
    # Defaults to the job id: the label names the job's cache directory, so it
    # is never shared.
    label: Slug | None = None

    @field_validator("path")
    @classmethod
    def _plain_relative(cls, value: str) -> str:
        path = value.strip("/")
        if path and any(part in ("", ".", "..") for part in path.split("/")):
            raise ValueError("path must be a plain relative path without '.' or '..'")
        return path


# ── Job sections ──────────────────────────────────────────────────────────────


class FiltersConfig(_StrictModel):
    # An empty include list means "every supported format".
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    max_file_bytes: int | None = Field(default=None, ge=1)


class AclRule(_StrictModel):
    """Who may read the files below one folder of the source."""

    prefix: str = Field(min_length=1)
    users: list[AclName] = Field(default_factory=list)
    groups: list[AclName] = Field(default_factory=list)

    @field_validator("prefix")
    @classmethod
    def _normalized_prefix(cls, value: str) -> str:
        prefix = unicodedata.normalize("NFC", value.strip("/"))
        if not prefix:
            raise ValueError("prefix must name a folder or file below the source root")
        if any(part in ("", ".", "..") for part in prefix.split("/")):
            raise ValueError("prefix must be a plain relative path without '.' or '..'")
        return prefix

    def matches(self, rel_path: str) -> bool:
        """True for the path itself and everything below it, by whole segments.

        Compared in composed form (NFC): some systems store an umlaut as letter
        plus accent, and the rule for such a folder must still apply.
        """
        path = unicodedata.normalize("NFC", rel_path)
        return path == self.prefix or path.startswith(self.prefix + "/")


class TargetConfig(_StrictModel):
    collection: str = Field(pattern=COLLECTION_PATTERN)
    # Name of a connection in connections.yaml. Required -- there is no implicit
    # default instance. The loader checks that the name actually resolves.
    connection: Slug
    acl_tags: list[str] = Field(default_factory=list)
    # Persons and groups that may read every file of the job, unless a rule in
    # acl_rules names the file's folder.
    acl_users: list[AclName] = Field(default_factory=list)
    acl_groups: list[AclName] = Field(default_factory=list)
    acl_rules: list[AclRule] = Field(default_factory=list)
    extra_payload: dict[str, JsonValue] = Field(default_factory=dict)
    # Write a sparse vector (text-sparse) next to the dense one, for hybrid
    # retrieval. A property of the collection: it is set when the collection is
    # created, and every job serving the collection must agree on it.
    hybrid: bool = False
    # Add the full-text index to a collection that exists without one. A
    # collection the ingester creates always gets it.
    text_index: bool = False

    @field_validator("acl_rules")
    @classmethod
    def _unique_prefixes(cls, value: list[AclRule]) -> list[AclRule]:
        seen: set[str] = set()
        for rule in value:
            if rule.prefix in seen:
                raise ValueError(f"acl_rules names prefix '{rule.prefix}' twice")
            seen.add(rule.prefix)
        return value

    @property
    def has_rights(self) -> bool:
        """True when the job describes persons or groups at all."""
        return bool(self.acl_users or self.acl_groups or self.acl_rules)

    def access_payload(self, rel_path: str) -> dict[str, list[str]]:
        """The access fields of a file's points; empty when the job sets none.

        The rule with the longest prefix matching ``rel_path`` replaces the
        job-wide lists, so a folder can be narrower than its parent. Persons and
        groups are sorted and de-duplicated, so equal rights hash equally;
        ``acl_tags`` stay exactly as configured, as earlier releases wrote them.
        """
        payload: dict[str, list[str]] = {}
        if self.acl_tags:
            payload["acl_tags"] = list(self.acl_tags)
        if not self.has_rights:
            return payload
        users, groups = self.acl_users, self.acl_groups
        matching = [rule for rule in self.acl_rules if rule.matches(rel_path)]
        if matching:
            rule = max(matching, key=lambda r: len(r.prefix))
            users, groups = rule.users, rule.groups
        payload["acl_users"] = sorted(set(users))
        payload["acl_groups"] = sorted(set(groups))
        return payload

    @field_validator("extra_payload")
    @classmethod
    def _no_reserved_keys(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        clashes = RESERVED_PAYLOAD_KEYS.intersection(value)
        if clashes:
            raise ValueError(
                "extra_payload may not override contract fields: " + ", ".join(sorted(clashes))
            )
        return value


class ScheduleConfig(_StrictModel):
    # cron and every are mutually exclusive; both absent means manual-only.
    cron: str | None = None
    every: str | None = None
    timezone: str | None = None
    jitter_seconds: int = Field(default=30, ge=0)
    misfire_grace_seconds: int = Field(default=300, ge=0)
    run_on_startup: Literal["never", "if_missed", "always"] = "if_missed"

    @model_validator(mode="after")
    def _cron_xor_every(self) -> "ScheduleConfig":
        if self.cron is not None and self.every is not None:
            raise ValueError("schedule accepts either cron or every, not both")
        if self.every is not None and _EVERY_RE.match(self.every) is None:
            raise ValueError("every must look like '30s', '15m', '4h', or '1d'")
        return self

    @property
    def every_seconds(self) -> int | None:
        if self.every is None:
            return None
        match = _EVERY_RE.match(self.every)
        assert match is not None  # validated above
        return int(match.group(1)) * _EVERY_FACTORS[match.group(2)]

    @property
    def is_manual_only(self) -> bool:
        return self.cron is None and self.every is None


class TableConfig(_StrictModel):
    """Row-aware chunking of CSV, TSV and spreadsheet files (see chunk.table).

    Absent, tables are chunked as before: fixed row groups under the first line.
    """

    # auto: the first row among the top rows that reads like column labels;
    # first_row: always the first row; none: the table has no header.
    header: Literal["auto", "first_row", "none"] = "auto"
    # row: one chunk per data row; group: one per value of `group_by`;
    # sheet: one per sheet, split at chunking.words with the header repeated.
    unit: Literal["row", "group", "sheet"] = "row"
    group_by: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _group_needs_key(self) -> "TableConfig":
        if self.unit == "group" and self.group_by is None:
            raise ValueError("table.unit 'group' needs table.group_by, the key column")
        if self.unit != "group" and self.group_by is not None:
            raise ValueError("table.group_by applies to table.unit 'group' only")
        return self


class ChunkingConfig(_StrictModel):
    strategy: Literal["auto", "markdown", "paragraph", "sheet_rows", "slide"] = "auto"
    words: int = Field(default=400, ge=1)
    overlap: int = Field(default=50, ge=0)
    table: TableConfig | None = None
    # Hard upper bound per chunk in characters. A word count alone does not bound
    # the tokens: a table row without spaces counts as one word and can exceed the
    # context of the embedding model. None keeps the chunks exactly as before.
    max_chars: int | None = Field(default=None, ge=200)

    @model_validator(mode="after")
    def _overlap_below_words(self) -> "ChunkingConfig":
        if self.overlap >= self.words:
            raise ValueError("chunking.overlap must be smaller than chunking.words")
        return self


class ExtractionConfig(_StrictModel):
    # tika: every binary format goes through Tika (the default, as before).
    # docling: documents, spreadsheets, presentations, HTML and images go through
    # docling-serve, which keeps headings and tables as markdown; mail and the
    # formats read natively stay as they are.
    engine: Literal["tika", "docling"] = "tika"
    # On a docling failure, extract the same file with Tika instead of failing it.
    fallback: bool = True


class EmbeddingConfig(_StrictModel):
    # None falls back to QI_EMBEDDING_MODEL / QI_EMBED_BATCH_SIZE at load time.
    model: str | None = None
    batch_size: int | None = Field(default=None, ge=1)


# Payload fields written for table chunks when chunking.table is set, and for
# documents when document_metadata names them. Only then may extra_payload not use
# the names, so a catalog written before they existed keeps loading.
TABLE_PAYLOAD_KEYS = frozenset({"table_sheet", "table_row", "table_group"})
METADATA_PAYLOAD_KEYS: dict[str, str] = {"date": "document_date", "author": "document_author"}


class SafetyConfig(_StrictModel):
    max_delete_ratio: float = Field(default=0.25, ge=0.0, le=1.0)
    empty_source_guard: bool = True


class JobConfig(_StrictModel):
    id: Slug
    enabled: bool = True
    description: str = ""
    source: SourceConfig
    filters: FiltersConfig = Field(default_factory=FiltersConfig)
    target: TargetConfig
    mode: Literal["full", "append", "upsert"]
    full_scope: Literal["job", "collection"] = "job"
    append_probe: Literal["auto", "state", "qdrant"] = "auto"
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)
    extraction: ExtractionConfig = Field(default_factory=ExtractionConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    mcp_allow_full: bool = False
    expand_embedded: bool = False
    # Index the files inside a ZIP archive as documents of their own. Off, an
    # archive is skipped as unsupported.
    expand_archives: bool = False
    source_template: str = "{scheme}://{label}/{rel_path}"
    # Document properties written as filterable payload fields: `date` becomes
    # document_date, `author` document_author (the sender of a mail).
    document_metadata: list[Literal["date", "author"]] = Field(default_factory=list)
    # off: index what is extracted. new: a document that was never indexed waits
    # for approval. flagged: only such a document with a quality flag waits.
    review: Literal["off", "new", "flagged"] = "off"
    # Set by the loader when ``source`` was a reference to a named source;
    # ``source`` then holds the resolved definition.
    source_ref: SourceRefConfig | None = None

    @field_validator("document_metadata")
    @classmethod
    def _unique_metadata(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("document_metadata names a field twice")
        return value

    @model_validator(mode="after")
    def _native_source_rules(self) -> "JobConfig":
        source = self.source
        if not isinstance(source, NATIVE_SOURCE_TYPES):
            return self
        if self.target.acl_rules:
            raise ValueError(
                f"acl_rules do not apply to {source.type} sources: their documents are "
                "stored by id, not by folder"
            )
        clashes = set(source.item_fields) & set(self.target.extra_payload)
        if clashes:
            raise ValueError(
                f"extra_payload may not override fields the {source.type} source writes: "
                + ", ".join(sorted(clashes))
            )
        if isinstance(source, ImapSource) and (self.filters.include or self.filters.exclude):
            raise ValueError("an imap source selects mails with folders and since, not filters")
        if getattr(source, "rights", None) is not None:
            if self.target.acl_users or self.target.acl_groups:
                raise ValueError(
                    "acl_users and acl_groups and a rights provider exclude each other; "
                    "the provider derives them per document"
                )
            if self.mode == "append":
                raise ValueError(
                    "a rights provider needs mode upsert or full: append never updates "
                    "the rights of indexed documents"
                )
        return self

    @model_validator(mode="after")
    def _optional_fields_free(self) -> "JobConfig":
        taken = set(self.target.extra_payload)
        clashes = {METADATA_PAYLOAD_KEYS[name] for name in self.document_metadata} & taken
        if self.chunking.table is not None:
            clashes |= TABLE_PAYLOAD_KEYS & taken
        if clashes:
            raise ValueError(
                "extra_payload may not set fields this job writes itself: "
                + ", ".join(sorted(clashes))
            )
        return self

    @model_validator(mode="after")
    def _rights_provider_rules(self) -> "JobConfig":
        if self.rights_provider is None:
            return self
        if self.target.acl_rules:
            raise ValueError(
                "acl_rules and a rights provider exclude each other; the provider "
                "derives the rules per folder"
            )
        if self.mode == "append":
            raise ValueError(
                "a rights provider needs mode upsert or full: append never updates "
                "the rights of indexed documents"
            )
        return self

    @property
    def rights_provider(self) -> NextcloudRightsConfig | None:
        """The Nextcloud rights provider of a webdav source, when it has one.

        Only webdav: the rights of a graph source are read with its items during
        the sync (sources.native) and reach the runner as item fields.
        """
        if isinstance(self.source, WebdavSource):
            return self.source.rights
        return None

    @field_validator("source_template")
    @classmethod
    def _template_placeholders(cls, value: str) -> str:
        if "{rel_path}" not in value or "{label}" not in value:
            raise ValueError("source_template must contain {label} and {rel_path}")
        return value

    def source_uri(self, rel_path: str) -> str:
        """Canonical payload ``source`` value for a file of this job."""
        return self.source_template.format(
            scheme=self.source.type, label=self.source.label, rel_path=rel_path
        )

    def source_prefix(self) -> str:
        """The template rendered with an empty rel_path — the job's URI prefix."""
        return self.source_uri("")
