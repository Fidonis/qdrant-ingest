"""Secret references for the job catalog.

No credential value ever lives in ``jobs.yaml``. Every secret-typed field
accepts exactly the form ``${env:QI_SECRET_<NAME>}`` or, for an account of a
connection registry, ``${connect:<account>}`` (see ``catalog.connect``) — a literal in such a
field is a hard validation error, which makes the file commit-safe by
construction rather than by convention.

Only names matching ``QI_SECRET_[A-Z0-9_]+`` may be referenced. A manipulated
``jobs.yaml`` therefore cannot exfiltrate other process variables such as
``QI_QDRANT_API_KEY`` or ``QI_API_TOKEN``.
"""

import os
import re
from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import BeforeValidator

from catalog.connect import connect_account, connect_ref, is_connect_ref

_REF_RE = re.compile(r"^\$\{env:([A-Za-z0-9_]+)\}$")
_CONNECT_RE = re.compile(r"^\$\{connect:([^}]*)\}$")
_ALLOWED_NAME_RE = re.compile(r"^QI_SECRET_[A-Z0-9_]+$")


class SecretResolutionError(Exception):
    """A referenced secret variable is missing from the environment."""


def parse_secret_ref(value: Any) -> str:
    """Validate a ``${env:...}`` reference and return the environment name."""
    if not isinstance(value, str):
        raise ValueError("secret fields accept only a ${env:QI_SECRET_<NAME>} reference")
    connect = _CONNECT_RE.match(value.strip())
    if connect is not None:
        return connect_ref(connect.group(1))
    match = _REF_RE.match(value.strip())
    if match is None:
        raise ValueError(
            "literal credential values are not allowed in jobs.yaml; "
            "use ${env:QI_SECRET_<NAME>} and put the value into the environment, "
            "or ${connect:<account>} for an account of the connection registry"
        )
    name = match.group(1)
    if _ALLOWED_NAME_RE.match(name) is None:
        raise ValueError(
            f"'{name}' is not resolvable from jobs.yaml; "
            "only QI_SECRET_<NAME> variables may be referenced"
        )
    return name


# After validation the field holds the *environment variable name* (or
# ``connect:<account>`` for a registry reference), never the secret value
# itself. Resolution happens on use, via resolve_secret() or, for a source as a
# whole, catalog.connect.resolve_source_secrets().
SecretRef = Annotated[str, BeforeValidator(parse_secret_ref)]


def explain_missing(name: str, environ: Mapping[str, str]) -> str | None:
    """Why a referenced secret has no value, when the environment knows more than "not set".

    The environment may be layered over the secret store (``catalog.secret_store``), where the
    value can be stored but unreadable. A plain mapping has nothing to add and gets None, so
    the caller keeps its own wording.
    """
    explain = getattr(environ, "why_unavailable", None)
    detail = explain(name) if callable(explain) else None
    return detail if isinstance(detail, str) and detail else None


def resolve_secret(name: str, environ: Mapping[str, str] | None = None) -> str:
    """Return the secret value for a validated reference name."""
    if is_connect_ref(name):
        raise SecretResolutionError(
            f"registry account '{connect_account(name)}' is fetched per run, not from "
            "the environment"
        )
    env = os.environ if environ is None else environ
    value = env.get(name)
    if value is None or value == "":
        raise SecretResolutionError(
            explain_missing(name, env) or f"environment variable '{name}' is not set"
        )
    return value


def describe_secret_ref(name: str) -> dict[str, str]:
    """Where a validated reference is answered from, without its value."""
    if is_connect_ref(name):
        account = connect_account(name)
        return {"origin": "connect", "reference": f"${{connect:{account}}}", "account": account}
    return {"origin": "local", "reference": f"${{env:{name}}}"}
