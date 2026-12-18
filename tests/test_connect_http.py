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
