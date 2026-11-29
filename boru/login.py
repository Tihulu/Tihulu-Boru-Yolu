"""Owner-run provider credential entry (Gate 2, local only).

This is the *local* surface through which an owner registers a model provider:
a bounded catalogue, a prompt that never echoes the secret, and the existing
owner-only token vault as the store.  Nothing here contacts a provider by
itself - registration is not inference, and an ``authenticated`` state is not an
entitlement.

What this deliberately is **not**:

* a browser "login with OpenAI/Gemini/Anthropic" session.  Those products'
  developer APIs are API-key based, and borrowing a browser session's cookies or
  tokens is exactly what ``AGENTS.md`` forbids ("no cookie/token scraping from
  ChatGPT, Gemini, Claude, Codex or OpenCode").  Every entry here uses the
  provider's **official** credential method.
* a cloud call.  ``boru login`` writes a local record and stops.

Two storage shapes, because the two provider families read credentials
differently:

``--token-env NAME``
    Nothing is written.  The owner exports the key themselves and Boru records
    only the *name* of the variable holding it - the shape
    ``CloudProvider(api_key_env=...)`` already speaks.  The secret never touches
    the disk.
``--store-in-vault`` (opt-in)
    The secret is written to the owner-only vault (``0600``, sanitized handles,
    the value never returned by any read path).  This is the sanctioned store
    for a credential that must outlive the shell.
"""
from __future__ import annotations

import getpass
import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .auth.secrets import revoke as secrets_revoke
from .auth.secrets import store as secrets_store
from .auth.tokens import TokenVault
from .errors import ConfigurationError

#: How a provider's credential is actually obtained, per its own documentation.
METHOD_API_KEY = "api_key"
METHOD_LOCAL = "local"

#: Where a key is created, for each entry, so the owner is never sent hunting.
@dataclass(frozen=True)
class ProviderEntry:
    """One provider Boru can be configured against, and how to reach it."""

    provider_id: str
    display: str
    region: str
    method: str
    endpoint: str
    docs: str
    key_url: str
    env_hint: str
    models: Tuple[str, ...]
    local: bool = False

    def describe(self) -> Dict[str, Any]:
        """A bounded, secret-free description for the CLI and the dashboard."""
        return {
            "provider": self.provider_id,
            "display": self.display,
            "region": self.region,
            "method": self.method,
            "endpoint": self.endpoint,
            "docs": self.docs,
            "key_url": self.key_url,
            "env_hint": self.env_hint,
            "models": list(self.models),
            "local": self.local,
            "note": ("local endpoint; no credential leaves this host" if self.local
                     else "API key from the provider's own console; no browser session"),
        }


#: The catalogue.  Every non-local entry is the provider's official developer
#: API, which is API-key based for all of them.  Chinese-market providers are
#: included because the owner asked for them, and they use the same method.
PROVIDERS: Tuple[ProviderEntry, ...] = (
    # -- international -----------------------------------------------------
    ProviderEntry("openai", "OpenAI", "US", METHOD_API_KEY,
                  "https://api.openai.com/v1",
                  "https://platform.openai.com/docs/api-reference",
                  "https://platform.openai.com/api-keys",
                  "OPENAI_API_KEY", ("gpt-4o", "gpt-4o-mini")),
    ProviderEntry("anthropic", "Anthropic", "US", METHOD_API_KEY,
                  "https://api.anthropic.com/v1",
                  "https://docs.anthropic.com/en/api",
                  "https://console.anthropic.com/settings/keys",
                  "ANTHROPIC_API_KEY", ("claude-3-5-sonnet-latest", "claude-3-5-haiku-latest")),
    ProviderEntry("google", "Google Gemini", "US", METHOD_API_KEY,
                  "https://generativelanguage.googleapis.com/v1beta",
                  "https://ai.google.dev/gemini-api/docs",
                  "https://aistudio.google.com/apikey",
                  "GEMINI_API_KEY", ("gemini-1.5-pro", "gemini-1.5-flash")),
    ProviderEntry("mistral", "Mistral AI", "EU", METHOD_API_KEY,
                  "https://api.mistral.ai/v1",
                  "https://docs.mistral.ai/api/",
                  "https://console.mistral.ai/api-keys",
                  "MISTRAL_API_KEY", ("mistral-large-latest", "mistral-small-latest")),
    ProviderEntry("groq", "Groq", "US", METHOD_API_KEY,
                  "https://api.groq.com/openai/v1",
                  "https://console.groq.com/docs/api-reference",
                  "https://console.groq.com/keys",
                  "GROQ_API_KEY", ("llama-3.1-70b-versatile", "mixtral-8x7b-32768")),
    # -- Chinese market (same official API-key method) ----------------------
    ProviderEntry("deepseek", "DeepSeek", "CN", METHOD_API_KEY,
                  "https://api.deepseek.com/v1",
                  "https://api-docs.deepseek.com/",
                  "https://platform.deepseek.com/api_keys",
                  "DEEPSEEK_API_KEY", ("deepseek-chat", "deepseek-reasoner")),
    ProviderEntry("moonshot", "Moonshot (Kimi)", "CN", METHOD_API_KEY,
                  "https://api.moonshot.cn/v1",
                  "https://platform.moonshot.cn/docs/api/chat",
                  "https://platform.moonshot.cn/console/api-keys",
                  "MOONSHOT_API_KEY", ("moonshot-v1-8k", "moonshot-v1-128k")),
    ProviderEntry("zhipu", "Zhipu AI (GLM)", "CN", METHOD_API_KEY,
                  "https://open.bigmodel.cn/api/paas/v4",
                  "https://open.bigmodel.cn/dev/api",
                  "https://open.bigmodel.cn/apikey",
                  "ZHIPU_API_KEY", ("glm-4-plus", "glm-4-air")),
    ProviderEntry("qwen", "Alibaba Qwen (DashScope)", "CN", METHOD_API_KEY,
                  "https://dashscope.aliyuncs.com/compatible-mode/v1",
                  "https://help.aliyun.com/zh/model-studio/developer-reference/",
                  "https://bailian.console.aliyun.com/#/api-key",
                  "DASHSCOPE_API_KEY", ("qwen-plus", "qwen-turbo")),
    ProviderEntry("minimax", "MiniMax", "CN", METHOD_API_KEY,
                  "https://api.minimax.chat/v1",
                  "https://platform.minimaxi.com/document/",
                  "https://platform.minimaxi.com/user-center/basic-information",
                  "MINIMAX_API_KEY", ("MiniMax-Text-01", "abab6.5-chat")),
    ProviderEntry("baidu", "Baidu Qianfan (ERNIE)", "CN", METHOD_API_KEY,
                  "https://qianfan.baidubce.com/v2",
                  "https://cloud.baidu.com/doc/qianfan-api/index.html",
                  "https://console.bce.baidu.com/qianfan/ais/console/apiKey",
                  "QIANFAN_API_KEY", ("ernie-4.0-8k", "ernie-speed-128k")),
    ProviderEntry("yi", "01.AI (Yi)", "CN", METHOD_API_KEY,
                  "https://api.lingyiwanwu.com/v1",
                  "https://platform.lingyiwanwu.com/docs",
                  "https://platform.lingyiwanwu.com/apikeys",
                  "YI_API_KEY", ("yi-large", "yi-medium")),
    # -- local ---------------------------------------------------------------
    ProviderEntry("jan", "Jan (local)", "local", METHOD_LOCAL,
                  "http://127.0.0.1:1337/v1",
                  "https://jan.ai/docs",
                  "local install: https://jan.ai/download",
                  "JAN_API_KEY", ("<the model you loaded>",), local=True),
    ProviderEntry("mock", "Mock (offline synthetic)", "local", METHOD_LOCAL,
                  "loopback-free: no network at all",
                  "docs/BORU_CORE.md",
                  "no credential required",
                  "MOCK_API_KEY", ("mock-text-v1",), local=True),
)

#: The bounded handle prefix, so a vault handle is recognisably ours.
HANDLE_PREFIX = "prov-"

#: A handle names a credential, never carries it.
MAX_HANDLE_CHARS = 128


def catalogue() -> List[Dict[str, Any]]:
    """Every provider Boru can be configured against, secret-free."""
    return [entry.describe() for entry in PROVIDERS]


def find(provider_id: Any) -> ProviderEntry:
    """Look one entry up by its bounded id, or refuse with a typed error."""
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise ConfigurationError("provider must be a bounded non-empty string")
    wanted = provider_id.strip().lower()
    for entry in PROVIDERS:
        if entry.provider_id == wanted:
            return entry
    raise ConfigurationError(
        "unknown provider: " + wanted + " (see 'boru login --list')")


def vault_dir_for(state_dir: Optional[str]) -> str:
    """The owner-only vault directory, beside the state directory."""
    base = state_dir or os.path.join(os.path.expanduser("~"), ".local", "state",
                                     "tihulu-boru")
    path = os.path.join(base, "vault")
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _handle_for(provider_id: str, account: str) -> str:
    """A bounded, opaque handle.  The secret is never part of it."""
    import hashlib

    digest = hashlib.sha256((provider_id + "\x00" + account).encode("utf-8")).hexdigest()[:16]
    handle = HANDLE_PREFIX + provider_id + "-" + digest
    return handle[:MAX_HANDLE_CHARS]


def _bounded_account(account: Any) -> str:
    if not isinstance(account, str) or not account.strip():
        raise ConfigurationError("account must be a bounded non-empty string")
    text = account.strip()
    if len(text) > 64:
        raise ConfigurationError("account must be at most 64 characters")
    return text


def prompt_secret(provider: ProviderEntry, *, input_fn=getpass.getpass) -> str:
    """Read a credential without ever echoing it.

    ``getpass`` is the injectable seam so the tests can drive the same path an
    owner drives.  An empty answer is a refusal, never an empty credential.
    """
    prompt = ("API key for {} ({}): ".format(provider.display, provider.key_url))
    try:
        value = input_fn(prompt)
    except Exception as exc:  # noqa: BLE001 - getpass raises on a non-tty read
        raise ConfigurationError("credential could not be read: "
                                 + type(exc).__name__) from exc
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError("no credential entered; nothing was written")
    return value.strip()


def save(vault_dir: str, provider_id: str, account: str, secret: str,
         *, expires_at: Optional[float] = None) -> str:
    """Register a credential and return its handle - never the credential.

    Two writes, deliberately separate: the *handle registry* (auditable
    metadata, never a secret) and the *secret store* (owner-only, one file per
    handle, never listed or serialised).  Keeping them apart means the metadata
    an owner reviews never carries the value, and the value is never readable
    through a listing.
    """
    provider = find(provider_id)
    if provider.local:
        raise ConfigurationError(provider.provider_id + " is a local provider; "
                                  "it takes no credential")
    if not isinstance(secret, str) or not secret.strip():
        raise ConfigurationError("credential must be a bounded non-empty string")
    account = _bounded_account(account)
    handle = _handle_for(provider.provider_id, account)
    vault = TokenVault(vault_dir)
    vault.register(handle, provider=provider.provider_id, account=account,
                   scopes=("model_inference",), expires_at=expires_at,
                   security_level="UNKNOWN")
    secrets_store(vault_dir, handle, secret)
    return handle


def status(vault_dir: str) -> List[Dict[str, Any]]:
    """Every stored handle and its state - never a credential."""
    vault = TokenVault(vault_dir)
    rows = []
    for handle in vault.list():
        rows.append({
            "handle": handle["handle"],
            "provider": handle["provider"],
            "account": handle["account"],
            "security_level": handle["security_level"],
            "expires_at": handle["expires_at"],
        })
    return rows


def revoke(vault_dir: str, handle: str) -> str:
    """Revoke one handle *and* unlink its credential.

    Revoking only the handle registry left the credential on disk, so a provider
    reading that handle still authenticated after the owner revoked it - the
    same revocation gap the receipt audit found (audit round 3, D6).  The
    registry entry stays as a tombstone, and the secret is gone.
    """
    if not isinstance(handle, str) or not handle.strip():
        raise ConfigurationError("handle must be a bounded non-empty string")
    handle = handle.strip()
    vault = TokenVault(vault_dir)
    state = vault.revoke(handle)
    try:
        secrets_revoke(vault_dir, handle)
    except ConfigurationError:
        # A handle whose secret was never stored still revokes cleanly.
        pass
    return state


def config_snippet(provider_id: str, *, env_name: Optional[str] = None,
                   vault_handle: Optional[str] = None) -> Dict[str, Any]:
    """The ``ProviderConfig`` JSON for this provider, ready to paste.

    Exactly one of ``env_name`` or ``vault_handle`` is set, so a config always
    names *how* to read the credential rather than carrying it.
    """
    provider = find(provider_id)
    if bool(env_name) == bool(vault_handle):
        raise ConfigurationError("name exactly one of env_name or vault_handle")
    entry: Dict[str, Any] = {
        "kind": "cloud" if not provider.local else provider.provider_id,
        "local_model_ids": list(provider.models),
    }
    if env_name:
        entry["api_key_env"] = env_name
    if vault_handle:
        entry["vault_handle"] = vault_handle
    return entry


def emit(payload: Any) -> None:
    """Print a bounded, secret-free JSON block."""
    import sys

    sys.stdout.write(json.dumps(payload, sort_keys=True, indent=2) + "\n")
