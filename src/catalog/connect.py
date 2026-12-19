"""Source credentials from a connection registry: ``${connect:<account>}``.

Next to ``${env:QI_SECRET_<NAME>}`` a secret-typed source field may name an
account in a connection registry, the central place where credentials of
target systems are stored, rotated and audited. The value is fetched for each
run with the ingester's own service identity and kept in memory only: it never
reaches ``jobs.yaml``, ``rclone.conf``, the state database, a run event or a
log line.

The registry is reached through :class:`CredentialRegistry`, a deliberately
small contract:

- ``fetch(account, correlation_id=...)`` returns the account's credentials
  for one run, or raises :class:`RegistryError` with a message that names the
  account and the registry's reason, never a value.
- ``correlation_id`` is the run id, so the registry's audit entry of the read
  leads back to the run that needed it.
- The values are named; :data:`VALUE_NAMES` says which value a source field
  takes (``pass`` takes ``password``).

An installation without a registry client keeps the local store as before; a
job that references the registry there is a load error, not a run failure.
"""

import re
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

CONNECT_PREFIX = "connect:"

ACCOUNT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}"
_ACCOUNT_RE = re.compile(rf"^{ACCOUNT_PATTERN}$")

# Which value of a registry account a secret-typed source field takes.
VALUE_NAMES: dict[str, str] = {
    "password": "password",
    "key_file": "private_key",
    # The registry keeps an S3 access key id as the account's username.
    "access_key_id": "username",
    "secret_access_key": "secret_access_key",
    "service_account_json": "service_account_json",
    "token": "token",
    "key": "key",
    "sas_url": "sas_url",
}

# The run a registry read happens for; set by the engine around the run.
CORRELATION_ID: ContextVar[str | None] = ContextVar("qi_correlation_id", default=None)


class RegistryError(Exception):
    """The registry did not hand over an account's credentials.

    The message names the account and the reason (for example the registry's
    refusal code). It never carries a credential.
    """


@dataclass(frozen=True)
class RegistryCredential:
    """The credentials of one account for one run.

    Printing it names the username only; the values stay out of every repr.
    """

    username: str = ""
    values: Mapping[str, str] = field(default_factory=dict, repr=False)
    # Where the registry says the credential belongs; empty when it does not say.
    host: str = ""
    protocol: str = ""


class CredentialRegistry(Protocol):
    """What the ingester needs from a connection registry."""

    def fetch(self, account: str, *, correlation_id: str) -> RegistryCredential:
        """The credentials of ``account`` for one run; raise RegistryError otherwise."""
        ...


def connect_ref(account: str) -> str:
    """The stored form of a validated ``${connect:<account>}`` reference."""
    if _ACCOUNT_RE.match(account) is None:
        raise ValueError(
            f"'{account}' is not a valid registry account; use letters, digits and . _ @ -"
        )
    return CONNECT_PREFIX + account


def is_connect_ref(value: str) -> bool:
    return value.startswith(CONNECT_PREFIX)


def connect_account(value: str) -> str:
    return value[len(CONNECT_PREFIX) :]


@dataclass
class SourceSecrets:
    """The resolved secret fields of one source, for one run."""

    values: dict[str, str] = field(default_factory=dict, repr=False)
    # Fields whose value came from the registry and must therefore stay off disk.
    from_registry: set[str] = field(default_factory=set)
    # The username of the registry account, when one field came from it. Kept
    # out of repr as well: for S3 it is the access key id.
    username: str = field(default="", repr=False)


def resolve_source_secrets(
    secret_refs: Mapping[str, str],
    environ: Mapping[str, str],
    registry: CredentialRegistry | None,
    *,
    correlation_id: str,
    host: str = "",
) -> SourceSecrets:
    """Resolve every secret field of a source: environment, store or registry.

    ``secret_refs`` maps field name to the stored reference, as
    ``_SourceBase.secret_env_names()`` returns it. Each registry account is
    fetched once, however many fields name it. ``host`` is the host the
    source connects to: a credential the registry binds to another host is
    refused, so an edited catalog cannot send it elsewhere.
    """
    from catalog.secrets import resolve_secret  # local: secrets imports this module

    secrets = SourceSecrets()
    fetched: dict[str, RegistryCredential] = {}
    for field_name, ref in secret_refs.items():
        if not is_connect_ref(ref):
            secrets.values[field_name] = resolve_secret(ref, environ)
            continue
        account = connect_account(ref)
        if registry is None:
            raise RegistryError(
                f"field '{field_name}' references registry account '{account}', but no "
                "connection registry is configured"
            )
        if account not in fetched:
            fetched[account] = registry.fetch(account, correlation_id=correlation_id)
        credential = fetched[account]
        if host and credential.host and credential.host.lower() != host.lower():
            raise RegistryError(
                f"registry account '{account}' belongs to host '{credential.host}', "
                f"not to '{host}'"
            )
        value_name = VALUE_NAMES.get(field_name, field_name)
        value = (
            credential.username
            if value_name == "username"
            else credential.values.get(value_name)
        )
        if not value:
            raise RegistryError(
                f"registry account '{account}' has no value '{value_name}' for field "
                f"'{field_name}'"
            )
        secrets.values[field_name] = value
        secrets.from_registry.add(field_name)
        if credential.username and not secrets.username:
            secrets.username = credential.username
    return secrets



def source_host(source: object) -> str:
    """The host a source connects to, when it has one."""
    host = getattr(source, "host", None)
    if isinstance(host, str) and host:
        return host
    for attribute in ("url", "endpoint"):
        value = getattr(source, attribute, None)
        if isinstance(value, str) and value:
            return urlsplit(value if "//" in value else f"//{value}").hostname or ""
    return ""
