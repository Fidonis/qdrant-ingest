"""Source synchronisation through the embedded rclone binary.

rclone runs as a subprocess *inside the causal chain* of an ingestion run: a
failed sync aborts the run before the scan phase, with the exit code and a
stderr tail attached to the run record. Credentials never appear on the
command line; they are written into a per-job ``rclone.conf`` (mode 0600)
inside the state volume, passwords obscured via ``rclone obscure``.
"""

import contextlib
import math
import os
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from catalog.connect import (
    CORRELATION_ID,
    CredentialRegistry,
    SourceSecrets,
    is_connect_ref,
    resolve_source_secrets,
    source_host,
)
from catalog.schema import (
    AzureBlobSource,
    FtpSource,
    GdriveSource,
    HttpSource,
    JobConfig,
    LocalSource,
    S3Source,
    SftpSource,
    SmbSource,
    SourceConfig,
    WebdavSource,
)
from catalog.secrets import resolve_secret
from config import Settings
from sources.filters import rclone_filter_args
from sources.tunnel import EgressRefusedError, Proxy, dialer_for, probe, proxy_for, relay

_STDERR_TAIL_CHARS = 4000

ObscureFn = Callable[[str], str]


@dataclass
class SyncResult:
    """Outcome of the sync phase of one run."""

    ok: bool
    returncode: int
    stderr_tail: str
    duration_seconds: float
    skipped: bool = False  # local sources have no sync step
    # The egress proxy refused a connection of this sync (sources.tunnel).
    refused: EgressRefusedError | None = None


def obscure_with_binary(rclone_binary: str, value: str) -> str:
    """Obscure a password the way rclone.conf expects, via the binary itself."""
    proc = subprocess.run(
        [rclone_binary, "obscure", "-"],
        input=value,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _single_line_pem(pem: str) -> str:
    # rclone's key_pem option expects the PEM on one line with literal \n.
    return pem.strip().replace("\r\n", "\n").replace("\n", "\\n")


@dataclass
class RemoteConfig:
    """What rclone needs for one source.

    ``conf_text`` goes into the per-job ``rclone.conf``. ``env`` holds the
    options whose value came from the connection registry: they reach rclone
    as ``RCLONE_CONFIG_<REMOTE>_<OPTION>`` variables of its process only, so
    they are never written to disk.
    """

    conf_text: str
    remote: str
    env: dict[str, str] = field(default_factory=dict, repr=False)


def _env_option(label: str, option: str) -> str:
    # rclone's ConfigToEnv: the remote name upper-cased as it is (a '-' stays),
    # the option name with '-' as '_'.
    return "RCLONE_CONFIG_" + f"{label}_{option.replace('-', '_')}".upper()


def build_remote_config(
    source: SourceConfig,
    environ: Mapping[str, str],
    obscure: ObscureFn,
) -> tuple[str, str]:
    """Return ``(rclone.conf text, remote spec)`` for a non-local source.

    Resolves every secret from the environment (and the store layered over
    it); a source that references the registry goes through
    :func:`build_remote` instead.
    """
    config = build_remote(source, environ, obscure)
    return config.conf_text, config.remote


def build_remote(
    source: SourceConfig,
    environ: Mapping[str, str],
    obscure: ObscureFn,
    secrets: SourceSecrets | None = None,
    *,
    http_proxy: str | None = None,
    local_port: int | None = None,
) -> RemoteConfig:
    """The rclone configuration of a non-local source.

    ``secrets`` are the source's resolved secret fields; without them every
    field is resolved from ``environ`` here. ``http_proxy`` is the egress
    proxy an sftp or ftp remote tunnels through; ``local_port`` the loopback
    port of the relay an smb remote connects to instead of its host
    (sources.tunnel).
    """
    label = source.label
    lines = [f"[{label}]"]
    env: dict[str, str] = {}
    if secrets is None:
        secrets = SourceSecrets(
            values={
                field_name: resolve_secret(ref, environ)
                for field_name, ref in source.secret_env_names().items()
            }
        )

    def put_secret(option: str, field_name: str, transform: ObscureFn | None = None) -> None:
        value = secrets.values[field_name]
        if transform is not None:
            value = transform(value)
        if field_name in secrets.from_registry:
            env[_env_option(label, option)] = value
        else:
            lines.append(f"{option} = {value}")

    def put_user(user: str) -> None:
        if user:
            lines.append(f"user = {user}")
        elif secrets.username and secrets.from_registry:
            env[_env_option(label, "user")] = secrets.username

    if isinstance(source, S3Source):
        lines.append("type = s3")
        lines.append(f"provider = {source.provider}")
        if source.region:
            lines.append(f"region = {source.region}")
        if source.endpoint:
            lines.append(f"endpoint = {source.endpoint}")
        if source.access_key_id or source.secret_access_key:
            lines.append("env_auth = false")
        if source.access_key_id:
            put_secret("access_key_id", "access_key_id")
        if source.secret_access_key:
            put_secret("secret_access_key", "secret_access_key")
        prefix = source.prefix.strip("/")
        remote_path = source.bucket + (f"/{prefix}" if prefix else "")
    elif isinstance(source, WebdavSource):
        lines.append("type = webdav")
        lines.append(f"url = {source.url}")
        lines.append(f"vendor = {source.vendor}")
        put_user(source.user)
        if source.password:
            put_secret("pass", "password", obscure)
        remote_path = source.path.strip("/")
    elif isinstance(source, SftpSource):
        lines.append("type = sftp")
        lines.append(f"host = {source.host}")
        lines.append(f"port = {source.port}")
        if http_proxy:
            lines.append(f"http_proxy = {http_proxy}")
        put_user(source.user)
        if source.password:
            put_secret("pass", "password", obscure)
        if source.key_file:
            put_secret("key_pem", "key_file", _single_line_pem)
        remote_path = source.path
    elif isinstance(source, SmbSource):
        lines.append("type = smb")
        if local_port is not None:
            lines.append("host = 127.0.0.1")
            lines.append(f"port = {local_port}")
        else:
            lines.append(f"host = {source.host}")
        put_user(source.user)
        if source.password:
            put_secret("pass", "password", obscure)
        path = source.path.strip("/")
        remote_path = source.share + (f"/{path}" if path else "")
    elif isinstance(source, FtpSource):
        lines.append("type = ftp")
        lines.append(f"host = {source.host}")
        lines.append(f"port = {source.port}")
        if http_proxy:
            lines.append(f"http_proxy = {http_proxy}")
        put_user(source.user)
        if source.password:
            put_secret("pass", "password", obscure)
        if source.tls:
            lines.append("explicit_tls = true")
        remote_path = source.path.lstrip("/")
    elif isinstance(source, GdriveSource):
        lines.append("type = drive")
        lines.append("scope = drive.readonly")
        if source.service_account_json:
            put_secret(
                "service_account_credentials",
                "service_account_json",
                lambda value: " ".join(value.split()),
            )
        if source.token:
            put_secret("token", "token")
        if source.root_folder_id:
            lines.append(f"root_folder_id = {source.root_folder_id}")
        remote_path = ""
    elif isinstance(source, AzureBlobSource):
        lines.append("type = azureblob")
        lines.append(f"account = {source.account}")
        if source.key:
            put_secret("key", "key")
        if source.sas_url:
            put_secret("sas_url", "sas_url")
        prefix = source.prefix.strip("/")
        remote_path = source.container + (f"/{prefix}" if prefix else "")
    elif isinstance(source, HttpSource):
        lines.append("type = http")
        lines.append(f"url = {source.url}")
        remote_path = ""
    else:  # local and the native sources (sources.native) are never synced by rclone
        raise ValueError(f"{source.type} sources have no rclone remote")

    return RemoteConfig("\n".join(lines) + "\n", f"{label}:{remote_path}", env)


def count_files(root: Path) -> int:
    if not root.is_dir():
        return 0
    return sum(1 for path in root.rglob("*") if path.is_file())


def build_sync_command(
    rclone_binary: str,
    conf_path: Path,
    remote: str,
    dest: Path,
    job: JobConfig,
    existing_files: int,
) -> list[str]:
    """The full rclone argv for one sync, --max-delete included.

    --max-delete is the first line of defense derived from max_delete_ratio;
    the ratio check inside the ingester is the second, because the cache can
    also be empty for reasons rclone never sees.
    """
    args = [
        rclone_binary,
        "--config",
        str(conf_path),
        "sync",
        remote,
        str(dest),
        "--transfers",
        "4",
        "--checkers",
        "4",
    ]
    args += rclone_filter_args(job.filters)
    if existing_files > 0:
        max_delete = max(1, math.ceil(job.safety.max_delete_ratio * existing_files))
        args += ["--max-delete", str(max_delete)]
    args += job.source.rclone_flags
    return args


def execute_sync(
    rclone_binary: str,
    conf_text: str,
    conf_path: Path,
    remote: str,
    dest: Path,
    job: JobConfig,
    timeout_seconds: float,
    extra_env: Mapping[str, str] | None = None,
) -> SyncResult:
    """Write the config, run rclone, and capture the outcome.

    ``extra_env`` reaches the rclone process only; it carries the options that
    must not be written into ``conf_path``.
    """
    conf_path.parent.mkdir(parents=True, exist_ok=True)
    conf_path.write_text(conf_text, encoding="utf-8")
    with contextlib.suppress(OSError):  # chmod is a no-op on some filesystems
        conf_path.chmod(0o600)
    dest.mkdir(parents=True, exist_ok=True)

    command = build_sync_command(
        rclone_binary, conf_path, remote, dest, job, count_files(dest)
    )
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env={**os.environ, **extra_env} if extra_env else None,
        )
    except FileNotFoundError:
        return SyncResult(
            ok=False,
            returncode=-1,
            stderr_tail=f"rclone binary not found: {rclone_binary}",
            duration_seconds=time.monotonic() - started,
        )
    except subprocess.TimeoutExpired:
        return SyncResult(
            ok=False,
            returncode=-1,
            stderr_tail=f"rclone sync timed out after {timeout_seconds:.0f}s",
            duration_seconds=time.monotonic() - started,
        )
    return SyncResult(
        ok=proc.returncode == 0,
        returncode=proc.returncode,
        stderr_tail=proc.stderr[-_STDERR_TAIL_CHARS:],
        duration_seconds=time.monotonic() - started,
    )


def sync_job(
    job: JobConfig,
    settings: Settings,
    environ: Mapping[str, str] | None = None,
    *,
    rclone_binary: str = "rclone",
    obscure: ObscureFn | None = None,
    timeout_seconds: float = 3600.0,
    registry: CredentialRegistry | None = None,
) -> SyncResult:
    """Synchronise a job's remote source into its cache landing zone.

    Credentials from the connection registry are fetched here, once per run,
    and handed to rclone through its process environment only. A refused or
    unreachable account raises ``RegistryError`` and fails the run before
    anything is synced.
    """
    if isinstance(job.source, LocalSource):
        return SyncResult(ok=True, returncode=0, stderr_tail="", duration_seconds=0.0, skipped=True)

    env: Mapping[str, str] = os.environ if environ is None else environ
    # Sources read through their own API (Microsoft Graph, IMAP) need no rclone.
    from sources.native import is_native, sync_native  # local: native imports SyncResult

    if is_native(job.source):
        # Only the registry references are fetched here, like for rclone: once per
        # run, bound to the source's host, and a refusal fails the run. Fields from
        # the environment or the local store are read by the source itself.
        refs = {
            name: ref
            for name, ref in job.source.secret_env_names().items()
            if is_connect_ref(ref)
        }
        if not refs:
            return sync_native(job, settings, env)
        fetched = resolve_source_secrets(
            refs,
            env,
            registry,
            correlation_id=CORRELATION_ID.get() or job.id,
            host=source_host(job.source),
        )
        return sync_native(job, settings, env, registry_values=fetched.values)
    if obscure is None:

        def obscure(value: str) -> str:
            return obscure_with_binary(rclone_binary, value)

    secrets = resolve_source_secrets(
        job.source.secret_env_names(),
        env,
        registry,
        correlation_id=CORRELATION_ID.get() or job.id,
        host=source_host(job.source),
    )
    source = job.source
    correlation = CORRELATION_ID.get() or job.id
    targets = egress_targets(source)
    host = targets[0][0] if targets else source_host(source)
    proxy = proxy_for(host, env) if host else None
    conf_path = Path(settings.state_dir) / f"rclone-{job.id}.conf"
    dest = Path(settings.cache_dir) / source.label
    # smb knows no proxy: a loopback relay tunnels each of its connections.
    dial = dialer_for(host, env, correlation) if isinstance(source, SmbSource) else None
    with relay(dial, host, SMB_PORT) as running:
        config = build_remote(
            source,
            env,
            obscure,
            secrets,
            http_proxy=proxy.url if proxy and isinstance(source, SftpSource | FtpSource) else None,
            local_port=running.port if running is not None else None,
        )
        result = execute_sync(
            rclone_binary,
            config.conf_text,
            conf_path,
            config.remote,
            dest,
            job,
            timeout_seconds,
            extra_env=config.env,
        )
    if not result.ok:
        result.refused = (running.refused if running is not None else None) or _probe(
            proxy, targets, correlation
        )
    return result


SMB_PORT = 445


def egress_targets(source: SourceConfig) -> list[tuple[str, int]]:
    """The ``host:port`` pairs rclone connects to for ``source``, as far as they
    are known before it runs: the ones the egress proxy has to allow."""
    if isinstance(source, SftpSource | FtpSource):
        return [(source.host.lower(), source.port)]
    if isinstance(source, SmbSource):
        return [(source.host.lower(), SMB_PORT)]
    url = ""
    if isinstance(source, WebdavSource | HttpSource):
        url = source.url
    elif isinstance(source, S3Source) and source.endpoint:
        url = source.endpoint if "://" in source.endpoint else f"https://{source.endpoint}"
    elif isinstance(source, AzureBlobSource) and source.account:
        return [(f"{source.account}.blob.core.windows.net", 443)]
    if not url:
        return []
    try:
        parts = urlsplit(url)
        port = parts.port or {"https": 443}.get(parts.scheme)
    except ValueError:
        return []
    # Plain http is not tunnelled (the proxy carries https only); doctor names it.
    if not parts.hostname or port is None or parts.scheme != "https":
        return []
    return [(parts.hostname.lower(), port)]


def _probe(
    proxy: Proxy | None, targets: list[tuple[str, int]], correlation: str
) -> EgressRefusedError | None:
    """After a failed sync: whether the egress proxy refuses one of the source's
    hosts. rclone reports a refusal only as text; the proxy names the reason."""
    if proxy is None or not targets:
        return None
    return probe(proxy, targets, correlation)
