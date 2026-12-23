"""Sources that speak no HTTP, through the platform's egress proxy.

Behind papaia's egress proxy the ingester has no route of its own: every
connection to a source is an HTTP ``CONNECT`` tunnel (``HTTPS_PROXY``), which
the proxy decides by ``host:port`` and audits. A tunnel carries any TCP
protocol, so the sources that speak no HTTP use it too:

- sftp and ftp: rclone dials the proxy itself (the remote's ``http_proxy``).
- smb: rclone's smb backend knows no proxy. :class:`TunnelRelay` listens on a
  loopback port of the ingester for the duration of the sync and opens one
  tunnel to the share's ``host:445`` per connection rclone makes.
- imap: the socket of the IMAP session is a tunnel; TLS (or STARTTLS) runs
  end to end inside it and verifies the server's name as before.

A refusal of the proxy (403) becomes :class:`EgressRefusedError`, which names the
proxy's reason (``X-Papaia-Error``) so the run can say what the operator has
to do. Without ``HTTPS_PROXY``, or for a host in ``NO_PROXY``, every source
connects directly as before.
"""

from __future__ import annotations

import base64
import contextlib
import ipaddress
import select
import socket
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

_MAX_HEAD = 8192
_COPY_BYTES = 65536
# The proxy's reasons for a 403, and what the operator does about each.
_STEPS = {
    "not_allowed": (
        "the host is not on the ingester's allow list; after a source was added or "
        "changed, the operator runs 'papaia-ctl rag egress' (or starts the stack again)"
    ),
    "blocked_address": (
        "the host has an internal address; the operator opens it for the source "
        "papaia-rag in security/egress-internal-targets.yaml, then runs "
        "'papaia-ctl rag egress'"
    ),
    "protected_host": "the host is protected and is never reached from the stack",
    "unresolvable": "papaia-egress cannot resolve the host name",
}

Dial = Callable[[str, int, float | None], socket.socket]


class EgressRefusedError(OSError):
    """The egress proxy refused a tunnel; ``reason`` is its ``X-Papaia-Error``."""

    def __init__(self, host: str, port: int, reason: str, status: int = 403) -> None:
        super().__init__(f"papaia-egress refused {host}:{port} ({reason})")
        self.host = host
        self.port = port
        self.reason = reason
        self.status = status

    def run_error(self) -> str:
        """The run's error text: a stable code, the reason and target, the step."""
        step = _STEPS.get(self.reason, "the egress proxy refused the connection")
        return f"egress_refused: {self.reason} {self.host}:{self.port}: {step}"


@dataclass(frozen=True)
class Proxy:
    host: str
    port: int
    url: str
    authorization: str | None = None


def _no_proxy_matches(host: str, entries: str) -> bool:
    name = host.lower().strip("[]")
    for raw in entries.split(","):
        entry = raw.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        with contextlib.suppress(ValueError):
            if ipaddress.ip_address(name) in ipaddress.ip_network(entry, strict=False):
                return True
            continue
        entry = entry.lstrip(".")
        if name == entry or name.endswith("." + entry):
            return True
    return False


def proxy_for(host: str, environ: Mapping[str, str]) -> Proxy | None:
    """The proxy a connection to ``host`` goes through, or None for a direct one."""
    url = environ.get("HTTPS_PROXY") or environ.get("https_proxy") or ""
    if not url.strip():
        return None
    no_proxy = environ.get("NO_PROXY") or environ.get("no_proxy") or ""
    if _no_proxy_matches(host, no_proxy):
        return None
    parts = urlsplit(url.strip() if "://" in url else f"http://{url.strip()}")
    if parts.scheme != "http" or not parts.hostname:
        raise ValueError(f"HTTPS_PROXY must be an http:// proxy URL, not {parts.scheme!r}")
    authorization = None
    if parts.username:
        pair = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
        authorization = "Basic " + base64.b64encode(pair.encode()).decode("ascii")
    return Proxy(parts.hostname, parts.port or 3128, url.strip(), authorization)


def _authority(host: str, port: int) -> str:
    with contextlib.suppress(ValueError):
        if ipaddress.ip_address(host).version == 6:
            return f"[{host}]:{port}"
    return f"{host}:{port}"


def _read_head(sock: socket.socket) -> bytes:
    # One byte at a time: the first bytes of the tunnel (a server's greeting) may follow
    # the proxy's answer at once and must stay in the socket for the caller.
    head = bytearray()
    while not head.endswith(b"\r\n\r\n"):
        byte = sock.recv(1)
        if not byte:
            raise ConnectionError("the egress proxy closed the connection")
        head += byte
        if len(head) > _MAX_HEAD:
            raise ConnectionError("the egress proxy sent an over-long answer")
    return bytes(head)


def open_tunnel(
    proxy: Proxy,
    host: str,
    port: int,
    timeout: float | None = 30.0,
    correlation_id: str | None = None,
) -> socket.socket:
    """A socket connected to ``host:port`` through the proxy's CONNECT tunnel."""
    sock = socket.create_connection((proxy.host, proxy.port), timeout)
    try:
        target = _authority(host, port)
        lines = [f"CONNECT {target} HTTP/1.1", f"Host: {target}"]
        if proxy.authorization:
            lines.append(f"Proxy-Authorization: {proxy.authorization}")
        if correlation_id:
            lines.append(f"X-Papaia-Correlation-Id: {correlation_id}")
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        head = _read_head(sock).decode("latin-1").split("\r\n")
        status_line = head[0].split(" ", 2)
        if len(status_line) < 2 or not status_line[1].isdigit():
            raise ConnectionError("the egress proxy sent no HTTP answer")
        status = int(status_line[1])
        headers = {}
        for line in head[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        if status == 200:
            return sock
        reason = headers.get("x-papaia-error") or (status_line[2] if len(status_line) > 2 else "")
        if status == 403:
            raise EgressRefusedError(host, port, reason or "forbidden", status)
        raise ConnectionError(
            f"papaia-egress could not open {host}:{port}: {status} {reason}".rstrip()
        )
    except BaseException:
        sock.close()
        raise


def dialer_for(
    host: str, environ: Mapping[str, str], correlation_id: str | None = None
) -> Dial | None:
    """A function that opens a tunnel to ``host``; None when it is reached directly."""
    proxy = proxy_for(host, environ)
    if proxy is None:
        return None

    def dial(target: str, port: int, timeout: float | None) -> socket.socket:
        return open_tunnel(proxy, target, port, timeout, correlation_id)

    return dial


def probe(
    proxy: Proxy, targets: list[tuple[str, int]], correlation_id: str | None = None
) -> EgressRefusedError | None:
    """The first refusal among ``targets``; an allowed tunnel is closed at once."""
    for host, port in targets:
        try:
            open_tunnel(proxy, host, port, 10.0, correlation_id).close()
        except EgressRefusedError as exc:
            return exc
        except OSError:
            continue
    return None


# ── loopback relay (smb) ─────────────────────────────────────────────────────


def _pump(a: socket.socket, b: socket.socket) -> None:
    """Copy both directions until both are closed; a half close is passed on."""
    open_ends = {a: b, b: a}
    try:
        while open_ends:
            readable, _, _ = select.select(list(open_ends), [], [], 300)
            if not readable:
                return  # idle like the proxy's own tunnel limit
            for sock in readable:
                peer = open_ends[sock]
                try:
                    data = sock.recv(_COPY_BYTES)
                except OSError:
                    data = b""
                if data:
                    peer.sendall(data)
                    continue
                del open_ends[sock]
                with contextlib.suppress(OSError):
                    peer.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    finally:
        for sock in (a, b):
            with contextlib.suppress(OSError):
                sock.close()


class TunnelRelay:
    """A loopback listener that tunnels every connection to one fixed target.

    Used as a context manager around a sync: ``port`` is where the tool that
    knows no proxy connects; each connection gets its own tunnel. The first
    refusal of the proxy is kept in ``refused`` for the run's error.
    """

    def __init__(
        self,
        dial: Dial,
        host: str,
        port: int,
        timeout: float | None = 30.0,
    ) -> None:
        self._dial = dial
        self._host = host
        self._port = port
        self._timeout = timeout
        self._listener: socket.socket | None = None
        self._threads: list[threading.Thread] = []
        self._closed = threading.Event()
        self.refused: EgressRefusedError | None = None
        self.port = 0

    def __enter__(self) -> TunnelRelay:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        listener.settimeout(0.5)
        self._listener = listener
        self.port = listener.getsockname()[1]
        accept = threading.Thread(target=self._accept, name="tunnel-relay", daemon=True)
        accept.start()
        self._threads.append(accept)
        return self

    def __exit__(self, *exc: object) -> None:
        self._closed.set()
        if self._listener is not None:
            self._listener.close()
        for thread in self._threads:
            thread.join(timeout=5)

    def _accept(self) -> None:
        assert self._listener is not None
        while not self._closed.is_set():
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            worker = threading.Thread(target=self._serve, args=(client,), daemon=True)
            worker.start()
            self._threads.append(worker)

    def _serve(self, client: socket.socket) -> None:
        try:
            remote = self._dial(self._host, self._port, self._timeout)
        except EgressRefusedError as exc:
            if self.refused is None:
                self.refused = exc
            client.close()
            return
        except OSError:
            client.close()
            return
        client.settimeout(None)
        remote.settimeout(None)
        _pump(client, remote)


@contextlib.contextmanager
def relay(dial: Dial | None, host: str, port: int) -> Iterator[TunnelRelay | None]:
    """A :class:`TunnelRelay` while a proxy applies, else None."""
    if dial is None:
        yield None
        return
    with TunnelRelay(dial, host, port) as running:
        yield running
