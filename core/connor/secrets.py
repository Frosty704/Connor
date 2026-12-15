"""API keys live in Windows Credential Manager (via keyring), never in settings.json."""
from __future__ import annotations

import logging
import os

import keyring
from keyring.errors import KeyringError

log = logging.getLogger(__name__)

SERVICE = "Connor"

# name -> human label (shown in UI). Env var CONNOR_<NAME upper> overrides for dev/tests.
KNOWN = {
    "anthropic_api_key": "Anthropic API key",
    "deepseek_api_key": "DeepSeek API key (optional, for deepseek-flash / deepseek-v4-pro)",
    "openrouter_api_key": "OpenRouter API key (optional)",
    "opencode_go_api_key": "OpenCode Go API key (optional)",
    "opencode_zen_api_key": "OpenCode Zen API key (optional)",
    "moonshot_api_key": "Kimi (Moonshot) API key (optional)",
    "minimax_api_key": "MiniMax API key (optional)",
    "ollama_api_key": "Ollama cloud API key (optional)",
    "azure_speech_key": "Azure Speech key",
    "azure_speech_region": "Azure Speech region (e.g. eastus)",
    "elevenlabs_api_key": "ElevenLabs API key (optional)",
    "brave_api_key": "Brave Search API key (optional)",
}
BUILTIN = frozenset(KNOWN)
OWNERS: dict[str, str] = {}      # secret name -> module id (secrets a module declared)


def register(name: str, label: str, owner: str = "") -> None:
    """Add a secret name (e.g. from a module's `secrets`) so the Keys tab lists it and
    `set` accepts it. Labels of built-in names are kept."""
    if not name or not name.replace("_", "").isalnum():
        raise ValueError(f"bad secret name {name!r}")
    KNOWN.setdefault(name, label or name)
    if owner:
        OWNERS[name] = owner


def unregister(name: str) -> None:
    """Stop listing a module's secret (the stored value, if any, is kept: it then shows as
    'no longer used' and can be removed). Built-in names stay."""
    if name in BUILTIN:
        return
    KNOWN.pop(name, None)
    OWNERS.pop(name, None)


def prune(owner: str, keep: set[str] | frozenset[str]) -> list[str]:
    """Unregister every secret `owner` declared that isn't in `keep` (e.g. the key slots of a
    deleted server). -> the names removed."""
    gone = [n for n, o in OWNERS.items() if o == owner and n not in keep]
    for n in gone:
        unregister(n)
    return gone


def sync_owned(owner: str, wanted: dict[str, str]) -> bool:
    """Make `owner`'s listed secrets exactly `wanted` (name -> label): register new ones and
    unregister the rest (their stored values stay, shown as 'no longer used'). -> changed?"""
    before = {n: KNOWN.get(n) for n, o in OWNERS.items() if o == owner}
    for name, label in wanted.items():
        try:
            register(name, label, owner=owner)
        except ValueError:
            log.debug("skipping bad secret name %r", name)
    prune(owner, frozenset(wanted))          # (this module's own `set` shadows the builtin)
    return before != {n: KNOWN.get(n) for n, o in OWNERS.items() if o == owner}


def stored_names() -> list[str]:
    """Names of every secret Connor has stored in the Windows Credential Manager (service
    SERVICE), whether or not anything still uses it. Empty where that can't be listed."""
    try:
        import win32cred
    except ImportError:                       # pragma: no cover - non-Windows
        return []
    out: list[str] = []
    try:
        for c in win32cred.CredEnumerate(None, 0) or []:
            target, user = str(c.get("TargetName") or ""), str(c.get("UserName") or "")
            if target.endswith("@" + SERVICE):
                out.append(target[: -len(SERVICE) - 1])
            elif target == SERVICE and user:  # keyring keeps the first name under the bare service
                out.append(user)
    except Exception as e:                    # pragma: no cover - credential store unavailable
        log.debug("listing stored secrets failed: %s", e)
    return [n for n in dict.fromkeys(out) if n and n.replace("_", "").isalnum()]


def get(name: str) -> str | None:
    env = os.environ.get(f"CONNOR_{name.upper()}")
    if env:
        return env
    try:
        return keyring.get_password(SERVICE, name) or None
    except KeyringError as e:  # pragma: no cover
        log.warning("keyring read failed for %s: %s", name, e)
        return None


def set(name: str, value: str | None) -> None:  # noqa: A001 - module-level API
    if name not in KNOWN and (value or name not in stored_names()):
        raise KeyError(f"unknown secret {name!r}")      # leftovers can only be removed
    if value:
        keyring.set_password(SERVICE, name, value.strip())
    else:
        try:
            keyring.delete_password(SERVICE, name)
        except keyring.errors.PasswordDeleteError:
            pass


def status() -> dict[str, dict]:
    """Which secrets are configured (never returns the values)."""
    out = {}
    for name, label in KNOWN.items():
        v = get(name)
        hint = None
        if v and name != "azure_speech_region":
            hint = "…" + v[-4:]
        elif v:
            hint = v
        out[name] = {"label": label, "set": bool(v), "hint": hint}
        if name in OWNERS:
            out[name]["module"] = OWNERS[name]
    for name in stored_names():               # stored, but nothing uses it any more
        if name in out:
            continue
        v = get(name)
        if v:
            out[name] = {"label": "No longer used", "set": True, "hint": "…" + v[-4:], "leftover": True}
    return out
