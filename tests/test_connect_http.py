"""The HTTP client of the connection registry, against a registry stand-in."""

import base64
import json
import time
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hpke
from cryptography.hazmat.primitives.asymmetric import ec, mlkem

import main
from catalog.connect import RegistryError, resolve_source_secrets
from catalog.connect_http import (
    SUITE,
    SUITE_NAME,
    ClientCredentialsToken,
    ConnectHttpRegistry,
    hand_over_info,
)
from config import Settings

SECRET = "nc-app-password"
MLKEM_BYTES = 1568


class FakeConnect:
    """Seals like the registry: HPKE to the caller's key, bound to reference and service."""

    def __init__(self) -> None:
        self.accounts: dict[str, dict[str, Any]] = {
            "4f0c-docs": {
                "username": "ingest",
                "values": {"password": SECRET},
                "target": {"protocol": "webdav", "host": "cloud.example.com", "port": 443},
            }
        }
        self.service = "rag"
        self.owner = "service:svc-rag-ingest"
        self.requests: list[httpx.Request] = []
        self.token_calls = 0
        self.tamper: dict[str, Any] = {}

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/token"):
            self.token_calls += 1
            return httpx.Response(200, json={"access_token": "tok-1", "expires_in": 300})
        if request.url.path == "/api/v1/use/own":
            assert request.headers["Authorization"] == "Bearer tok-1"
            body = json.loads(request.content)
            assert set(body) == {"account", "public_key", "client_nonce"}
            account = self.accounts.get(body["account"])
            if account is None:
                return httpx.Response(
                    404, json={"code": "CONNECT-NOT-ALLOWED", "correlation_id": "x"}
                )
            now = int(time.time())
            claims = {
                "account": body["account"],
                "person": self.owner,
                "service": self.service,
                "client_nonce": body["client_nonce"],
                "target": account["target"],
                "values": {"username": account["username"], **account["values"]},
                "iat": now,
                "exp": now + 60,
                **self.tamper,
            }
            raw = base64.b64decode(body["public_key"])
            recipient = hpke.MLKEM1024P384PublicKey(
                mlkem.MLKEM1024PublicKey.from_public_bytes(raw[:MLKEM_BYTES]),
                ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP384R1(), raw[MLKEM_BYTES:]),
            )
            reference = "ref-123"
            sealed = SUITE.encrypt(
                json.dumps(claims).encode(),
                recipient,
                info=hand_over_info(reference, self.service),
            )
            return httpx.Response(
                200,
                json={
                    "reference": reference,
                    "sealed": {
                        "suite": SUITE_NAME,
                        "ciphertext": base64.b64encode(sealed).decode(),
                    },
                    "id": body["account"],
                    "username": account["username"],
                    "target": account["target"],
                },
            )
        return httpx.Response(404)


def _registry(connect: FakeConnect) -> ConnectHttpRegistry:
    token = ClientCredentialsToken(
        "https://id.example.com/realms/papaia/protocol/openid-connect/token",
        "svc-rag-ingest",
        "client-secret",
        transport=connect.transport(),
    )
    return ConnectHttpRegistry(
        "https://connect.example.com",
        token,
        service="rag",
        service_account="svc-rag-ingest",
        transport=connect.transport(),
    )


def test_an_own_account_is_handed_over_sealed_and_opened() -> None:
    connect = FakeConnect()
    registry = _registry(connect)
    credential = registry.fetch("4f0c-docs", correlation_id="0192f5d4-7c1e-7a3b-9f00-c0ffee000001")
    assert credential.username == "ingest"
    assert credential.values == {"password": SECRET}
    assert credential.host == "cloud.example.com"
    assert SECRET not in repr(credential)
    [use] = [r for r in connect.requests if r.url.path == "/api/v1/use/own"]
    assert use.headers["X-Papaia-Correlation-Id"] == "0192f5d4-7c1e-7a3b-9f00-c0ffee000001"
    assert SECRET.encode() not in use.content

    registry.fetch("4f0c-docs", correlation_id="run-2")
    assert connect.token_calls == 1  # the token is reused until shortly before it ends


def test_a_correlation_id_the_registry_would_refuse_is_left_out() -> None:
    connect = FakeConnect()
    _registry(connect).fetch("4f0c-docs", correlation_id="job_with_underscore")
    [use] = [r for r in connect.requests if r.url.path == "/api/v1/use/own"]
    assert "X-Papaia-Correlation-Id" not in use.headers


def test_a_refusal_names_the_account_and_the_code() -> None:
    with pytest.raises(RegistryError, match="refused account 'gone': CONNECT-NOT-ALLOWED"):
        _registry(FakeConnect()).fetch("gone", correlation_id="r")


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        ({"person": "service:someone-else"}, "another call"),
        ({"client_nonce": "replayed"}, "another call"),
        ({"exp": 1, "iat": 0}, "expired"),
    ],
)
def test_a_sealed_answer_that_does_not_hold_is_refused(
    tamper: dict[str, Any], message: str
) -> None:
    connect = FakeConnect()
    connect.tamper = tamper
    with pytest.raises(RegistryError, match=message):
        _registry(connect).fetch("4f0c-docs", correlation_id="r")


def test_an_answer_sealed_for_another_service_does_not_open() -> None:
    connect = FakeConnect()
    connect.service = "flow"
    with pytest.raises(RegistryError, match="does not open"):
        _registry(connect).fetch("4f0c-docs", correlation_id="r")


def test_a_credential_for_another_host_is_refused() -> None:
    registry = _registry(FakeConnect())
    refs = {"password": "connect:4f0c-docs"}
    secrets = resolve_source_secrets(
        refs, {}, registry, correlation_id="r", host="CLOUD.example.com"
    )
    assert secrets.values == {"password": SECRET}
    with pytest.raises(RegistryError, match="belongs to host 'cloud.example.com'"):
        resolve_source_secrets(refs, {}, registry, correlation_id="r", host="evil.example.net")


def test_an_unreachable_registry_is_a_clear_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    registry = ConnectHttpRegistry(
        "https://connect.example.com",
        lambda: "tok",
        service="rag",
        service_account="svc-rag-ingest",
        transport=httpx.MockTransport(refuse),
    )
    with pytest.raises(RegistryError, match="not reachable: ConnectError"):
        registry.fetch("4f0c-docs", correlation_id="r")


def test_the_settings_build_the_client_only_when_complete() -> None:
    assert main.build_credential_registry(Settings()) is None
    assert main.build_credential_registry(Settings(connect_url="https://c")) is None
    built = main.build_credential_registry(
        Settings(
            connect_url="https://c",
            connect_token_url="https://id/token",
            connect_client_secret="s",
        )
    )
    assert isinstance(built, ConnectHttpRegistry)


def _issue(tmp_path, name: str, *, ca=None, client: bool = False):
    """A key and certificate in PEM files: the CA when `ca` is None, else signed by it."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer_name, issuer_key = (subject, key) if ca is None else (ca[0].subject, ca[1])
    now = datetime.datetime.now(datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
    )
    # Strict verification (Python 3.13+) wants both key identifiers.
    builder = builder.add_extension(
        x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
    ).add_extension(
        x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), False
    )
    if ca is None:
        builder = builder.add_extension(
            x509.BasicConstraints(ca=True, path_length=None), True
        ).add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            True,
        )
    elif client:
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), False
        )
    else:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), False
        ).add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
    cert = builder.sign(issuer_key, hashes.SHA256())
    crt, pem_key = tmp_path / f"{name}.crt", tmp_path / f"{name}.key"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem_key.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert, key, str(crt), str(pem_key)


def test_the_client_certificate_reaches_a_registry_that_demands_it(tmp_path):
    """httpx drops `cert` once `verify` names a CA file; the registry then closes the
    connection. The context carries both, so the handshake presents the certificate."""
    import socket
    import ssl
    import threading

    from catalog.connect_http import tls_context

    ca_cert, ca_key, ca_file, _ = _issue(tmp_path, "ca")
    _, _, server_crt, server_key = _issue(tmp_path, "server", ca=(ca_cert, ca_key))
    _, _, client_crt, client_key = _issue(tmp_path, "client", ca=(ca_cert, ca_key), client=True)

    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=ca_file)
    server_ctx.load_cert_chain(server_crt, server_key)
    server_ctx.verify_mode = ssl.CERT_REQUIRED
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    seen: list[str] = []

    def serve() -> None:
        conn, _ = listener.accept()
        with server_ctx.wrap_socket(conn, server_side=True) as tls:
            peer = tls.getpeercert() or {}
            seen.append(dict(x[0] for x in peer.get("subject", ())).get("commonName", ""))
            tls.recv(4096)
            tls.sendall(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\nok")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    with httpx.Client(verify=tls_context(ca_file, (client_crt, client_key)), trust_env=False) as c:
        response = c.get(f"https://localhost:{port}/healthz")
    thread.join(5)
    listener.close()
    assert response.status_code == 200
    assert seen == ["client"]


def test_without_a_client_certificate_the_setting_stays_as_given():
    from catalog.connect_http import tls_context

    assert tls_context(True) is True
    assert tls_context(False) is False
    with pytest.raises(ValueError):
        tls_context(False, ("a.crt", "a.key"))
