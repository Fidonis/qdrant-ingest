"""A Nextcloud stand-in for the permission APIs the rights reader uses."""

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

DAV_PREFIX = "/remote.php/dav/files/"


@dataclass
class FakeNextcloud:
    """Group folders, advanced permissions and shares of one user's files.

    Paths are relative to the user's files, without leading slash.
    """

    user: str = "svc"
    folders: list[dict[str, Any]] = field(default_factory=list)
    # path -> list of (mapping type, mapping id, mask, permissions)
    acl: dict[str, list[tuple[str, str, int, int]]] = field(default_factory=dict)
    can_manage: bool = True
    # dicts with path (leading slash), share_type, share_with, permissions
    shares: list[dict[str, Any]] = field(default_factory=list)
    requests: list[tuple[str, str]] = field(default_factory=list)
    fail_folders: int | None = None

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        self.requests.append((request.method, path))
        if request.method == "GET" and path.endswith("/apps/groupfolders/folders"):
            if self.fail_folders is not None:
                return httpx.Response(self.fail_folders)
            data = {str(index + 1): folder for index, folder in enumerate(self.folders)}
            return httpx.Response(200, json={"ocs": {"meta": {}, "data": data}})
        if request.method == "GET" and path.endswith("/files_sharing/api/v1/shares"):
            wanted = request.url.params["path"].rstrip("/") or "/"
            subfiles = request.url.params.get("subfiles") == "true"
            found = [
                share
                for share in self.shares
                if (share["path"].rsplit("/", 1)[0] or "/") == wanted
                or (not subfiles and share["path"] == wanted)
            ]
            if subfiles:
                found = [s for s in found if s["path"] != wanted]
            return httpx.Response(200, content=json.dumps({"ocs": {"data": found}}))
        if request.method == "PROPFIND" and DAV_PREFIX in path:
            rel = path.split(f"{DAV_PREFIX}{self.user}", 1)[1].strip("/")
            items = [rel]
            if request.headers.get("Depth") == "1":
                items += [
                    known
                    for known in self.acl
                    if known != rel and (known.rsplit("/", 1)[0] if "/" in known else "") == rel
                ]
            return httpx.Response(207, content=self._multistatus(items))
        return httpx.Response(405)

    def _in_acl_folder(self, rel: str) -> bool:
        for folder in self.folders:
            mount = folder["mount_point"]
            if folder.get("acl") and (rel == mount or rel.startswith(mount + "/")):
                return True
        return False

    def _multistatus(self, items: list[str]) -> bytes:
        responses = []
        for rel in items:
            entries = "".join(
                "<nc:acl>"
                f"<nc:acl-mapping-type>{kind}</nc:acl-mapping-type>"
                f"<nc:acl-mapping-id>{ident}</nc:acl-mapping-id>"
                f"<nc:acl-mask>{mask}</nc:acl-mask>"
                f"<nc:acl-permissions>{perms}</nc:acl-permissions>"
                "</nc:acl>"
                for kind, ident, mask, perms in self.acl.get(rel, [])
            )
            enabled = "1" if self._in_acl_folder(rel) else "0"
            manage = "1" if self.can_manage else "0"
            href = quote(f"{DAV_PREFIX}{self.user}/{rel}")
            responses.append(
                f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
                f"<nc:acl-list>{entries}</nc:acl-list>"
                f"<nc:acl-enabled>{enabled}</nc:acl-enabled>"
                f"<nc:acl-can-manage>{manage}</nc:acl-can-manage>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
            )
        return (
            '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
            'xmlns:nc="http://nextcloud.org/ns">' + "".join(responses) + "</d:multistatus>"
        ).encode()

    def methods(self) -> set[str]:
        return {method for method, _path in self.requests}


def host_of(url: str) -> str:
    return urlsplit(url).netloc
