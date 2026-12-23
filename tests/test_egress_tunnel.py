"""Sources that speak no HTTP, through a CONNECT-only egress proxy."""

import contextlib
import socket
import stat
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from catalog.schema import ImapSource, JobConfig
from config import Settings
from engine import JobRunner
from sources.imap import ImaplibSession, _TunnelIMAP4
from sources.rclone import SyncResult, build_remote, egress_targets, sync_job
from sources.tunnel import (
    EgressRefusedError,
    TunnelRelay,
    dialer_for,
    open_tunnel,
    probe,
    proxy_for,
)

from conftest import EngineHarness
from support import TEST_CONNECTION


class EchoServer:
    """A TCP server that sends a greeting first and then echoes."""

    def __init__(self, greeting: bytes = b"") -> None:
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.greeting = greeting
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._echo, args=(conn,), daemon=True).start()

    def _echo(self, conn: socket.socket) -> None:
        with conn:
            if self.greeting:
                conn.sendall(self.greeting)
            while data := conn.recv(4096):
                conn.sendall(data)


class FakeEgress:
    """A CONNECT-only proxy: tunnels to allowed targets, else 403 with a reason.

    Allowed names are mapped to the loopback port of a backend, so a test can use
    a source host name of its own.
    """

    def __init__(self, allow: dict[tuple[str, int], int], reason: str = "not_allowed") -> None:
        self.allow = allow
        self.reason = reason
        self.requests: list[str] = []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            byte = conn.recv(1)
            if not byte:
                conn.close()
                return
            head += byte
        target = head.split(b" ")[1].decode()
        self.requests.append(target)
        host, _, port = target.rpartition(":")
        backend = self.allow.get((host, int(port)))
        if backend is None:
            conn.sendall(
                b"HTTP/1.1 403 Forbidden\r\nX-Papaia-Error: "
                + self.reason.encode()
                + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            conn.close()
            return
        remote = socket.create_connection(("127.0.0.1", backend))
        # The answer and the first bytes of the server may arrive in one read.
        greeting = remote.recv(4096) if self._greets(remote) else b""
        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n" + greeting)
        from sources.tunnel import _pump

        _pump(conn, remote)

    @staticmethod
    def _greets(remote: socket.socket) -> bool:
        remote.settimeout(0.2)
        try:
            data = remote.recv(1, socket.MSG_PEEK)
        except TimeoutError:
            return False
        finally:
            remote.settimeout(None)
        return bool(data)


@pytest.fixture
def echo() -> Iterator[EchoServer]:
    server = EchoServer(greeting=b"* OK ready\r\n")
    yield server
    server.sock.close()


def _env(proxy: FakeEgress, **extra: str) -> dict[str, str]:
    return {"HTTPS_PROXY": proxy.url, **extra}


# ── proxy selection ──────────────────────────────────────────────────────────


def test_no_proxy_setting_means_a_direct_connection() -> None:
    assert proxy_for("nas.example.lan", {}) is None
    assert dialer_for("nas.example.lan", {}) is None


def test_no_proxy_names_hosts_that_are_reached_directly() -> None:
    env = {"HTTPS_PROXY": "http://egress-papaia-rag:3128", "NO_PROXY": "qdrant,.intern,10.0.0.0/8"}
    assert proxy_for("qdrant", env) is None
    assert proxy_for("files.intern", env) is None
    assert proxy_for("10.1.2.3", env) is None
    chosen = proxy_for("nas.example.lan", env)
    assert chosen is not None
    assert (chosen.host, chosen.port, chosen.url) == (
        "egress-papaia-rag",
        3128,
        "http://egress-papaia-rag:3128",
    )


# ── the tunnel ───────────────────────────────────────────────────────────────


def test_a_tunnel_keeps_the_servers_first_bytes(echo: EchoServer) -> None:
    proxy = FakeEgress({("mail.example.lan", 993): echo.port})
    chosen = proxy_for("mail.example.lan", _env(proxy))
    assert chosen is not None
    with contextlib.closing(open_tunnel(chosen, "mail.example.lan", 993, 5)) as sock:
        assert sock.recv(64) == b"* OK ready\r\n"
        sock.sendall(b"a1 NOOP\r\n")
        assert sock.recv(64) == b"a1 NOOP\r\n"
    assert proxy.requests == ["mail.example.lan:993"]


def test_a_refusal_names_the_reason_and_the_operator_step() -> None:
    proxy = FakeEgress({}, reason="blocked_address")
    chosen = proxy_for("nas.example.lan", _env(proxy))
    assert chosen is not None
    with pytest.raises(EgressRefusedError) as caught:
        open_tunnel(chosen, "nas.example.lan", 445, 5)
    assert caught.value.reason == "blocked_address"
    error = caught.value.run_error()
    assert error.startswith("egress_refused: blocked_address nas.example.lan:445: ")
    assert "egress-internal-targets.yaml" in error
    assert "papaia-ctl rag egress" in error


def test_a_host_that_is_not_allowed_points_at_the_render() -> None:
    error = EgressRefusedError("dav.example.com", 443, "not_allowed").run_error()
    assert error.startswith("egress_refused: not_allowed dav.example.com:443: ")
    assert "papaia-ctl rag egress" in error


def test_a_probe_reports_the_first_refused_target(echo: EchoServer) -> None:
    proxy = FakeEgress({("ok.example.com", 443): echo.port})
    chosen = proxy_for("ok.example.com", _env(proxy))
    assert chosen is not None
    assert probe(chosen, [("ok.example.com", 443)]) is None
    refused = probe(chosen, [("ok.example.com", 443), ("other.example.com", 443)])
    assert refused is not None and refused.host == "other.example.com"


# ── smb: the loopback relay ──────────────────────────────────────────────────


def test_the_relay_tunnels_every_connection_to_its_target(echo: EchoServer) -> None:
    proxy = FakeEgress({("nas.example.lan", 445): echo.port})
    dial = dialer_for("nas.example.lan", _env(proxy))
    assert dial is not None
    with TunnelRelay(dial, "nas.example.lan", 445) as relay:
        for _ in range(2):
            with socket.create_connection(("127.0.0.1", relay.port), 5) as sock:
                assert sock.recv(64) == b"* OK ready\r\n"
                sock.sendall(b"SMB")
                assert sock.recv(64) == b"SMB"
    assert relay.refused is None
    assert proxy.requests == ["nas.example.lan:445", "nas.example.lan:445"]


def test_the_relay_keeps_the_refusal_for_the_run() -> None:
    proxy = FakeEgress({})
    dial = dialer_for("nas.example.lan", _env(proxy))
    assert dial is not None
    with TunnelRelay(dial, "nas.example.lan", 445) as relay:
        sock = socket.create_connection(("127.0.0.1", relay.port), 5)
        with contextlib.closing(sock):
            assert sock.recv(64) == b""
    assert relay.refused is not None and relay.refused.reason == "not_allowed"


# ── rclone remotes ───────────────────────────────────────────────────────────


def _source(kind: str, **fields: Any) -> Any:
    base: dict[str, Any] = {"type": kind, "label": "src", **fields}
    return JobConfig.model_validate(
        {
            "id": "job-t",
            "source": base,
            "target": {"collection": "col-a", "connection": TEST_CONNECTION},
            "mode": "upsert",
            "embedding": {"model": "test-model"},
        }
    ).source


def test_sftp_and_ftp_remotes_name_the_proxy() -> None:
    for kind in ("sftp", "ftp"):
        conf = build_remote(
            _source(kind, host="files.example.lan"),
            {},
            str,
            http_proxy="http://egress-papaia-rag:3128",
        ).conf_text
        assert "http_proxy = http://egress-papaia-rag:3128\n" in conf
        assert "host = files.example.lan\n" in conf


def test_an_smb_remote_connects_to_the_relay() -> None:
    conf = build_remote(
        _source("smb", host="nas.example.lan", share="docs"), {}, str, local_port=40123
    ).conf_text
    assert "host = 127.0.0.1\nport = 40123\n" in conf
    assert "nas.example.lan" not in conf


def test_without_a_proxy_the_remotes_are_unchanged() -> None:
    conf = build_remote(_source("smb", host="nas.example.lan", share="docs"), {}, str).conf_text
    assert "host = nas.example.lan\n" in conf and "port" not in conf
    conf = build_remote(_source("sftp", host="files.example.lan"), {}, str).conf_text
    assert "http_proxy" not in conf


def test_the_targets_are_the_hosts_rclone_connects_to() -> None:
    assert egress_targets(_source("smb", host="NAS.example.lan", share="d")) == [
        ("nas.example.lan", 445)
    ]
    assert egress_targets(_source("sftp", host="f.example.lan", port=2222)) == [
        ("f.example.lan", 2222)
    ]
    assert egress_targets(_source("webdav", url="https://dav.example.com:8443/remote.php")) == [
        ("dav.example.com", 8443)
    ]
    assert egress_targets(_source("http", url="http://plain.example.com/")) == []


def _fake_smb_rclone(tmp_path: Path) -> Path:
    """An rclone stand-in for smb: connects to the host and port of its config and
    expects the echo server's greeting there."""
    script = tmp_path / "bin" / "rclone"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        f"#!{sys.executable}\n"
        "import socket, sys\n"
        "conf = open(sys.argv[sys.argv.index('--config') + 1]).read()\n"
        "opts = dict(l.split(' = ', 1) for l in conf.splitlines() if ' = ' in l)\n"
        "try:\n"
        "    s = socket.create_connection((opts['host'], int(opts.get('port', 445))), 5)\n"
        "    ok = s.recv(64) == b'* OK ready\\r\\n'\n"
        "except OSError as exc:\n"
        "    print(exc, file=sys.stderr); sys.exit(5)\n"
        "sys.exit(0 if ok else 6)\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _sync(tmp_path: Path, env: dict[str, str]) -> SyncResult:
    job = JobConfig.model_validate(
        {
            "id": "smb-job",
            "source": {"type": "smb", "label": "nas", "host": "nas.example.lan", "share": "d"},
            "target": {"collection": "col-a", "connection": TEST_CONNECTION},
            "mode": "upsert",
            "embedding": {"model": "test-model"},
        }
    )
    settings = Settings(state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"))
    return sync_job(job, settings, env, rclone_binary=str(_fake_smb_rclone(tmp_path)))


def test_an_smb_sync_runs_through_the_proxy(tmp_path: Path, echo: EchoServer) -> None:
    proxy = FakeEgress({("nas.example.lan", 445): echo.port})
    result = _sync(tmp_path, _env(proxy))
    assert result.ok, result.stderr_tail
    assert proxy.requests == ["nas.example.lan:445"]


def test_a_refused_smb_sync_carries_the_refusal(tmp_path: Path) -> None:
    proxy = FakeEgress({}, reason="blocked_address")
    result = _sync(tmp_path, _env(proxy))
    assert not result.ok
    assert result.refused is not None
    assert result.refused.run_error().startswith(
        "egress_refused: blocked_address nas.example.lan:445: "
    )


def test_the_run_error_of_a_refused_sync_has_its_own_code(engine: EngineHarness) -> None:
    refused = EgressRefusedError("nas.example.lan", 445, "not_allowed")
    runner = JobRunner(
        engine.settings,
        engine.state,
        lambda _connection: engine.writer,
        engine.tika_client,
        embedder_factory=lambda _model, _data_class: engine.embeddings,
        sync_fn=lambda _job, _settings: SyncResult(
            ok=False, returncode=1, stderr_tail="refused", duration_seconds=0.0, refused=refused
        ),
    )
    job = JobConfig.model_validate(
        {
            "id": "smb-job",
            "source": {"type": "smb", "label": "nas", "host": "nas.example.lan", "share": "d"},
            "target": {"collection": "col-a", "connection": TEST_CONNECTION},
            "mode": "upsert",
            "embedding": {"model": "test-model"},
        }
    )
    run = runner.run_job(job, "manual_rest")
    assert run.status == "failed"
    assert run.error == refused.run_error()
    assert run.error is not None and run.error.startswith("egress_refused: not_allowed ")


# ── imap ─────────────────────────────────────────────────────────────────────


def test_an_imap_session_runs_over_the_tunnel() -> None:
    server = _FakeImap()
    proxy = FakeEgress({("mail.example.lan", 143): server.port})
    dial = dialer_for("mail.example.lan", _env(proxy))
    assert dial is not None
    conn = _TunnelIMAP4("mail.example.lan", 143, 5.0, dial)
    assert "IMAP4REV1" in conn.capabilities
    conn.shutdown()
    assert proxy.requests == ["mail.example.lan:143"]


def test_a_refused_imap_login_is_the_refusal() -> None:
    proxy = FakeEgress({})
    source = ImapSource.model_validate(
        {
            "type": "imap",
            "label": "mail",
            "host": "mail.example.lan",
            "user": "archive",
            "pass": "${env:QI_SECRET_MAIL_PASS}",
        }
    )
    dial = dialer_for("mail.example.lan", _env(proxy))
    with pytest.raises(EgressRefusedError) as caught:
        ImaplibSession.connect(source, "pw", dial=dial)
    assert (caught.value.host, caught.value.port) == ("mail.example.lan", 993)


class _FakeImap:
    """Enough of an IMAP server for imaplib's greeting and CAPABILITY."""

    def __init__(self) -> None:
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        conn, _ = self.sock.accept()
        with conn:
            conn.sendall(b"* OK IMAP4rev1 ready\r\n")
            reader = conn.makefile("rb")
            for line in reader:
                tag = line.split(b" ", 1)[0]
                if b"CAPABILITY" in line.upper():
                    conn.sendall(b"* CAPABILITY IMAP4rev1 STARTTLS\r\n" + tag + b" OK done\r\n")
                else:
                    conn.sendall(tag + b" OK bye\r\n")
                    return

