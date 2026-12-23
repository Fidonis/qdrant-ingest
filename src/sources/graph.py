"""SharePoint document libraries and OneDrive folders through Microsoft Graph.

Read-only by construction: the client sends GET to Graph and nothing else; the
only POST is the token request to the identity platform. The app registration
authenticates with a certificate (a signed client assertion), never with a
client secret, and needs application permissions only to read.

Stable documents across rename and move
    A file is cached under its driveItem id (``<id><extension>``), not under its
    name, so the payload ``source`` and the point ids stay the same when the
    file is renamed or moved. The file is downloaded again only when its
    ``cTag`` (the tag of its content, which a rename does not change) moves.
    The current name and path are written as ``item_name``/``item_path`` and
    rewritten in place, without re-embedding, when they change.

Incremental
    Each run continues the drive's delta query from the link the last run
    saved. Business drives answer delta only for the drive root and leave the
    path out of its items, so the folder tree is rebuilt from the parent ids
    kept in the manifest and a ``folder`` is applied here. A delta link the
    service no longer accepts (HTTP 410) starts a full enumeration.

Rights
    With ``rights.provider: graph`` the permissions of every cached file are
    read and mapped (see :mod:`sources.graph_rights`). They are read again for
    files the delta query reports as changed and for all files every
    ``refresh_hours``. With ``track_sharing_changes`` the delta query reports
    sharing changes as well; Microsoft documents that this needs
    Sites.FullControl.All, so it is off by default.
"""

import base64
import json
import re
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from catalog.schema import JobConfig, OnedriveSource, SharepointSource
from config import Settings
from sources.filters import path_matches
from sources.graph_rights import map_rights, parse_permissions
from sources.native import (
    NativeItems,
    SourceError,
    cache_root,
    encode_segment,
    has_files,
    load_manifest,
    manifest_path,
    prune_cache,
    resolve_source_secret,
    safe_extension,
    save_manifest,
    write_atomic,
    write_placeholder,
)

GraphSource = SharepointSource | OnedriveSource

_READ_ONLY_METHODS = frozenset({"GET"})
_RETRY_STATUSES = frozenset({429, 503, 504})
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_DELTA_PREFER = "deltashowremovedasdeleted, deltatraversepermissiongaps"
# Reports permission changes too; documented to need Sites.FullControl.All.
_DELTA_PREFER_SHARING = _DELTA_PREFER + ", deltashowsharingchanges"
_KEY_BLOCK = re.compile(
    r"-----BEGIN ((?:RSA |ENCRYPTED )?PRIVATE KEY)-----.+?-----END \1-----", re.DOTALL
)
_CERT_BLOCK = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL)


class ResyncRequiredError(SourceError):
    """The saved delta link is no longer valid; the drive must be read in full."""


# ── authentication ───────────────────────────────────────────────────────────


def load_certificate(pem: str) -> tuple[RSAPrivateKey, str]:
    """The private key and the base64url SHA-1 thumbprint of the certificate.

    The secret holds both PEM blocks, key and certificate, in either order.
    """
    key_block = _KEY_BLOCK.search(pem)
    cert_block = _CERT_BLOCK.search(pem)
    if key_block is None or cert_block is None:
        raise SourceError(
            "the certificate secret must hold the private key and the certificate as PEM"
        )
    try:
        key = serialization.load_pem_private_key(key_block.group(0).encode(), password=None)
        cert = x509.load_pem_x509_certificate(cert_block.group(0).encode())
    except (TypeError, ValueError):
        raise SourceError(
            "the certificate secret cannot be read; the private key must not be encrypted"
        ) from None
    if not isinstance(key, RSAPrivateKey):
        raise SourceError("the certificate must have an RSA key")
    thumbprint = base64.urlsafe_b64encode(cert.fingerprint(hashes.SHA1())).rstrip(b"=")
    return key, thumbprint.decode("ascii")


def client_assertion(
    key: RSAPrivateKey, thumbprint: str, client_id: str, token_url: str, now: float
) -> str:
    """The signed JWT the identity platform accepts instead of a client secret."""
    claims = {
        "aud": token_url,
        "iss": client_id,
        "sub": client_id,
        "jti": str(uuid.uuid4()),
        "nbf": int(now),
        "iat": int(now),
        "exp": int(now) + 600,
    }
    return jwt.encode(claims, key, algorithm="RS256", headers={"x5t": thumbprint})


def _retry_after(response: httpx.Response, attempt: int) -> float:
    value = response.headers.get("Retry-After", "")
    try:
        return min(max(float(value), 0.0), 120.0)
    except ValueError:
        return float(min(2**attempt, 60))


def _error_code(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return str(error.get("code") or "")
        if isinstance(error, str):
            codes = body.get("error_codes")
            return f"{error} {codes}" if codes else error
    return ""


class GraphClient:
    """A read-only Microsoft Graph client for one app registration."""

    def __init__(
        self,
        source: GraphSource,
        certificate_pem: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        max_retries: int = 5,
    ) -> None:
        self._key, self._thumbprint = load_certificate(certificate_pem)
        self._client_id = source.client_id
        self._api = f"{source.graph_url}/v1.0"
        self._scope = f"{source.graph_url}/.default"
        self._token_url = (
            f"{source.login_url}/{quote(source.tenant_id, safe='')}/oauth2/v2.0/token"
        )
        self._http = httpx.Client(
            timeout=source.timeout_seconds, transport=transport, follow_redirects=False
        )
        self._sleep = sleep
        self._clock = clock
        self._max_retries = max_retries
        self._token: str | None = None
        self._token_expires = 0.0

    def close(self) -> None:
        self._http.close()

    # ── token ────────────────────────────────────────────────────────────────

    def _access_token(self) -> str:
        now = self._clock()
        if self._token is not None and now < self._token_expires - 60:
            return self._token
        assertion = client_assertion(
            self._key, self._thumbprint, self._client_id, self._token_url, now
        )
        try:
            response = self._http.post(
                self._token_url,
                data={
                    "client_id": self._client_id,
                    "scope": self._scope,
                    "grant_type": "client_credentials",
                    "client_assertion_type": (
                        "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
                    ),
                    "client_assertion": assertion,
                },
            )
        except httpx.HTTPError as exc:
            raise SourceError(
                f"the identity platform is not reachable: {type(exc).__name__}"
            ) from None
        if response.status_code != 200:
            raise SourceError(
                f"token request refused: HTTP {response.status_code} {_error_code(response)}"
            )
        body = response.json()
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise SourceError("token response carries no access token")
        self._token = token
        self._token_expires = now + float(body.get("expires_in", 3600))
        return token

    # ── requests ─────────────────────────────────────────────────────────────

    def _absolute(self, url: str) -> str:
        if url.startswith("/"):
            return self._api + url
        # Paging and delta links are absolute; the token never leaves Graph.
        if not url.startswith(self._api + "/"):
            raise SourceError("refusing to follow a link outside Microsoft Graph")
        return url

    def get(self, url: str, headers: Mapping[str, str] | None = None) -> httpx.Response:
        """GET with the bearer token; retries throttling and one expired token."""
        target = self._absolute(url)
        refreshed = False
        attempt = 0
        while True:
            request_headers = {"Authorization": f"Bearer {self._access_token()}"}
            request_headers.update(headers or {})
            response = self._send("GET", target, request_headers)
            if response.status_code in _RETRY_STATUSES and attempt < self._max_retries:
                self._sleep(_retry_after(response, attempt))
                attempt += 1
                continue
            if response.status_code == 401 and not refreshed:
                self._token = None
                refreshed = True
                continue
            return response

    def _send(self, method: str, url: str, headers: Mapping[str, str]) -> httpx.Response:
        if method not in _READ_ONLY_METHODS:
            raise SourceError(f"refusing to send {method}: the source is read-only")
        try:
            return self._http.request(method, url, headers=dict(headers))
        except httpx.HTTPError as exc:
            raise SourceError(f"Microsoft Graph is not reachable: {type(exc).__name__}") from None

    def get_json(self, url: str, headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        response = self.get(url, headers)
        if response.status_code == 410:
            raise ResyncRequiredError("the delta link expired")
        if response.status_code >= 400:
            path = url.split("?", 1)[0].removeprefix(self._api)
            raise SourceError(
                f"GET {path} failed: HTTP {response.status_code} {_error_code(response)}".rstrip()
            )
        body = response.json()
        if not isinstance(body, dict):
            raise SourceError("Microsoft Graph answered with an unexpected body")
        return body

    def pages(
        self, url: str, headers: Mapping[str, str] | None = None
    ) -> Iterator[dict[str, Any]]:
        """Every page of a collection, following ``@odata.nextLink``."""
        next_url: str | None = url
        while next_url:
            page = self.get_json(next_url, headers)
            yield page
            link = page.get("@odata.nextLink")
            next_url = link if isinstance(link, str) else None

    def values(self, url: str) -> Iterator[dict[str, Any]]:
        for page in self.pages(url):
            for value in page.get("value") or []:
                if isinstance(value, dict):
                    yield value

    def download(self, url: str, dest: Path, mtime: float | None) -> int:
        """Download a file's content into ``dest``.

        Graph answers ``/content`` with a redirect to a pre-authenticated URL;
        that URL is fetched without the bearer token.
        """
        response = self.get(url)
        if response.status_code in _REDIRECTS:
            location = response.headers.get("Location", "")
            if not location.startswith("https://"):
                raise SourceError("download redirect is not an https URL")
            try:
                with self._http.stream("GET", location) as content:
                    if content.status_code != 200:
                        raise SourceError(f"download failed: HTTP {content.status_code}")
                    return write_atomic(dest, content.iter_bytes(), mtime)
            except httpx.HTTPError as exc:
                raise SourceError(f"download failed: {type(exc).__name__}") from None
        if response.status_code == 200:
            return write_atomic(dest, [response.content], mtime)
        raise SourceError(f"download failed: HTTP {response.status_code} {_error_code(response)}")


# ── drive resolution ─────────────────────────────────────────────────────────


def _drive_key(source: GraphSource) -> str:
    if isinstance(source, SharepointSource):
        parts = ["sharepoint", source.site, source.library, source.drive_id]
    else:
        parts = ["onedrive", source.user]
    return json.dumps([source.tenant_id, *parts])


def resolve_drive(client: GraphClient, source: GraphSource) -> str:
    if isinstance(source, OnedriveSource):
        drive = client.get_json(f"/users/{quote(source.user, safe='@')}/drive")
        return str(drive["id"])
    if source.drive_id:
        return source.drive_id
    site = client.get_json(f"/sites/{quote(source.site, safe=':/')}")
    site_id = quote(str(site["id"]), safe=",")
    if not source.library:
        return str(client.get_json(f"/sites/{site_id}/drive")["id"])
    names = []
    for drive in client.values(f"/sites/{site_id}/drives"):
        name = str(drive.get("name", ""))
        names.append(name)
        if name.casefold() == source.library.casefold():
            return str(drive["id"])
    raise SourceError(
        f"site has no document library '{source.library}'; it has: " + ", ".join(sorted(names))
    )


# ── delta ────────────────────────────────────────────────────────────────────


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class _Delta:
    """Applies delta pages to the manifest's item map."""

    def __init__(self, manifest: dict[str, Any]) -> None:
        self.manifest = manifest
        self.items: dict[str, dict[str, Any]] = manifest.setdefault("items", {})
        self.changed: set[str] = set()
        self.shared: set[str] = set()
        self.moved: set[str] = set()

    def apply(self, item: Mapping[str, Any]) -> None:
        item_id = item.get("id")
        if not isinstance(item_id, str):
            return
        self.changed.add(item_id)
        if str(item.get("@microsoft.graph.sharedChanged", "")).lower() == "true":
            self.shared.add(item_id)
        if "deleted" in item:
            self.items.pop(item_id, None)
            return
        if "root" in item:
            self.manifest["root_id"] = item_id
            return
        entry = self.items.setdefault(item_id, {})
        if isinstance(item.get("name"), str):
            entry["name"] = unicodedata.normalize("NFC", item["name"])
        parent = item.get("parentReference")
        if isinstance(parent, Mapping) and isinstance(parent.get("id"), str):
            if entry.get("parent", parent["id"]) != parent["id"]:
                self.moved.add(item_id)
            entry["parent"] = parent["id"]
        if "folder" in item:
            entry["kind"] = "folder"
        elif "file" in item:
            entry["kind"] = "file"
        elif "kind" not in entry:
            entry["kind"] = "other"  # packages such as notebooks, never downloaded
        for key, field_name in (("cTag", "ctag"), ("webUrl", "web_url"), ("size", "size")):
            if key in item:
                entry[field_name] = item[key]
        mtime = _timestamp(item.get("lastModifiedDateTime"))
        if mtime is not None:
            entry["mtime"] = mtime


def _read_delta(
    client: GraphClient, manifest: dict[str, Any], drive_id: str, *, sharing: bool
) -> _Delta:
    root_delta = f"/drives/{quote(drive_id, safe='!')}/root/delta"
    headers = {"Prefer": _DELTA_PREFER_SHARING if sharing else _DELTA_PREFER}
    for attempt in range(2):
        delta = _Delta(manifest)
        url = manifest.get("delta_link") or root_delta
        try:
            for page in client.pages(url, headers):
                for item in page.get("value") or []:
                    if isinstance(item, Mapping):
                        delta.apply(item)
                link = page.get("@odata.deltaLink")
                if isinstance(link, str):
                    manifest["delta_link"] = link
            return delta
        except ResyncRequiredError:
            if attempt:
                raise
            # Start over: every item the full enumeration does not list is gone.
            manifest["delta_link"] = None
            manifest["items"] = {}
            manifest["root_id"] = None
    raise SourceError("delta query did not complete")  # pragma: no cover


def _paths(manifest: Mapping[str, Any]) -> dict[str, str]:
    """Drive path of every item whose parent chain reaches the root."""
    items: Mapping[str, Mapping[str, Any]] = manifest.get("items", {})
    root_id = manifest.get("root_id")
    resolved: dict[str, str | None] = {}

    def path_of(item_id: str, depth: int = 0) -> str | None:
        if item_id == root_id:
            return ""
        if item_id in resolved:
            return resolved[item_id]
        entry = items.get(item_id)
        if entry is None or depth > 256 or "name" not in entry:
            return None
        parent = path_of(str(entry.get("parent", "")), depth + 1)
        result: str | None = None
        if parent is not None:
            result = f"{parent}/{entry['name']}" if parent else str(entry["name"])
        resolved[item_id] = result
        return result

    out: dict[str, str] = {}
    for item_id in items:
        path = path_of(item_id)
        if path is not None:
            out[item_id] = path
    return out


def _is_below(item_id: str, ancestors: set[str], items: Mapping[str, Mapping[str, Any]]) -> bool:
    current: str | None = item_id
    for _ in range(257):
        if current is None:
            return False
        if current in ancestors:
            return True
        entry = items.get(current)
        current = str(entry["parent"]) if entry and "parent" in entry else None
    return False


# ── sync ─────────────────────────────────────────────────────────────────────


def sync_graph(
    job: JobConfig,
    source: GraphSource,
    settings: Settings,
    environ: Mapping[str, str],
    *,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    registry_values: Mapping[str, str] | None = None,
) -> list[str]:
    """Bring the job's cache directory up to date with the drive; returns warnings."""
    certificate = resolve_source_secret(source, "certificate", environ, registry_values)
    client = GraphClient(source, certificate, transport=transport, sleep=sleep, clock=clock)
    try:
        return _sync(client, job, source, settings, clock)
    finally:
        client.close()


def _sync(
    client: GraphClient,
    job: JobConfig,
    source: GraphSource,
    settings: Settings,
    clock: Callable[[], float],
) -> list[str]:
    warnings: list[str] = []
    path = manifest_path(settings, job)
    root = cache_root(settings, job)
    manifest = load_manifest(path)
    key = _drive_key(source)
    if manifest.get("drive_key") != key:
        manifest = {"drive_key": key}
    if manifest.get("files") and not has_files(root):
        warnings.append("the cache is empty; reading the whole drive again")
        manifest = {"drive_key": key, "drive_id": manifest.get("drive_id")}
    drive_id = manifest.get("drive_id") or resolve_drive(client, source)
    manifest["drive_id"] = drive_id

    sharing = source.rights is not None and source.rights.track_sharing_changes
    delta = _read_delta(client, manifest, drive_id, sharing=sharing)
    items: dict[str, dict[str, Any]] = manifest["items"]
    paths = _paths(manifest)

    folder = source.folder
    wanted: dict[str, tuple[str, str]] = {}  # item id -> (cache rel_path, drive path)
    for item_id, drive_path in paths.items():
        entry = items[item_id]
        if entry.get("kind") != "file":
            continue
        if folder:
            if not drive_path.startswith(folder + "/"):
                continue
            relative = drive_path[len(folder) + 1 :]
        else:
            relative = drive_path
        if not path_matches(job.filters, relative):
            continue
        rel = encode_segment(item_id) + safe_extension(str(entry.get("name", "")))
        wanted[item_id] = (rel, drive_path)

    max_bytes = job.filters.max_file_bytes or settings.max_file_bytes
    cached: dict[str, dict[str, Any]] = manifest.setdefault("cached", {})
    drive = quote(drive_id, safe="!")
    for item_id, (rel, _drive_path) in sorted(wanted.items()):
        entry = items[item_id]
        size = int(entry.get("size") or 0)
        too_large = size > max_bytes
        known = cached.get(item_id)
        dest = root / rel
        if (
            known is not None
            and known.get("rel") == rel
            and known.get("ctag") == entry.get("ctag")
            and bool(known.get("placeholder")) == too_large
            and dest.is_file()
        ):
            continue
        if too_large:
            write_placeholder(dest, size)
        else:
            client.download(
                f"/drives/{drive}/items/{quote(item_id, safe='!')}/content",
                dest,
                entry.get("mtime"),
            )
        cached[item_id] = {"rel": rel, "ctag": entry.get("ctag"), "placeholder": too_large}

    if source.rights is not None:
        _read_permissions(
            client, manifest, drive, wanted, delta, source.rights.refresh_hours, clock
        )
    else:
        # The delta position moves on without rights, so what was read earlier
        # must not come back when they are switched on again.
        manifest.pop("perms", None)
        manifest.pop("perms_read_at", None)

    manifest["cached"] = {item_id: cached[item_id] for item_id in wanted if item_id in cached}
    manifest["files"] = {
        rel: {"id": item_id, "path": drive_path} for item_id, (rel, drive_path) in wanted.items()
    }
    prune_cache(root, set(manifest["files"]))
    save_manifest(path, manifest)
    return warnings


def _read_permissions(
    client: GraphClient,
    manifest: dict[str, Any],
    drive: str,
    wanted: Mapping[str, tuple[str, str]],
    delta: _Delta,
    refresh_hours: float,
    clock: Callable[[], float],
) -> None:
    now = clock()
    perms: dict[str, Any] = manifest.setdefault("perms", {})
    full = now - float(manifest.get("perms_read_at") or 0) >= refresh_hours * 3600
    items = manifest["items"]
    # A sharing change on a folder, or a move of it, changes what everything below
    # it inherits; the delta query reports the folder alone.
    changed_folders = {
        item_id
        for item_id in delta.shared | delta.moved
        if items.get(item_id, {}).get("kind") == "folder" or item_id == manifest.get("root_id")
    }
    for item_id in sorted(wanted):
        if (
            full
            or item_id not in perms
            or item_id in delta.changed
            or (changed_folders and _is_below(item_id, changed_folders, items))
        ):
            values = client.values(
                f"/drives/{drive}/items/{quote(item_id, safe='!')}/permissions"
            )
            perms[item_id] = parse_permissions(values).as_dict()
    if full:
        manifest["perms_read_at"] = now
    manifest["perms"] = {item_id: perms[item_id] for item_id in wanted if item_id in perms}


# ── payload fields ───────────────────────────────────────────────────────────


def graph_items(source: GraphSource, manifest: Mapping[str, Any]) -> NativeItems:
    """Name, path, link and (with a rights provider) the rights of every cached file."""
    files: Mapping[str, Mapping[str, Any]] = manifest.get("files", {})
    items: Mapping[str, Mapping[str, Any]] = manifest.get("items", {})
    result = NativeItems(fail_closed=source.rights is not None)
    for rel, info in files.items():
        entry = items.get(str(info.get("id")), {})
        drive_path = str(info.get("path", ""))
        fields: dict[str, Any] = {
            "item_name": str(entry.get("name") or drive_path.rsplit("/", 1)[-1]),
            "item_path": drive_path,
        }
        if entry.get("web_url"):
            fields["web_url"] = str(entry["web_url"])
        result.fields[rel] = fields
    if source.rights is not None:
        perms: Mapping[str, Any] = manifest.get("perms", {})
        mapped = map_rights(
            {rel: perms.get(str(info.get("id"))) for rel, info in files.items()},
            source.rights.group_map,
        )
        for rel, access in mapped.access.items():
            result.fields[rel].update(access)
        result.warnings.extend(mapped.warnings)
    return result
