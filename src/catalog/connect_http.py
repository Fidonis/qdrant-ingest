"""HTTP client of papaia Connect for accounts owned by the ingester's service account.

The ingester reads the company accounts its own service account owns
(``POST /api/v1/use/own``) with a token of that service account (client
credentials, audience of the registry). The registry seals the account's
values to a hybrid key made for this one call (HPKE, RFC 9180 base mode:
ML-KEM-1024 with P-384, HKDF-SHA384, AES-256-GCM) and binds them to the call's
reference, the service, the account, the owner and a nonce of the client; the
answer is valid for 60 seconds. The values are opened here and kept in memory
only. Every hand-over is journaled and audited by the registry under the run
id, sent as the correlation id.
"""

import base64
import binascii
import json
import re
import secrets
import ssl
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hpke
from cryptography.hazmat.primitives.asymmetric import ec, mlkem
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from catalog.connect import RegistryCredential, RegistryError

CONTEXT = b"papaia-connect/hand-over/v3"
SUITE_NAME = "hpke-mlkem1024-p384-hkdf-sha384-aes-256-gcm"
SUITE = hpke.Suite(hpke.KEM.MLKEM1024_P384, hpke.KDF.HKDF_SHA384, hpke.AEAD.AES_256_GCM)
SEALED_MAX_BYTES = 64 * 1024
SKEW_S = 30
SERVICE_OWNER = "service:"
CORRELATION_HEADER = "X-Papaia-Correlation-Id"
_CORRELATION_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")

TokenSource = Callable[[], str]


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def recipient_key() -> tuple[hpke.MLKEM1024P384PrivateKey, str]:
    """An ephemeral hybrid key for one call and its public half (ML-KEM key + P-384 point)."""
    kem = mlkem.MLKEM1024PrivateKey.generate()
    curve = ec.generate_private_key(ec.SECP384R1())
    raw = kem.public_key().public_bytes_raw() + curve.public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint
    )
    return hpke.MLKEM1024P384PrivateKey(kem, curve), _b64(raw)


def hand_over_info(reference: str, service: str) -> bytes:
    return CONTEXT + b"\x00" + reference.encode() + b"\x00" + service.encode()


def open_sealed(
    sealed: Any,
    private: hpke.MLKEM1024P384PrivateKey,
    *,
    reference: str,
    expected: dict[str, str],
    service: str,
) -> dict[str, Any]:
    """The sealed claims, only with this call's key and only as asked for."""
    if not isinstance(sealed, dict) or sealed.get("suite") != SUITE_NAME:
        raise RegistryError("the registry answered with an unknown kind of sealing")
    try:
        ciphertext = base64.b64decode(str(sealed.get("ciphertext", "")), validate=True)
    except (binascii.Error, ValueError):
        raise RegistryError("the sealed answer is not base64") from None
    if len(ciphertext) > SEALED_MAX_BYTES:
        raise RegistryError("the sealed answer is too large")
    try:
        claims = json.loads(
            SUITE.decrypt(ciphertext, private, info=hand_over_info(reference, service))
        )
    except (InvalidTag, ValueError):
        raise RegistryError("the sealed answer does not open") from None
    if not isinstance(claims, dict):
        raise RegistryError("the sealed answer holds no claims")
    if any(claims.get(key) != value for key, value in expected.items()):
        raise RegistryError("the sealed answer is for another call")
    now = time.time()
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, int) or not isinstance(iat, int) or exp < now or iat > now + SKEW_S:
        raise RegistryError("the sealed answer has expired")
    if not isinstance(claims.get("values"), dict) or not isinstance(claims.get("target"), dict):
        raise RegistryError("the sealed answer is incomplete")
    return claims


def tls_context(verify: bool | str, cert: tuple[str, str] | None = None) -> bool | ssl.SSLContext:
    """The TLS setting of a client: a CA file and a client certificate as one context.

    httpx ignores ``cert`` once ``verify`` names a CA file, so the registry never saw the
    ingester's client certificate and closed every connection. Both go into one context.
    """
    if cert is None and not isinstance(verify, str):
        return verify
    if verify is False:
        raise ValueError("a client certificate needs a verified connection")
    context = (
        ssl.create_default_context(cafile=verify)
        if isinstance(verify, str)
        else ssl.create_default_context()
    )
    if cert is not None:
        context.load_cert_chain(*cert)
    return context


class ClientCredentialsToken:
    """A token of the service account from the identity provider, renewed before it ends."""

    def __init__(
        self,
        token_url: str,
        client_id: str,
        client_secret: str,
        *,
        timeout: float = 15.0,
        verify: bool | str = True,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = token_url
        self._form = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
        self._client = httpx.Client(
            timeout=timeout, verify=tls_context(verify), transport=transport
        )
        self._lock = threading.Lock()
        self._token: str | None = None
        self._until = 0.0

    def __call__(self) -> str:
        with self._lock:
            if self._token is None or time.monotonic() >= self._until:
                try:
                    response = self._client.post(self._url, data=self._form)
                except httpx.HTTPError as exc:
                    raise RegistryError(
                        f"the identity provider is not reachable: {type(exc).__name__}"
                    ) from None
                if response.status_code != 200:
                    raise RegistryError(
                        f"the identity provider refused the service account token "
                        f"({response.status_code})"
                    )
                body = response.json()
                self._token = str(body["access_token"])
                lifetime = float(body.get("expires_in", 60))
                self._until = time.monotonic() + max(lifetime - 30.0, lifetime / 2)
            return self._token


class ConnectHttpRegistry:
    """:class:`catalog.connect.CredentialRegistry` over the registry's REST interface."""

    def __init__(
        self,
        base_url: str,
        token: TokenSource,
        *,
        service: str,
        service_account: str,
        timeout: float = 15.0,
        verify: bool | str = True,
        cert: tuple[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._service = service
        self._owner = SERVICE_OWNER + service_account
        self._client = httpx.Client(
            timeout=timeout, verify=tls_context(verify, cert), transport=transport
        )

    def fetch(self, account: str, *, correlation_id: str) -> RegistryCredential:
        private, public = recipient_key()
        nonce = secrets.token_urlsafe(32)
        headers = {"Authorization": f"Bearer {self._token()}"}
        if _CORRELATION_RE.match(correlation_id):
            headers[CORRELATION_HEADER] = correlation_id
        try:
            response = self._client.post(
                f"{self._base}/api/v1/use/own",
                json={"account": account, "public_key": public, "client_nonce": nonce},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise RegistryError(
                f"the connection registry is not reachable: {type(exc).__name__}"
            ) from None
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code != 200 or not isinstance(body, dict):
            code = body.get("code") if isinstance(body, dict) else None
            raise RegistryError(
                f"registry refused account '{account}': {code or response.status_code}"
            )
        claims = open_sealed(
            body.get("sealed"),
            private,
            reference=str(body.get("reference", "")),
            expected={
                "account": account,
                "person": self._owner,
                "service": self._service,
                "client_nonce": nonce,
            },
            service=self._service,
        )
        values = {str(key): str(value) for key, value in claims["values"].items()}
        target = claims["target"]
        return RegistryCredential(
            username=values.pop("username", "") or str(body.get("username", "")),
            values=values,
            host=str(target.get("host", "")),
            protocol=str(target.get("protocol", "")),
        )
