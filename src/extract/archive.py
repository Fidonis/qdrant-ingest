"""Reading ZIP archives member by member (job option ``expand_archives``).

An archive is input from outside, so nothing in it is trusted:

- the size of the member list and the unpacked total are checked before the
  first member is read, against the limits of the service;
- a member is written under a name of our own, never under its name in the
  archive, so no path in the archive reaches the file system;
- links, encrypted members and names that point outside the archive are left
  out and reported;
- one member is on disk at a time.

A limit that is exceeded refuses the whole archive (ArchiveError): indexing the
first part of it would look complete without being so.
"""

import re
import shutil
import stat
import struct
import unicodedata
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

ARCHIVE_MEDIA_TYPE = "application/zip"

_EOCD = struct.Struct("<4s4H2LH")
_EOCD64_LOCATOR = struct.Struct("<4sLQL")
_EOCD64 = struct.Struct("<4sQ2H2L4Q")
# A directory entry is 46 bytes plus its name and extra fields; this is what an
# entry may take on average before the list counts as padded.
_MAX_ENTRY_BYTES = 1024
# Below this unpacked size a high compression ratio is harmless.
_RATIO_FLOOR = 50 * 1024 * 1024
_COPY_BLOCK = 1 << 20
_MAX_NAME = 500
_SAFE_SUFFIX_RE = re.compile(r"^\.[a-z0-9]{1,12}$")
_UTF8_FLAG = 0x800
_ENCRYPTED_FLAG = 0x1

# Written by operating systems and office programs, never content.
_CLUTTER_DIRS = frozenset({"__MACOSX"})
_CLUTTER_FILES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


class ArchiveError(Exception):
    """The archive as a whole cannot be read, or exceeds a limit."""


@dataclass(frozen=True)
class ArchiveLimits:
    max_entries: int
    max_total_bytes: int
    max_ratio: int
    max_member_bytes: int


@dataclass(frozen=True)
class ArchiveMember:
    """One file of an archive; ``path`` is None when it was left out for ``reason``."""

    name: str
    path: Path | None
    size: int
    reason: str | None = None


def is_archive(rel_path: str) -> bool:
    """Whether ``expand_archives`` applies to a file, by its extension."""
    return PurePosixPath(rel_path).suffix.lower() == ".zip"


def _check_directory(path: Path, limits: ArchiveLimits) -> None:
    """Refuse an oversized member list before zipfile loads it into memory."""
    size = path.stat().st_size
    with path.open("rb") as handle:
        tail_size = min(size, _EOCD.size + 0xFFFF)
        handle.seek(size - tail_size)
        tail = handle.read(tail_size)
        at = tail.rfind(b"PK\x05\x06")
        if at < 0 or len(tail) - at < _EOCD.size:
            raise ArchiveError("not a readable zip archive")
        fields = _EOCD.unpack_from(tail, at)
        entries, directory = fields[4], fields[5]
        locator_at = size - tail_size + at - _EOCD64_LOCATOR.size
        if locator_at >= _EOCD64.size:
            handle.seek(locator_at)
            if handle.read(4) == b"PK\x06\x07":
                # Python reads the zip64 record right in front of its locator.
                handle.seek(locator_at - _EOCD64.size)
                record = handle.read(_EOCD64.size)
                if record[:4] == b"PK\x06\x06":
                    wide = _EOCD64.unpack(record)
                    entries, directory = wide[7], wide[8]
    if entries > limits.max_entries:
        raise ArchiveError(f"the archive lists {entries} entries, at most {limits.max_entries}")
    if directory > (limits.max_entries + 1) * _MAX_ENTRY_BYTES:
        raise ArchiveError("the member list of the archive is too large")


def _decoded_name(info: zipfile.ZipInfo) -> str:
    """The member's name; some programs write UTF-8 without saying so."""
    if info.flag_bits & _UTF8_FLAG:
        return info.filename
    try:
        return info.filename.encode("cp437").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return info.filename


def _safe_name(raw: str) -> str | None:
    """The name as a plain relative path, or None when it is none."""
    name = unicodedata.normalize("NFC", raw.replace("\\", "/"))
    if not name or len(name) > _MAX_NAME or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return None
    if any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in name):
        return None
    if any(part in ("", ".", "..") for part in name.split("/")):
        return None
    return name


def _is_clutter(name: str) -> bool:
    parts = name.split("/")
    last = parts[-1]
    return (
        bool(_CLUTTER_DIRS.intersection(parts[:-1]))
        or last.lower() in _CLUTTER_FILES
        or last.startswith(("~$", "._"))
    )


def _is_link(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


def _printable(raw: str) -> str:
    """A name for the run log: no control characters, bounded."""
    return "".join(char if char.isprintable() else "?" for char in raw)[:120]


def _copy(archive: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path, limit: int) -> int:
    """Unpack one member, counting what really comes out."""
    written = 0
    with archive.open(info) as source, target.open("wb") as sink:
        while block := source.read(_COPY_BLOCK):
            written += len(block)
            if written > limit:
                raise ArchiveError(f"'{_printable(info.filename)}' unpacks to more than it states")
            sink.write(block)
    return written


def read_members(path: Path, workdir: Path, limits: ArchiveLimits) -> Iterator[ArchiveMember]:
    """The files of a ZIP archive, each unpacked to ``workdir`` while it is the
    current one and removed when the next is asked for.

    Raises ArchiveError when the archive cannot be read or exceeds a limit.
    """
    _check_directory(path, limits)
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError) as exc:
        raise ArchiveError(f"not a readable zip archive: {exc}") from exc
    shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True)
    try:
        with archive:
            infos = [info for info in archive.infolist() if not info.is_dir()]
            if len(infos) > limits.max_entries:
                raise ArchiveError(
                    f"the archive holds {len(infos)} files, at most {limits.max_entries}"
                )
            total = sum(info.file_size for info in infos)
            if total > limits.max_total_bytes:
                raise ArchiveError(
                    f"the archive unpacks to {total} bytes, at most {limits.max_total_bytes}"
                )
            packed = max(1, path.stat().st_size)
            if total > _RATIO_FLOOR and total / packed > limits.max_ratio:
                raise ArchiveError(
                    f"the archive unpacks to {total // packed} times its size, "
                    f"at most {limits.max_ratio}"
                )
            seen: set[str] = set()
            for number, info in enumerate(infos):
                raw = _decoded_name(info)
                name = _safe_name(raw)
                if name is None:
                    yield ArchiveMember(_printable(raw), None, 0, "its name is no plain path")
                    continue
                if _is_clutter(name):
                    continue
                reason = None
                if name in seen:
                    reason = "the archive holds the name twice"
                elif _is_link(info):
                    reason = "it is a link"
                elif info.flag_bits & _ENCRYPTED_FLAG:
                    reason = "it is encrypted"
                elif info.file_size > limits.max_member_bytes:
                    reason = f"it is larger than {limits.max_member_bytes} bytes"
                seen.add(name)
                if reason is not None:
                    yield ArchiveMember(name, None, info.file_size, reason)
                    continue
                suffix = PurePosixPath(name).suffix.lower()
                target = workdir / f"{number}{suffix if _SAFE_SUFFIX_RE.match(suffix) else ''}"
                try:
                    size = _copy(archive, info, target, info.file_size)
                except (
                    zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError,
                ) as exc:
                    target.unlink(missing_ok=True)
                    yield ArchiveMember(
                        name, None, info.file_size, f"it is damaged or not supported: {exc}"
                    )
                    continue
                yield ArchiveMember(name, target, size)
                target.unlink(missing_ok=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
