"""Pydantic schema for ``jobs.yaml``.

Unknown keys are rejected everywhere (``extra="forbid"``) so a typo in an
operator-edited file surfaces as a named validation error instead of a
silently ignored setting.
"""

import re
import unicodedata
from datetime import date
from typing import Annotated, ClassVar, Literal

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


class WebdavSource(_SourceBase):
    secret_fields: ClassVar[frozenset[str]] = frozenset({"password"})

    type: Literal["webdav"]
    url: str = Field(min_length=1)
    vendor: str = "other"
    user: str = ""
    password: SecretRef | None = Field(default=None, alias="pass")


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


class ChunkingConfig(_StrictModel):
    strategy: Literal["auto", "markdown", "paragraph", "sheet_rows", "slide"] = "auto"
    words: int = Field(default=400, ge=1)
    overlap: int = Field(default=50, ge=0)

    @model_validator(mode="after")
    def _overlap_below_words(self) -> "ChunkingConfig":
        if self.overlap >= self.words:
            raise ValueError("chunking.overlap must be smaller than chunking.words")
        return self


class EmbeddingConfig(_StrictModel):
    # None falls back to QI_EMBEDDING_MODEL / QI_EMBED_BATCH_SIZE at load time.
    model: str | None = None
    batch_size: int | None = Field(default=None, ge=1)


# Payload fields written for documents when document_metadata names them.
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
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    mcp_allow_full: bool = False
    expand_embedded: bool = False
    source_template: str = "{scheme}://{label}/{rel_path}"
    # Document properties written as filterable payload fields: `date` becomes
    # document_date, `author` document_author (the sender of a mail).
    document_metadata: list[Literal["date", "author"]] = Field(default_factory=list)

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
