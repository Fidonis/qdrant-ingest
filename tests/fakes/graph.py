"""An in-process Microsoft Graph stand-in served through httpx.MockTransport.

It knows one site with one document library and answers what the source
reads: the token endpoint, site and drive lookup, the delta query (pages,
delta links, expiry), content downloads through a redirect, and item
permissions. Every request is recorded, so tests can assert that nothing but
GET ever reaches Graph.
"""

import datetime as dt
import json
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = "https://login.microsoftonline.com"
DOWNLOAD = "https://download.example.net"
DRIVE_ID = "b!drive-1"
ROOT_ID = "root-1"


def make_certificate() -> tuple[str, rsa.RSAPrivateKey]:
    """A self-signed certificate and its key, as one PEM text."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "qdrant-ingest test")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ) + cert.public_bytes(serialization.Encoding.PEM)
    return pem.decode("ascii"), key


class FakeGraph:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.prefer: list[str] = []
        self.token_forms: list[dict[str, list[str]]] = []
        # item id -> driveItem JSON as the delta query reports it
        self.items: dict[str, dict[str, Any]] = {}
        self.content: dict[str, bytes] = {}
        self.permissions: dict[str, list[dict[str, Any]]] = {}
        # Changes reported by the next delta call that continues a delta link.
        self.pending: list[dict[str, Any]] = []
        self.expire_next_delta = False
        self.downloads: list[str] = []
        self.delta_round = 0
        self.page_size = 2
        self.throttle_next = 0

    # ── test-side mutation ───────────────────────────────────────────────────

    def add_folder(self, item_id: str, name: str, parent: str = ROOT_ID) -> None:
        self.items[item_id] = {
            "id": item_id,
            "name": name,
            "folder": {"childCount": 0},
            "parentReference": {"id": parent, "driveId": DRIVE_ID},
        }

    def add_file(
        self, item_id: str, name: str, data: bytes, parent: str = ROOT_ID, ctag: str = "c1"
    ) -> None:
        self.items[item_id] = {
            "id": item_id,
            "name": name,
            "file": {"mimeType": "application/octet-stream"},
            "size": len(data),
            "cTag": ctag,
            "lastModifiedDateTime": "2026-12-01T10:00:00Z",
            "webUrl": f"https://contoso.sharepoint.com/sites/Team/Documents/{name}",
            "parentReference": {"id": parent, "driveId": DRIVE_ID},
        }
        self.content[item_id] = data

    def change(self, item_id: str, **fields: Any) -> None:
        """Change an item and report it with the next delta call."""
        self.items[item_id].update(fields)
        self.pending.append(dict(self.items[item_id]))

    def delete(self, item_id: str) -> None:
        self.items.pop(item_id)
        self.pending.append({"id": item_id, "deleted": {"state": "deleted"}})

    # ── transport ────────────────────────────────────────────────────────────

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append((request.method, url))
        if url.startswith(LOGIN):
            self.token_forms.append(parse_qs(request.content.decode()))
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if url.startswith(DOWNLOAD):
            item_id = unquote(urlsplit(url).path.lstrip("/"))
            self.downloads.append(item_id)
            return httpx.Response(200, content=self.content[item_id])
        assert request.headers.get("Authorization") == "Bearer tok"
        if self.throttle_next:
            self.throttle_next -= 1
            return httpx.Response(429, headers={"Retry-After": "1"})
        path = unquote(urlsplit(url).path)[len("/v1.0") :]
        query = parse_qs(urlsplit(url).query)
        if path == "/sites/contoso.sharepoint.com:/sites/Team":
            return httpx.Response(200, json={"id": "contoso.sharepoint.com,site-1,web-1"})
        if path == "/sites/contoso.sharepoint.com,site-1,web-1/drives":
            return httpx.Response(
                200, json={"value": [{"id": "b!other", "name": "Archive"},
                                     {"id": DRIVE_ID, "name": "Documents"}]}
            )
        if path == f"/drives/{DRIVE_ID}/root/delta":
            self.prefer.append(request.headers.get("Prefer", ""))
            return self._delta(query)
        prefix = f"/drives/{DRIVE_ID}/items/"
        if path.startswith(prefix) and path.endswith("/content"):
            item_id = path[len(prefix) : -len("/content")]
            return httpx.Response(302, headers={"Location": f"{DOWNLOAD}/{item_id}"})
        if path.startswith(prefix) and path.endswith("/permissions"):
            item_id = path[len(prefix) : -len("/permissions")]
            return httpx.Response(200, json={"value": self.permissions.get(item_id, [])})
        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})

    def _delta(self, query: dict[str, list[str]]) -> httpx.Response:
        token = query.get("token", [None])[0]
        if token is not None and self.expire_next_delta:
            self.expire_next_delta = False
            return httpx.Response(410, json={"error": {"code": "resyncRequired"}})
        if token is None or token.startswith("full"):
            listing = [{"id": ROOT_ID, "name": "root", "root": {}, "folder": {}}]
            listing += [dict(item) for item in self.items.values()]
            self.pending = []
        else:
            listing, self.pending = self.pending, []
        offset = int(query.get("skip", ["0"])[0])
        page = listing[offset : offset + self.page_size]
        body: dict[str, Any] = {"value": page}
        if offset + self.page_size < len(listing):
            body["@odata.nextLink"] = (
                f"{GRAPH}/drives/{DRIVE_ID}/root/delta?token={token or 'full'}"
                f"&skip={offset + self.page_size}"
            )
        else:
            self.delta_round += 1
            body["@odata.deltaLink"] = (
                f"{GRAPH}/drives/{DRIVE_ID}/root/delta?token=t{self.delta_round}"
            )
        return httpx.Response(200, content=json.dumps(body).encode())
