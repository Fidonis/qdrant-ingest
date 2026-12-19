"""Request bodies of the REST control plane."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from catalog.schema import AclName
from engine.tuning import MAX_SAMPLE_FILES, MAX_TTL_SECONDS, MIN_TTL_SECONDS


class ValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The catalog text to check. A real catalog is a few kilobytes; the cap only keeps a
    # careless client from posting something that makes the parser work for seconds.
    raw: str = Field(max_length=2_000_000)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["full", "append", "upsert"] | None = None
    full_scope: Literal["job", "collection"] | None = None
    dry_run: bool = False
    skip_sync: bool = False
    force: bool = False
    queue: bool = False
    # `false` skips the deletion phase of an `upsert` run: documents are added and
    # replaced, nothing that is missing from the scan is removed.
    delete_vanished: bool = True


class ChunkingVariant(BaseModel):
    """A chunking variant: every field optional, checked once merged with the job's."""

    model_config = ConfigDict(extra="forbid")

    strategy: Literal["auto", "markdown", "paragraph", "sheet_rows", "slide"] | None = None
    words: int | None = Field(default=None, ge=1)
    overlap: int | None = Field(default=None, ge=0)
    # An explicit null removes a cap the job sets; left out, the job's cap stays.
    max_chars: int | None = Field(default=None, ge=200)

    def overrides(self) -> dict[str, Any]:
        # null means "the job's value", except for max_chars, where it is the
        # value "no cap"; a field left out always keeps the job's value.
        return {
            key: value
            for key, value in self.model_dump(exclude_unset=True).items()
            if value is not None or key == "max_chars"
        }


class ExtractionVariant(BaseModel):
    """An extraction variant: every field optional, laid over the job's."""

    model_config = ConfigDict(extra="forbid")

    engine: Literal["tika", "docling"] | None = None
    fallback: bool | None = None

    def overrides(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class _SampleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Paths relative to the job's source root, as the documents listing names them.
    # Empty: `sample` files spread over the job's scan.
    files: list[str] = Field(default_factory=list, max_length=MAX_SAMPLE_FILES)
    sample: int = Field(default=3, ge=1, le=MAX_SAMPLE_FILES)
    # Laid over the job's chunking and extraction; fields left out keep the
    # job's value.
    chunking: ChunkingVariant | None = None
    extraction: ExtractionVariant | None = None


class ChunkPreviewRequest(_SampleRequest):
    # Chunks returned per file; chunk_count still counts all of them.
    max_chunks: int = Field(default=50, ge=1, le=500)


class SandboxReaders(BaseModel):
    """Who may read a sandbox: written as ``acl_users`` / ``acl_groups`` on
    every sandbox point in place of the job's rights."""

    model_config = ConfigDict(extra="forbid")

    users: list[AclName] = Field(default_factory=list, max_length=100)
    groups: list[AclName] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def _someone(self) -> "SandboxReaders":
        if not self.users and not self.groups:
            raise ValueError("readers must name at least one user or group")
        return self


class SandboxRequest(_SampleRequest):
    job_id: str
    ttl_seconds: int = Field(default=3600, ge=MIN_TTL_SECONDS, le=MAX_TTL_SECONDS)
    # Explicit readers of the sandbox; left out, the job's rights apply (or
    # nobody's, for a job with a rights provider).
    readers: SandboxReaders | None = None
