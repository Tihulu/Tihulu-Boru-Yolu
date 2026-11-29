"""Owner-only secret store for provider credentials (Gate 2, opt-in).

The vault (``boru.auth.tokens``) records *that a handle exists* — provider,
account, scopes, expiry, security level — and deliberately never a secret.  This
module is the other half, and it is **opt-in** because it is the only place in
Boru that writes a credential to a file:

* one file per handle, in an owner-only directory beside the vault;
* ``0600``, written atomically (``mkstemp`` → ``chmod`` → ``os.replace``);
* the secret is returned only by ``read``, which a provider calls once per
  request; no list, status or to_dict path ever carries it;
* ``revoke`` unlinks the file, and a revoked handle reads as absent.

``AGENTS.md`` sanctions an "approved local secrets store" for provider keys; this
is that store, and it is deliberately separate from the handle registry so the
auditable metadata and the secret never share a file.
"""
from __future__ import annotations

import os
import stat
import tempfile
from typing import List

from ..errors import ConfigurationError

#: A credential is bounded: a megabyte of key material is not a key.
MAX_SECRET_CHARS = 8192

#: The directory name, inside the owner-only vault directory.
SECRETS_DIRNAME = "secrets"


def _directory(vault_dir: str) -> str:
    """The owner-only secrets directory, created on first use."""
    if not isinstance(vault_dir, str) or not vault_dir.strip():
        raise ConfigurationError("vault directory must be a bounded non-empty string")
    path = os.path.join(vault_dir, SECRETS_DIRNAME)
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o700)
    os.chmod(path, 0o700)
    current = stat.S_IMODE(os.stat(path).st_mode)
    if current & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigurationError("secrets directory must be owner-only")
    return path


def _path_for(vault_dir: str, handle: str) -> str:
    handle = _check_handle(handle)
    return os.path.join(_directory(vault_dir), handle)


def _check_handle(handle: object) -> str:
    if not isinstance(handle, str) or not handle.strip():
        raise ConfigurationError("handle must be a bounded non-empty string")
    handle = handle.strip()
    if len(handle) > 128:
        raise ConfigurationError("handle must be at most 128 characters")
    # A handle is a file name: no separator, no traversal, no dot-only names.
    if "/" in handle or "\\" in handle or handle in (".", "..") or handle.startswith("."):
        raise ConfigurationError("handle must be an opaque identifier")
    return handle


def store(vault_dir: str, handle: str, secret: str) -> str:
    """Write a credential owner-only and return its handle - never the secret."""
    handle = _check_handle(handle)
    if not isinstance(secret, str) or not secret.strip():
        raise ConfigurationError("credential must be a bounded non-empty string")
    if len(secret) > MAX_SECRET_CHARS:
        raise ConfigurationError("credential exceeds the bounded length")
    directory = _directory(vault_dir)
    descriptor, temporary = tempfile.mkstemp(prefix="boru-secret-", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            target.write(secret.strip())
        os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(temporary, os.path.join(directory, handle))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return handle


def read(vault_dir: str, handle: str) -> str:
    """The credential for one handle, or a typed refusal.

    Called once per request by the provider that needs it.  Nothing caches it.
    """
    path = _path_for(vault_dir, handle)
    try:
        with open(path, "r", encoding="utf-8") as source:
            value = source.read()
    except OSError as exc:
        raise ConfigurationError("credential is not stored: " + handle) from exc
    if not value.strip():
        raise ConfigurationError("credential is empty")
    return value.strip()


def revoke(vault_dir: str, handle: str) -> str:
    """Unlink one credential; the handle then reads as absent."""
    path = _path_for(vault_dir, handle)
    try:
        os.unlink(path)
    except FileNotFoundError:
        raise ConfigurationError("credential is not stored: " + handle) from None
    return handle


def present(vault_dir: str, handle: str) -> bool:
    """True when a credential for this handle is on disk. Never reads it."""
    try:
        return os.path.isfile(_path_for(vault_dir, handle))
    except ConfigurationError:
        return False


def list_handles(vault_dir: str) -> List[str]:
    """Handle names only - never a credential, never its length."""
    try:
        directory = _directory(vault_dir)
    except ConfigurationError:
        return []
    return sorted(name for name in os.listdir(directory) if not name.startswith("."))
