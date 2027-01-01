"""Per-agent data identity (3.11.17).

One credential per instance makes every agent the same database user. A role
can name its own data identity in `acl.json`:

    "roles": {"analyst": {"data_identity": {
        "user": "svc_analyst", "secret_ref": "scrt:connectors:analyst",
        "tenant": "acme", "row_filter": {"region": ["EMEA"]}}}}

`ask --role analyst` binds the role for the duration of the ask, and a bridge
calls `credentials(instance_dir)` to open the connection AS THAT USER. The
secret is resolved through the vault (scrt/1Password/env) at call time and never
reaches the model, the menu or the ledger.
"""
import contextvars
from typing import Any, Dict, Optional

_ROLE: contextvars.ContextVar = contextvars.ContextVar(
    "neuralosd_role", default=None)
_TENANT: contextvars.ContextVar = contextvars.ContextVar(
    "neuralosd_tenant", default=None)
_SUBJECT: contextvars.ContextVar = contextvars.ContextVar(
    "neuralosd_subject", default=None)


class IdentityError(Exception):
    """A role's data identity cannot be resolved."""


def bind(role: Optional[str]):
    return _ROLE.set(role)


def unbind(token) -> None:
    _ROLE.reset(token)


class bound:
    """`with identity.bound(role):` for one ask."""

    def __init__(self, role: Optional[str]):
        self.role = role
        self.token = None

    def __enter__(self):
        self.token = bind(self.role)
        return self

    def __exit__(self, *exc):
        unbind(self.token)
        return False


def current_role() -> Optional[str]:
    return _ROLE.get()


def bind_tenant(tenant: Optional[str]):
    return _TENANT.set(tenant)


def current_tenant() -> Optional[str]:
    return _TENANT.get()


class tenant_scope:
    """`with identity.tenant_scope("acme"):` for one ask/request."""

    def __init__(self, tenant: Optional[str]):
        self.tenant = tenant
        self.token = None

    def __enter__(self):
        self.token = bind_tenant(self.tenant)
        return self

    def __exit__(self, *exc):
        _TENANT.reset(self.token)
        return False


def bind_subject(subject: Optional[str]):
    return _SUBJECT.set(subject)


def current_subject() -> Optional[str]:
    return _SUBJECT.get()


class subject_scope:
    def __init__(self, subject: Optional[str]):
        self.subject = subject
        self.token = None

    def __enter__(self):
        self.token = bind_subject(self.subject)
        return self

    def __exit__(self, *exc):
        _SUBJECT.reset(self.token)
        return False


def policy(instance_dir: str,
           role: Optional[str] = None) -> Optional[Dict[str, Any]]:
    import json
    import os

    role = role if role is not None else current_role()
    if not role:
        return None
    try:
        with open(os.path.join(instance_dir, "acl.json"),
                  encoding="utf-8") as fh:
            acl = json.load(fh)
    except (OSError, ValueError):
        return None
    spec = ((acl.get("roles") or {}).get(role) or {}).get("data_identity")
    return spec if isinstance(spec, dict) else None


def credentials(instance_dir: str,
                role: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The role's data user, secret, tenant and row filter — resolved now.

    `secret_ref` is a vault REFERENCE (`scrt:`, `op:` or `env:`), never a
    secret. A missing identity returns None so a bridge can fall back to its
    baked service credential; a bad one raises by name.
    """
    spec = policy(instance_dir, role)
    if spec is None:
        return None
    secret_ref = spec.get("secret_ref")
    secret = None
    if secret_ref:
        from .apisources import resolve_secret
        try:
            secret = resolve_secret(str(secret_ref))
        except Exception as exc:  # noqa: BLE001 — a broken ref is named
            raise IdentityError(
                f"role {role!r} secret_ref could not be resolved: {exc}")
    return {"role": role if role is not None else current_role(),
            "user": spec.get("user"),
            "secret": secret,
            "tenant": spec.get("tenant"),
            "row_filter": spec.get("row_filter")}
