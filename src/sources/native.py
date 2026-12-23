"""Sources the ingester reads through the system's own API instead of rclone.

Microsoft Graph (SharePoint, OneDrive) and IMAP have no usable rclone backend
for what a search index needs: stable document ids, permissions, mail headers.
They are read here and *materialised* into the same cache landing zone an
rclone sync writes, so the scan, the four-stage change detection, the
extraction (``expand_embedded`` included) and the deletion of vanished
documents stay exactly the same for them.

What the cache cannot carry — the name a document has right now, its rights,
the sender of a mail — goes into a manifest in the state volume. The runner
reads it after the sync step (:func:`load_items`) and writes those fields into
the payload. They take the path of the access fields: a change to them alone
is applied in place, without extraction or embedding.

The manifest and the delta position live in the state volume, never in the
cache, so the scan never sees them. A cache that is gone while the manifest
says otherwise makes the next sync read everything again instead of leaving
the cache empty, which the empty-source guard would refuse forever.
"""

import contextlib
import json
import os
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from catalog.schema import (
    NATIVE_SOURCE_TYPES,
    ImapSource,
    JobConfig,
    OnedriveSource,
    SharepointSource,
    SourceConfig,
)
from catalog.secrets import SecretResolutionError, resolve_secret
from config import Settings
from sources.rclone import SyncResult
from sources.tunnel import EgressRefusedError

NativeSource = SharepointSource | OnedriveSource | ImapSource

_SAFE = re.compile(r"[A-Za-z0-9._-]")
_EXTENSION = re.compile(r"^\.[a-z0-9]{1,10}$")


class SourceError(Exception):
    """The source could not be read. The message never carries a credential."""


def is_native(source: SourceConfig) -> bool:
    return isinstance(source, NATIVE_SOURCE_TYPES)


# ── cache layout helpers ─────────────────────────────────────────────────────


def encode_segment(value: str) -> str:
    """One path segment that is safe on every filesystem and in a source URI.

    ``!`` separates an embedded document from its container and ``/`` separates
    folders, so neither may appear raw. Everything outside ``[A-Za-z0-9._-]``
    is written as ``%XX`` of its UTF-8 bytes; a segment of dots only is
    encoded entirely.
    """
    if value.strip(".") == "":
        return "".join(f"%{byte:02X}" for byte in value.encode("utf-8"))
    out = []
    for char in value:
        if _SAFE.match(char):
            out.append(char)
        else:
            out.extend(f"%{byte:02X}" for byte in char.encode("utf-8"))
    return "".join(out)


def safe_extension(name: str) -> str:
    """The lower-cased file extension of ``name``, or empty when it has none usable."""
    suffix = Path(name).suffix.lower()
    return suffix if _EXTENSION.match(suffix) else ""


def write_atomic(dest: Path, chunks: Iterable[bytes], mtime: float | None) -> int:
    """Write ``dest`` through a temporary file next to it; returns the size.

    The temporary file never survives a failure, and a file left over by a
    crash is removed by the next sync's prune.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.part")
    size = 0
    try:
        with tmp.open("wb") as handle:
            for chunk in chunks:
                handle.write(chunk)
                size += len(chunk)
        if mtime is not None:
            os.utime(tmp, (mtime, mtime))
        tmp.replace(dest)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return size


def write_placeholder(dest: Path, size: int) -> None:
    """A sparse file of ``size`` bytes for a document above ``max_file_bytes``.

    The runner skips it by size without reading it (``skipped_too_large``), as
    it does for any other source; the document is not mistaken for deleted.
    Its mtime is 0, so a real download after a raised limit counts as changed.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.part")
    with tmp.open("wb") as handle:
        handle.truncate(size)
    os.utime(tmp, (0, 0))
    tmp.replace(dest)


def has_files(root: Path) -> bool:
    return root.is_dir() and any(path.is_file() for path in root.rglob("*"))


def prune_cache(root: Path, keep: set[str]) -> int:
    """Remove every file below ``root`` that is not in ``keep``; returns the count."""
    if not root.is_dir():
        return 0
    removed = 0
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_file():
            if path.relative_to(root).as_posix() not in keep:
                path.unlink()
                removed += 1
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    return removed


# ── manifest ─────────────────────────────────────────────────────────────────


def manifest_path(settings: Settings, job: JobConfig) -> Path:
    return Path(settings.state_dir) / f"{job.source.type}-{job.id}.json"


def cache_root(settings: Settings, job: JobConfig) -> Path:
    return Path(settings.cache_dir) / job.source.label


def load_manifest(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        # A damaged manifest only costs a full read; it never blocks the job.
        return {}
    return loaded if isinstance(loaded, dict) else {}


def save_manifest(path: Path, manifest: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.part")
    tmp.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


# ── secrets ──────────────────────────────────────────────────────────────────


def resolve_source_secret(
    source: NativeSource,
    field_name: str,
    environ: Mapping[str, str],
    registry_values: Mapping[str, str] | None = None,
) -> str:
    """The value of one secret field: fetched from the connection registry for
    this run (``registry_values``, see sources.rclone.sync_job), or from the
    environment and the local store."""
    if registry_values and field_name in registry_values:
        return registry_values[field_name]
    ref = source.secret_env_names().get(field_name)
    if ref is None:
        raise SourceError(f"source field '{field_name}' is not set")
    try:
        return resolve_secret(ref, environ)
    except SecretResolutionError as exc:
        raise SourceError(str(exc)) from None


# ── per-document fields for the runner ───────────────────────────────────────


@dataclass
class NativeItems:
    """The payload fields a native source contributes per cached file."""

    fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    # True when the source derives rights: a file without fields (which should
    # not happen) is then readable by nobody instead of by the job-wide rights.
    fail_closed: bool = False
    warnings: list[str] = field(default_factory=list)

    def overlay(self, rel_path: str) -> dict[str, Any]:
        found = self.fields.get(rel_path)
        if found is not None:
            return dict(found)
        if self.fail_closed:
            return {"acl_users": [], "acl_groups": []}
        return {}


def load_items(job: JobConfig, settings: Settings) -> NativeItems:
    """The fields of every cached file of a native source, as the last sync saw them."""
    manifest = load_manifest(manifest_path(settings, job))
    source = job.source
    if isinstance(source, SharepointSource | OnedriveSource):
        from sources.graph import graph_items

        return graph_items(source, manifest)
    if isinstance(source, ImapSource):
        from sources.imap import imap_items

        return imap_items(manifest, job.document_metadata)
    return NativeItems()


def sync_native(
    job: JobConfig,
    settings: Settings,
    environ: Mapping[str, str],
    **kwargs: Any,
) -> SyncResult:
    """Materialise a native source into its cache directory.

    A source that cannot be read fails the sync, and with it the run, before
    anything is scanned; the message names the reason, never a credential.
    """
    started = time.monotonic()
    source = job.source
    try:
        if isinstance(source, SharepointSource | OnedriveSource):
            from sources.graph import sync_graph

            warnings = sync_graph(job, source, settings, environ, **kwargs)
        elif isinstance(source, ImapSource):
            from sources.imap import sync_imap

            warnings = sync_imap(job, source, settings, environ, **kwargs)
        else:
            raise SourceError(f"{source.type} is not a native source")
    except EgressRefusedError as exc:
        return SyncResult(
            ok=False,
            returncode=1,
            stderr_tail=f"{source.type}: {exc}",
            duration_seconds=time.monotonic() - started,
            refused=exc,
        )
    except SourceError as exc:
        return SyncResult(
            ok=False,
            returncode=1,
            stderr_tail=f"{source.type}: {exc}",
            duration_seconds=time.monotonic() - started,
        )
    return SyncResult(
        ok=True,
        returncode=0,
        stderr_tail="\n".join(warnings)[-4000:],
        duration_seconds=time.monotonic() - started,
    )
