"""Named sources: one source definition shared by several jobs.

A catalog may declare sources once, at the top level, and let jobs point at
them::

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
          path: HR

The loader resolves a reference into an ordinary inline source before the job
is validated, so the engine, the sync and the hashes never see the
difference: a job that references a source behaves exactly like a job that
carries the same definition inline. Changing the named source (its URL, its
credential) therefore changes every job that references it at the next load.

What stays per job is the ``label``. It names the cache directory a sync
lands in and the authority of every ``source`` URI, so two jobs sharing one
label would sync into, and delete from, the same directory. It defaults to the
job id.
"""

from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter, ValidationError

from catalog.schema import Slug, SourceConfig, SourceRefConfig, _StrictModel

# The field of each source type that a job's ``path`` is appended to. Types
# without one take no path.
PATH_FIELDS: dict[str, str] = {
    "s3": "prefix",
    "azureblob": "prefix",
    "webdav": "path",
    "sftp": "path",
    "smb": "path",
    "ftp": "path",
    "local": "path",
}

_SOURCE_ADAPTER: TypeAdapter[SourceConfig] = TypeAdapter(SourceConfig)


class NamedSourceConfig(_StrictModel):
    """The validated head of a named source; the rest is a source definition."""

    name: Slug


@dataclass(frozen=True)
class NamedSource:
    """A named source as the catalog declares it, validated."""

    name: str
    # The definition without name, exactly as written (secret references unresolved).
    definition: dict[str, Any]
    # The same definition validated as a source, under a placeholder label.
    source: SourceConfig

    @property
    def type(self) -> str:
        return self.source.type


@dataclass(frozen=True)
class SourceIssue:
    """A problem of one named source; ``field`` is relative to ``sources``."""

    field: str
    message: str


def parse_named_sources(raw: Any) -> tuple[dict[str, NamedSource], list[SourceIssue]]:
    """Validate the top-level ``sources`` list.

    A source that fails is left out of the result, so every job that
    references it fails as well instead of running with half a definition.
    """
    sources: dict[str, NamedSource] = {}
    issues: list[SourceIssue] = []
    if raw is None:
        return sources, issues
    if not isinstance(raw, list):
        return sources, [SourceIssue("sources", "sources must be a list")]

    for index, entry in enumerate(raw):
        where = f"sources[{index}]"
        if not isinstance(entry, dict):
            issues.append(SourceIssue(where, "a named source must be a mapping"))
            continue
        name = entry.get("name")
        if isinstance(name, str):
            where = f"sources.{name}"
        try:
            NamedSourceConfig.model_validate({"name": name})
        except ValidationError as exc:
            issues.append(SourceIssue(f"{where}.name", exc.errors()[0]["msg"]))
            continue
        assert isinstance(name, str)
        if name in sources or any(issue.field == where for issue in issues):
            issues.append(SourceIssue(f"{where}.name", f"source '{name}' is declared twice"))
            continue
        if "label" in entry:
            issues.append(
                SourceIssue(
                    f"{where}.label",
                    "a named source has no label; each job that references it sets its own",
                )
            )
            continue
        definition = {key: value for key, value in entry.items() if key != "name"}
        try:
            source = _SOURCE_ADAPTER.validate_python({**definition, "label": name})
        except ValidationError as exc:
            for error in exc.errors():
                parts = list(error["loc"])
                # The discriminated union puts the type in front; the catalog has none there.
                if parts and parts[0] == definition.get("type"):
                    parts = parts[1:]
                loc = ".".join(str(part) for part in parts)
                issues.append(SourceIssue(f"{where}.{loc}" if loc else where, error["msg"]))
            continue
        sources[name] = NamedSource(name=name, definition=definition, source=source)
    return sources, issues


def _join(base: Any, sub: str) -> str:
    base_text = base if isinstance(base, str) else ""
    if not sub:
        return base_text
    if not base_text:
        return sub
    return base_text.rstrip("/") + "/" + sub


def resolve_source_ref(
    raw_job: dict[str, Any], sources: dict[str, NamedSource]
) -> tuple[dict[str, Any], list[SourceIssue]]:
    """Replace a ``source: {ref: ...}`` with the inline definition it stands for.

    Returns the job unchanged when its source is inline. The reference itself
    is kept under ``source_ref`` so the job can be shown and saved the way it
    was written. Issues carry fields relative to the job.
    """
    if "source_ref" in raw_job:
        return raw_job, [
            SourceIssue("source_ref", "source_ref is set by the loader; use source.ref")
        ]
    raw_source = raw_job.get("source")
    if not isinstance(raw_source, dict) or "ref" not in raw_source:
        return raw_job, []

    try:
        ref = SourceRefConfig.model_validate(raw_source)
    except ValidationError as exc:
        return raw_job, [
            SourceIssue(
                "source." + ".".join(str(part) for part in error["loc"]), error["msg"]
            )
            for error in exc.errors()
        ]

    named = sources.get(ref.ref)
    if named is None:
        return raw_job, [
            SourceIssue(
                "source.ref",
                f"unknown or invalid source '{ref.ref}'; declare it under sources",
            )
        ]

    definition = dict(named.definition)
    if ref.path:
        path_field = PATH_FIELDS.get(named.type)
        if path_field is None:
            return raw_job, [
                SourceIssue("source.path", f"a {named.type} source takes no path")
            ]
        definition[path_field] = _join(definition.get(path_field), ref.path)

    job_id = raw_job.get("id")
    label = ref.label or (job_id if isinstance(job_id, str) else None)
    resolved = dict(raw_job)
    resolved["source"] = {**definition, "label": label}
    resolved["source_ref"] = ref.model_dump(exclude_none=True)
    return resolved, []


__all__ = [
    "PATH_FIELDS",
    "NamedSource",
    "SourceIssue",
    "SourceRefConfig",
    "parse_named_sources",
    "resolve_source_ref",
]

