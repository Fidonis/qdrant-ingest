"""Read the permissions of a Nextcloud folder tree, read-only.

Three sources, all read with the source's own credentials:

- The group folders and the groups they grant (``GET
  /index.php/apps/groupfolders/folders``). Nextcloud answers it in full only to
  an administrator or a delegated group folder administrator; for anyone else
  it drops the groups, which is reported as an error instead of guessed.
- The advanced permissions of group folders, as the WebDAV property
  ``nc:acl-list`` (``PROPFIND``). Nextcloud returns every rule only to a user
  who may manage them (``nc:acl-can-manage``); for anyone else it returns the
  user's own rules, which would miss the denials of others, so such a folder
  is made readable by nobody.
- The user and group shares on the root, the folders above it and every
  folder below it (``GET /ocs/v2.php/apps/files_sharing/api/v1/shares`` with
  ``reshares=true``, and ``subfiles=true`` for the items of a folder).

Only GET and PROPFIND are ever sent.
"""

import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

from catalog.connect import (
    CORRELATION_ID,
    CredentialRegistry,
    resolve_source_secrets,
    source_host,
)
from catalog.schema import JobConfig, WebdavSource, nextcloud_location
from rights.model import AclEntry, DerivedRights, Grant, GroupFolder, Share, derive_rights

_DAV = "{DAV:}"
_NC = "{http://nextcloud.org/ns}"
_READ_ONLY_METHODS = frozenset({"GET", "PROPFIND"})

_PROPFIND_ACL = (
    '<?xml version="1.0"?>'
    '<d:propfind xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns"><d:prop>'
    "<nc:acl-list/><nc:acl-enabled/><nc:acl-can-manage/>"
    "</d:prop></d:propfind>"
)


class RightsError(Exception):
    """The rights could not be read; the run fails instead of guessing."""


class NextcloudReader:
    """A read-only client for the permission APIs of one Nextcloud user."""

    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        *,
        login: str | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        # ``user`` is the user id in the WebDAV path, ``login`` the name to log in
        # with; they differ when the account logs in with an e-mail address.
        self._base = base_url.rstrip("/")
        self._user = user
        # Compared with decoded hrefs, so kept decoded and in composed form.
        self._dav_root = unicodedata.normalize(
            "NFC", f"{unquote(urlsplit(self._base).path)}/remote.php/dav/files/{user}"
        )
        self._client = httpx.Client(
            auth=(login or user, password),
            timeout=timeout,
            transport=transport,
            headers={"OCS-APIRequest": "true", "Accept": "application/json"},
        )

    def close(self) -> None:
        self._client.close()

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        if method not in _READ_ONLY_METHODS:  # pragma: no cover - guarded by construction
            raise RightsError(f"refusing to send {method}: the rights reader only reads")
        try:
            response = self._client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise RightsError(f"Nextcloud is not reachable: {type(exc).__name__}") from None
        if response.status_code not in (200, 207):
            where = urlsplit(url).path
            raise RightsError(f"Nextcloud answered {method} {where} with {response.status_code}")
        return response

    def _ocs_data(self, url: str, params: Mapping[str, str]) -> Any:
        response = self._request("GET", url, params={**params, "format": "json"})
        try:
            return response.json()["ocs"]["data"]
        except (ValueError, KeyError, TypeError):
            raise RightsError(f"unexpected answer from {urlsplit(url).path}") from None

    # ── group folders ────────────────────────────────────────────────────────

    def group_folders(self) -> list[GroupFolder]:
        data = self._ocs_data(f"{self._base}/index.php/apps/groupfolders/folders", {})
        entries = data.values() if isinstance(data, dict) else data
        if not isinstance(entries, Iterable):
            raise RightsError("unexpected group folder list")
        return [self._folder(entry) for entry in entries]

    @staticmethod
    def _folder(entry: Any) -> GroupFolder:
        if not isinstance(entry, dict) or "mount_point" not in entry:
            raise RightsError("unexpected group folder entry")
        groups: dict[str, int] = {}
        circles: list[str] = []
        details = entry.get("group_details")
        if isinstance(details, dict):
            for name, info in details.items():
                if isinstance(info, dict) and info.get("type") == "circle":
                    circles.append(str(name))
                elif isinstance(info, dict):
                    groups[str(name)] = int(info.get("permissions", 0))
        elif isinstance(entry.get("groups"), dict):
            groups = {str(name): int(perms) for name, perms in entry["groups"].items()}
        else:
            raise RightsError(
                f"group folder '{entry['mount_point']}' is listed without its groups; the "
                "service user needs group folder administration rights"
            )
        return GroupFolder(
            mount_point=str(entry["mount_point"]),
            groups=groups,
            acl=bool(entry.get("acl", False)),
            acl_default_no_permission=bool(entry.get("acl_default_no_permission", False)),
            circles=tuple(sorted(circles)),
        )

    # ── advanced permissions ─────────────────────────────────────────────────

    def acl_rules(self, path: str, depth: str) -> tuple[dict[str, list[AclEntry]], bool]:
        """Rules of ``path`` (and its items with depth 1), and whether all were readable."""
        url = f"{self._base}/remote.php/dav/files/{quote(self._user)}/{quote(path)}"
        response = self._request(
            "PROPFIND",
            url,
            content=_PROPFIND_ACL,
            headers={"Depth": depth, "Content-Type": "application/xml"},
        )
        try:
            tree = ET.fromstring(response.content)
        except ET.ParseError:
            raise RightsError("unexpected PROPFIND answer") from None
        rules: dict[str, list[AclEntry]] = {}
        manageable = True
        for item in tree.iter(f"{_DAV}response"):
            href = unicodedata.normalize(
                "NFC", unquote(urlsplit(item.findtext(f"{_DAV}href", default="")).path)
            )
            if href.rstrip("/") != self._dav_root and not href.startswith(self._dav_root + "/"):
                # A rule that cannot be placed must not be dropped silently.
                raise RightsError(f"PROPFIND answered for a path outside the user's files: {href}")
            rel = href[len(self._dav_root) :].strip("/")
            enabled = can_manage = False
            entries: list[AclEntry] = []
            for propstat in item.iter(f"{_DAV}propstat"):
                if "200" not in propstat.findtext(f"{_DAV}status", default=""):
                    continue
                prop = propstat.find(f"{_DAV}prop")
                if prop is None:
                    continue
                enabled = enabled or prop.findtext(f"{_NC}acl-enabled", "") in ("1", "true")
                can_manage = can_manage or prop.findtext(f"{_NC}acl-can-manage", "") in (
                    "1",
                    "true",
                )
                acl_list = prop.find(f"{_NC}acl-list")
                for acl in acl_list.iter(f"{_NC}acl") if acl_list is not None else ():
                    entries.append(
                        AclEntry(
                            mapping_type=acl.findtext(f"{_NC}acl-mapping-type", ""),
                            mapping_id=acl.findtext(f"{_NC}acl-mapping-id", ""),
                            mask=int(acl.findtext(f"{_NC}acl-mask", "0") or 0),
                            permissions=int(acl.findtext(f"{_NC}acl-permissions", "0") or 0),
                        )
                    )
            if enabled and not can_manage:
                manageable = False
            if entries:
                rules[rel] = entries
        return rules, manageable

    # ── shares ───────────────────────────────────────────────────────────────

    def shares(self, path: str, *, subfiles: bool) -> list[Share]:
        params = {"path": "/" + path, "reshares": "true"}
        if subfiles:
            params["subfiles"] = "true"
        data = self._ocs_data(
            f"{self._base}/ocs/v2.php/apps/files_sharing/api/v1/shares", params
        )
        if not isinstance(data, list):
            raise RightsError("unexpected share list")
        found = []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            found.append(
                Share(
                    path=str(entry.get("path", "")),
                    share_type=int(entry.get("share_type", -1)),
                    share_with=str(entry.get("share_with") or ""),
                    permissions=int(entry.get("permissions", 0)),
                )
            )
        return found


def _ancestors(path: str) -> list[str]:
    """Every folder above ``path``, from the top, without the user's root itself."""
    parts = path.split("/") if path else []
    return ["/".join(parts[:index]) for index in range(1, len(parts))]


def read_nextcloud_rights(
    reader: NextcloudReader,
    *,
    root: str,
    folders_below_root: Sequence[str],
    group_map: Mapping[str, str],
    base: Grant,
) -> DerivedRights:
    """Read everything the derivation needs for one job and derive its rights.

    ``folders_below_root`` are the folders of the synced tree, relative to the
    root; the root itself is always read.
    """
    folders = reader.group_folders()
    scope = [root] + [f"{root}/{rel}" if root else rel for rel in folders_below_root if rel]
    above = _ancestors(root)

    acl_rules: dict[str, list[AclEntry]] = {}
    unreadable: set[str] = set()
    for folder in folders:
        mount = folder.mount_point.strip("/")
        if not folder.acl:
            continue
        inside = [path for path in scope if path == mount or path.startswith(mount + "/")]
        holding_root = root == mount or root.startswith(mount + "/")
        if not inside and not holding_root:
            continue
        # The folder's own levels above the root, then every folder of the tree.
        levels = [mount] + [p for p in above if p.startswith(mount + "/")] if holding_root else []
        for level in levels:
            found, ok = reader.acl_rules(level, "0")
            acl_rules.update(found)
            if not ok:
                unreadable.add(mount)
        for path in inside:
            found, ok = reader.acl_rules(path, "1")
            acl_rules.update(found)
            if not ok:
                unreadable.add(mount)
    folders = [
        GroupFolder(
            mount_point=folder.mount_point,
            groups=folder.groups,
            acl=folder.acl,
            acl_default_no_permission=folder.acl_default_no_permission,
            circles=folder.circles,
            acl_readable=folder.mount_point.strip("/") not in unreadable,
        )
        for folder in folders
    ]

    shares: list[Share] = []
    for path in [*above, root]:
        if path:
            shares += reader.shares(path, subfiles=False)
    for path in scope:
        shares += reader.shares(path, subfiles=True)

    return derive_rights(
        root=root,
        folders=folders,
        acl_rules=acl_rules,
        shares=shares,
        group_map=group_map,
        base=base,
    )


def derive_job_rights(
    job: JobConfig,
    rel_paths: Iterable[str],
    *,
    environ: Mapping[str, str],
    registry: CredentialRegistry | None = None,
    transport: httpx.BaseTransport | None = None,
) -> DerivedRights:
    """The rights of a job whose source has a Nextcloud rights provider.

    ``rel_paths`` are the scanned files; their folders are the ones read.
    """
    source = job.source
    config = job.rights_provider
    if not isinstance(source, WebdavSource) or config is None:
        raise RightsError("the job has no Nextcloud rights provider")
    base_url, user, root = nextcloud_location(source.url, source.user, source.path)
    secrets = resolve_source_secrets(
        source.secret_env_names(),
        environ,
        registry,
        correlation_id=CORRELATION_ID.get() or job.id,
        host=source_host(source),
    )
    password = secrets.values.get("password", "")
    login = source.user or secrets.username or user
    folders = sorted({rel.rsplit("/", 1)[0] for rel in rel_paths if "/" in rel})
    # Every folder level, not only those holding files directly.
    every = sorted(
        {"/".join(f.split("/")[: i + 1]) for f in folders for i in range(f.count("/") + 1)}
    )
    reader = NextcloudReader(
        base_url,
        user,
        password,
        login=login,
        timeout=config.timeout_seconds,
        transport=transport,
    )
    try:
        return read_nextcloud_rights(
            reader,
            root=root,
            folders_below_root=every,
            group_map=config.group_map,
            base=Grant.of(job.target.acl_users, job.target.acl_groups),
        )
    finally:
        reader.close()
