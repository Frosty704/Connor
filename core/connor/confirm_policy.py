"""How a confirmation asks, decided in one place by its `kind` (hub.confirm_choice reads it).

Each kind belongs to a group the user understands ("PC commands", "Discord sends"), and each group
has a setting in `settings.confirm.<group>.mode` (connor/config.py Confirm):

* "ask"   - nothing happens until the user says yes; it gives up after the Ask wait
            (`settings.confirm.ask_timeout_s`, 90 s by default; a caller with its own wait keeps it);
* "soft"  - Go ahead unless I say no: it goes ahead by itself after `settings.confirm.soft_s`
            seconds unless the user says no (the button, a spoken "no" / "stop", or the VR panel);
* "never" - Don't ask: the action just runs. hub.confirm_choice still writes a log line (the kind
            only, never what it was).

Call sites only pass `kind`; they don't read these settings themselves. Kinds not listed here (a
user module's own, "generic") always ask. ASK_ONLY kinds always ask, whatever is saved: they are
too hard to undo to go ahead on a timer or without asking.

Some kinds belong to a module whose own setting decides *whether* to ask before it calls the hub:
an MCP server's Confirm (and so the foobar2000 playlist questions), and the Permissions select of
Hermes and the coding agent: for the requests the agent makes, for starting a coding task and for
Hermes asking Connor to change something (MODULE_DECIDES; Allow all = no question). When such a
kind reaches the hub, the module has already decided it asks, so the hub asks.

Core code: the kinds are plain strings, nothing here imports a module.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .config import CONFIRM_ASK_DEFAULT_S, CONFIRM_SOFT_DEFAULT_S, Confirm


@dataclass(frozen=True)
class Group:
    key: str                  # field of settings.confirm
    label: str                # what the Confirmations box calls it
    kinds: tuple[str, ...]    # hub.confirm kinds in this group


GROUPS: tuple[Group, ...] = (
    Group("pc_commands", "PC commands", ("shell", "close_app")),
    Group("discord_sends", "Discord sends", ("discord", "discord_image", "discord_bridge_start")),
)

# Decided by the module's own setting: each service asks only when that setting says so, so a
# kind of this set that arrives at the hub always asks. mcp_tool: the MCP server's Confirm;
# foobar: the foobar2000 server's Confirm; coding_permission, hermes_permission: the Permissions
# select of the coding agent and of Hermes (Allow all answers the agent's request without asking);
# coding_task_start, hermes_bridge: the same selects for starting a coding task and for Hermes asking
# Connor to set a reminder, use a tool that changes something or do a request (Allow all runs it
# without a question; the other two choices ask).
MODULE_DECIDES: frozenset[str] = frozenset({"mcp_tool", "foobar", "coding_permission", "hermes_permission",
                                            "coding_task_start", "hermes_bridge"})

# Shutting down / restarting the PC, killing processes, installing or removing modules and MCP
# packages, a Discord reply held back because it raises someone's safety, a model switch Hermes
# itself wants confirmed, and deleting a coding task's session: always asked, whatever
# settings.confirm or a Permissions select holds.
ASK_ONLY: frozenset[str] = frozenset({"power", "kill", "module_install", "module_uninstall", "mcp_install",
                                      "discord_safety", "hermes", "coding_task_delete"})

KIND_GROUP: dict[str, str] = {k: g.key for g in GROUPS for k in g.kinds}


def group_of(kind: str) -> str | None:
    """The settings.confirm group a kind belongs to; None = always asks."""
    if kind in ASK_ONLY:
        return None
    return KIND_GROUP.get(kind)


def section(core: Any) -> Confirm:
    """settings.confirm of a running core, or the defaults (tests, a hub without a core)."""
    try:
        cfg = core.settings.s.confirm
    except AttributeError:
        return Confirm()
    return cfg if isinstance(cfg, Confirm) else Confirm()


@dataclass(frozen=True)
class Policy:
    soft_s: float | None      # seconds before it goes ahead by itself; None = Ask (or never)
    ask_s: float              # how long an Ask waits
    never: bool = False       # Don't ask: it just runs

    @property
    def soft(self) -> bool:
        return self.soft_s is not None

    @property
    def mode(self) -> str:
        return "never" if self.never else "soft" if self.soft else "ask"


def policy(cfg: Confirm | None, kind: str) -> Policy:
    cfg = cfg if cfg is not None else Confirm()
    ask_s = float(getattr(cfg, "ask_timeout_s", CONFIRM_ASK_DEFAULT_S) or CONFIRM_ASK_DEFAULT_S)
    key = group_of(kind)
    g = getattr(cfg, key, None) if key else None
    mode = getattr(g, "mode", "ask") if g is not None else "ask"
    if mode == "never":
        return Policy(None, ask_s, True)
    if mode == "soft":
        return Policy(float(getattr(cfg, "soft_s", CONFIRM_SOFT_DEFAULT_S) or CONFIRM_SOFT_DEFAULT_S), ask_s)
    return Policy(None, ask_s)


# --------------------------------------------------------------------------- what is said
_SAY_YES_NO = re.compile(r"\s*say yes or no\.?\s*$", re.I)
_ALLOW = re.compile(r"\s*allow\?\s*$", re.I)


def _seconds(n: float) -> str:
    n = max(1, round(n))
    return f"{n} second{'' if n == 1 else 's'}"


def _recipient(detail: str) -> str:
    for line in (detail or "").splitlines():
        if line.lower().startswith("to:"):
            return line.split(":", 1)[1].strip()
    return ""


def _intent(question: str) -> str:
    """'Close the window?' -> 'close the window' (an acronym or name keeps its capital)."""
    q = question.strip().rstrip("?").strip()
    if len(q) > 1 and q[0].isupper() and not q[1].isupper():
        q = q[0].lower() + q[1:]
    return q


def soft_spoken(title: str, detail: str, spoken: str | None, soft: str | None, seconds: float) -> str:
    """The spoken line of a soft confirmation: what is about to happen and how to stop it, never a
    question that no longer needs an answer.

    soft: the caller's own soft line; "{seconds}" in it becomes the wait ("5 seconds"); without it
    the wait is added after. Otherwise it is built from the ask-mode `spoken` when that has one of
    the two usual shapes ("Do this? Say yes or no." / "Someone wants to do this. Allow?"), else from
    the title, plus the recipient from a "To:" line of the detail."""
    secs = _seconds(seconds)
    tail = f"Going ahead in {secs} unless you say stop."
    if soft:
        s = soft.strip()
        return s.replace("{seconds}", secs) if "{seconds}" in s else f"{s} {tail}"
    if spoken:
        s = spoken.strip()
        if _ALLOW.search(s):
            lead = _ALLOW.sub("", s).strip()
            if lead:
                return f"{lead if lead.endswith('.') else lead + '.'} {tail}"
        elif _SAY_YES_NO.search(s):
            q = _SAY_YES_NO.sub("", s).strip()
            if q.endswith("?") and "?" not in q[:-1]:
                return f"I'll {_intent(q)} in {secs} unless you say stop."
    what = _intent(title or "") or "go ahead"
    to = _recipient(detail)
    if to and f" to {to.lower()}" not in what.lower():
        what = f"{what} to {to}"
    return f"I'll {what} in {secs} unless you say stop."
