"""Service "hermes": hands requests to the Hermes agent over ACP (connor/acp.py), one at a time.

`hermes-acp.exe` is a thin viewer: turns, tools and memory run inside Hermes's gateway, so
- the gateway is checked first (gateway_state.json). A viewer started without one would try to
  start it, and that can't work from inside Connor's job object. Connor says so instead.
- a turn outlives the viewer, so stopping means sending session/cancel, not closing the pipe.

One long-lived process, one session. The id is saved and picked up again with session/load; a
fresh session starts every day (NEW_SESSION_EVERY), because Hermes trims a session only near 500k tokens.

Profiles. `profile` picks a named Hermes profile; empty is the default one. The profile decides
where config.yaml and state.db are, but the gateway is shared: one host gateway serves every
profile, so its gateway_state.json stays in the default home and is read for `served_profiles`.

Terminal and code execution. Hermes's own approvals, not the client, decide on shell commands, so
no permission policy here can stop them. What does stop them is the session's toolset, which
Hermes freezes when the session is created. ACP's session/new can't name toolsets, but Hermes's
official CLI can: `hermes chat --source acp -t <toolsets>` creates an ACP session with exactly
those tools (no model call), and session/load then attaches this connection to it. After every
load `/tools` (also no model call) is read back; if a forbidden tool shows up, or the list can't
be read, nothing is sent. With the default profile it never falls back to an ordinary session. A
named profile may have dropped the tools in its own `platform_toolsets.acp`, so there a plain
session is tried when the CLI can't make one, and the same read-back decides.

The browser can't be a separate safe option. browser_exec runs model-written Python on the PC, and
Hermes offers it only to a session holding the `terminal` tool, so a session with a browser always
has a shell. allow_browser therefore narrows a terminal-on session and never widens a terminal-off
one (`_shape`): "none", "no_browser" (read back: no browser_exec) or "full" (a plain session).

The model. `default_model` holds a value from the session's list and stays until changed: by the
picker or by voice (`set_model`, hermes_set_model). It is set after the session's tool read-back
and before its first prompt, again on every request, so new sessions and restarts keep it. Empty
never touches the session. Hermes answers a guarded pick with a permission request (toolCallId
`model-confirm-...`), which always asks: kind "hermes", outside the Permissions policy and the
soft Confirmations mode. A pick during a running turn lands on the next one, and may be confirmed
or refused only then, with no task running. Models are compared by exact value when applying a
saved one: a list that lost it gets one note and Hermes's own setting, and the choice is kept,
because the list shrinks to a single row whenever Hermes can't read its inventory.

Hub commands: hermes.status, .cancel, .new_session {delete?}, .check, .models {refresh?},
.connect_plan, .connect {confirmed} (and those of bridge.py). Event: hermes_task.update {card data}
(throttled).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ... import paths, winproc
from ...acp import ACPConnection, ACPError, AgentGone
from ...speakable import first_sentence, looks_like_question, speakable
from ... import names
from . import clean
from . import models as M
from .settings import IDLE_CLOSE_MINUTES, MAX_RESULT_CHARS, NEW_SESSION_EVERY

log = logging.getLogger(__name__)

CARD = "hermes_task"
ACTIVE = ("starting", "working", "needs_permission")
READ_KINDS = ("read", "search", "fetch", "think")
UPDATE_EVERY_S = 0.4
PERSIST_EVERY_S = 20.0
CANCEL_WAIT_S = 10.0
STOP_WAIT_S = 2.0
SAVE_NOTE = ("Save screenshots and other files you make in {folder}, with clear names, and give the full path in your "
             "reply. Save elsewhere only if the request names another place.")
FOLLOW_WAIT_S = 180.0      # how long a finished job waits for Connor to be free
FOLLOW_POLL_S = 1.0
MAX_CHAIN = 3              # follow-ups in a row: a job started from one can't go on forever
FOLLOW_UP = ("[From Connor's Hermes module, not the user.] Hermes finished the job you gave it earlier. Carry on with "
             "what the user asked: if steps are left, such as sending what it made to someone, do them now. If none "
             "are, tell the user the result briefly. Don't give Hermes the same job again.")
RESTRICTED_TIMEOUT_S = 45.0
LATE_QUIET_S = 3.0
MAX_TEXT = 8000
MAX_TOOLS_SHOWN = 30
# hermes-acp minus `terminal` and `code_execution`. `browser` is left out too: browser_exec runs
# model-written Python on the PC (browser_harness/run.py: exec(code, globals())), so Hermes offers
# it only to a session that has the `terminal` tool (model_tools.py: _rewrite_browser_exec).
TOOLSETS_NO_TERMINAL = "web,file,skills,memory,session_search,todo,delegation,vision,connections"
TOOLSETS_NO_BROWSER = TOOLSETS_NO_TERMINAL + ",terminal,code_execution"
FORBIDDEN_NO_TERMINAL = ("terminal", "process_manage", "execute_code", "browser_exec")
FORBIDDEN_NO_BROWSER = ("browser_exec",)
SHAPES = {"none": (TOOLSETS_NO_TERMINAL, FORBIDDEN_NO_TERMINAL), "no_browser": (TOOLSETS_NO_BROWSER, FORBIDDEN_NO_BROWSER)}
SESSION_LINE = re.compile(r"Session:\s*([A-Za-z0-9_.:-]{8,})")
TERMINAL_IDS = ("WT_SESSION", "TERM_SESSION_ID", "TMUX_PANE", "KITTY_WINDOW_ID", "WEZTERM_PANE", "ZELLIJ_PANE_ID")

NOT_RUNNING = "Hermes isn't running, so nothing was sent. Start Hermes and ask again."
NOT_INSTALLED = "Hermes isn't installed where Connor expects it. Check the folder in the Advanced tab."
NO_PROFILE = "There's no Hermes profile called {name}. Check the name in the Advanced tab."
NOT_SERVED = "Hermes is running but isn't serving the profile {name} yet, so nothing was sent. Try again in a minute."
PARKED = "The Hermes profile {name} is parked, so nothing was sent. Start it from Hermes."
NO_BLOCK = "Connor couldn't confirm Hermes's limits for this session, so nothing was sent."
LOST_TURN = ("Hermes restarted during that job, so I can't tell whether it finished. It was not sent again. "
             "Start a new Hermes session to carry on.")
PREAMBLE = ("Requests here come from Connor, the user's voice assistant, often through speech recognition. Reply "
            "briefly in plain text: it may be read aloud. Don't contact or message anyone unless the request says "
            "so, leave the user's own chat apps alone and never start SteamVR.")
_SPOKEN_ACTION = {"edit": "edit a file", "delete": "delete a file", "move": "move a file", "read": "read a file",
                  "execute": "run a command", "fetch": "fetch something from the web", "search": "search for something"}


class HermesProblem(Exception):
    """A plain sentence for the user: why the request didn't go through."""


class ModelDeclined(Exception):
    """The owner said no, or didn't answer, when Hermes asked about a model: nothing changed."""


def _lost(detail: str) -> bool:
    """A turn the gateway lost in a restart: its outcome is unknown, so it must never be resent."""
    d = detail.lower()
    return any(k in d for k in ("unknown_execution", "outcome is unknown", "do not resend"))


class HermesTask:
    def __init__(self, text: str, turn_id: str | None) -> None:
        self.id = "hm_" + uuid.uuid4().hex[:10]
        self.task = text
        self.turn_id = turn_id
        self.status = "starting"
        self.raw = ""                            # the reply as it streams
        self.message = ""                        # the reply, cleaned once the turn ended
        self.tools: dict[str, dict] = {}
        self.permission: dict | None = None
        self.question = False
        self.error = ""
        self.usage: dict = {}
        self.model = ""                          # what the turn runs on: a pick made during it lands later
        self.started_ts = time.time()
        self.ended_ts: float | None = None
        self.card_id: str | None = None
        self.runner: asyncio.Task | None = None
        self.prompt_sent = False
        self.cancelling = False
        self.foreground = True                   # hermes_ask is still waiting for it
        self.follow = True                       # may start a follow-up turn when it finishes late
        self.chain = 0                           # follow-ups that led to this job
        self.dirty = False
        self.last_emit = 0.0
        self.last_persist = time.monotonic()
        self.emit_pending = False

    @property
    def running(self) -> bool:
        return self.status in ACTIVE

    def card_data(self) -> dict:
        tools = list(self.tools.values())
        return {"task_id": self.id, "task": self.task[:2000], "status": self.status, "running": self.running,
                "message": (self.message or clean.clean_reply(self.raw))[-MAX_TEXT:],
                "tools": [{"id": t["id"], "title": t["title"], "kind": t["kind"], "status": t["status"],
                           "auto": bool(t.get("auto"))} for t in tools[-MAX_TOOLS_SHOWN:]],
                "tools_total": len(tools), "permission": dict(self.permission) if self.permission else None,
                "question": self.question, "started_ts": self.started_ts, "ended_ts": self.ended_ts,
                "error": self.error, "usage": self.usage}


def _persist_default():
    async def persist(task_id: str, data: dict) -> bool:
        try:
            from ...agent import history
        except Exception:
            return False
        return await history.update_card_data(CARD, "task_id", task_id, data)
    return persist


class HermesService:
    name = "hermes"

    def __init__(self, ctx, persist=None) -> None:
        self.ctx = ctx
        self.core = ctx.core
        self.hub = ctx.hub
        self.task: HermesTask | None = None
        self.conn: ACPConnection | None = None
        self.attached: str | None = None         # session this connection is on
        self._conn_profile = ""                  # profile this connection's viewer was started for
        self.fresh = False                       # the next prompt is the session's first
        self.config_options: list[dict] = []
        self._known_options: list[dict] = []     # the last list seen, kept across restarts
        self._model_gone = ""                    # the saved model already reported as not offered
        self._model_declined: tuple[str, str] | None = None   # (session, model): don't ask again there
        self._switch: dict | None = None         # the set_config_option under way
        self._pick: dict | None = None           # a pick waiting for the turn's end
        self.hop_turns: set[str] = set()         # Connor turns that came from Hermes (bridge.py)
        self.follow_turns: dict[str, int] = {}   # follow-up turn -> how many led to it
        self._notes_sent: str | None = None      # settings.notes as this session last got them
        self.state: dict = {}
        self._persist = persist or _persist_default()
        self._lock = asyncio.Lock()
        self._model_lock = asyncio.Lock()
        self._loading = False
        self._probe: list[str] | None = None     # collects /tools output
        self._late: list[str] = []
        self._late_timer: asyncio.TimerHandle | None = None
        self._cli_job: winproc.Job | None = None
        self._last_used = 0.0
        self._gw: tuple[float, dict] = (0.0, {})
        self._stopped = False

    @property
    def cfg(self):
        return self.ctx.settings

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        c = self.ctx.command
        c("hermes.status")(lambda data, client: self.status_dict())
        c("hermes.cancel")(lambda data, client: self.cancel("user"))
        c("hermes.new_session")(lambda data, client: self.new_session(delete=bool((data or {}).get("delete"))))
        c("hermes.check")(lambda data, client: self.check())
        c("hermes.models")(lambda data, client: self.list_models(refresh=(data or {}).get("refresh") is True))
        c("hermes.connect_plan")(lambda data, client: self.connect_plan())
        c("hermes.connect")(lambda data, client: self.connect(confirmed=(data or {}).get("confirmed") is True))
        self.ctx.on_event(self._on_hub_event)
        self._restore()
        self._restore_models()
        self.ctx.spawn(self._watch(), name="hermes-watch")

    async def shutdown(self) -> None:
        """Before the module's tasks are cancelled: tell Hermes to stop, because a turn outlives
        the viewer. Bounded, so a quit never hangs on it."""
        self._stopped = True
        t = self.task
        if t is not None and t.running:
            t.error = t.error or "Stopped when Connor closed."
            t.cancelling = True
            self._drop_permission_prompt()
            await self._send_cancel()
            if t.runner is not None and not t.runner.done():
                await asyncio.wait({t.runner}, timeout=STOP_WAIT_S)

    async def stop(self) -> None:
        self._stopped = True
        t = self.task
        if t is not None and t.running:            # the runner was cancelled before it could finish
            t.error = t.error or "Stopped when Connor closed."
            self._finish(t, "cancelled")
            await self._persist_now(t)
        job, self._cli_job = self._cli_job, None
        if job is not None:
            job.kill_all()
        await self._close(grace=1.0)
        self._save_state()

    # ------------------------------------------------------------------ where Hermes is
    def home(self) -> Path:
        """The install root: the programs, and the one gateway's state file."""
        return Path(self.cfg.home) if self.cfg.home else Path(os.environ.get("LOCALAPPDATA") or "") / "hermes"

    def profile_home(self) -> Path:
        """Where the chosen profile keeps its own config.yaml, state.db, memory and skills."""
        return self.home() / "profiles" / self.cfg.profile if self.cfg.profile else self.home()

    def _acp_argv(self) -> list[str]:
        """hermes-acp.exe takes no -p, so a profile goes through hermes.exe."""
        if self.cfg.profile:
            return winproc.resolve_command(str(self.home() / "bin" / "hermes.exe"), ["-p", self.cfg.profile, "acp"])
        return winproc.resolve_command(str(self.home() / "bin" / "hermes-acp.exe"), [])

    def _profile_args(self) -> list[str]:
        """Always explicit: plain `hermes` follows a sticky `hermes profile use` and hermes-acp.exe
        doesn't, so without this the CLI and the viewer could land in different homes."""
        return ["-p", self.cfg.profile or "default"]

    def _cli_argv(self, *args: str) -> list[str]:
        return winproc.resolve_command(str(self.home() / "bin" / "hermes.exe"), [*self._profile_args(), *args])

    def workspace(self) -> Path:
        """A neutral folder for the session's cwd: no project, so no AGENTS.md or CLAUDE.md."""
        p = self.ctx.data_dir / "workspace"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @staticmethod
    def _read_gateway(path: Path) -> dict | None:
        """The state file of a live gateway, else None."""
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if d.get("gateway_state") == "running" and d.get("pid"):
                import psutil
                return d if psutil.pid_exists(int(d["pid"])) else None
        except (OSError, ValueError, TypeError):
            pass
        return None

    def gateway(self, fresh: bool = False) -> dict:
        """{"installed", "running", "problem"}. Cached for a few seconds.

        One host gateway serves every profile, and its single gateway_state.json is in the default
        home, naming them in `served_profiles`. A profile has its own file only when it runs a
        standalone gateway (`gateway.standalone: true`)."""
        now = time.monotonic()
        if not fresh and self._gw[1] and now - self._gw[0] < 4.0:
            return self._gw[1]
        name = self.cfg.profile
        program = "hermes.exe" if name else "hermes-acp.exe"
        out = {"installed": (self.home() / "bin" / program).exists() and self.profile_home().is_dir(),
               "running": False, "problem": ""}
        host = self._read_gateway(self.home() / "gateway_state.json")
        if not out["installed"]:
            out["problem"] = NO_PROFILE.format(name=name) if name and (self.home() / "bin" / program).exists() else NOT_INSTALLED
        elif not name:
            out["running"] = host is not None
        elif host is not None and name in (host.get("parked_profiles") or ()):
            out["problem"] = PARKED.format(name=name)
        elif host is not None and name in (host.get("served_profiles") or ()):
            out["running"] = True
        elif self._read_gateway(self.profile_home() / "gateway_state.json") is not None:
            out["running"] = True                  # a standalone gateway of its own
        elif host is not None:
            out["problem"] = NOT_SERVED.format(name=name)
        if not out["running"] and not out["problem"]:
            out["problem"] = NOT_RUNNING
        self._gw = (now, out)
        return out

    def _require_gateway(self) -> None:
        g = self.gateway(fresh=True)
        if not g["running"]:
            raise HermesProblem(g["problem"])

    # ------------------------------------------------------------------ saved session
    def _state_path(self) -> Path:
        return self.ctx.data_dir / "session.json"

    def _restore(self) -> None:
        try:
            d = json.loads(self._state_path().read_text(encoding="utf-8"))
            self.state = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            self.state = {}

    def _save_state(self) -> None:
        p = self._state_path()
        try:
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)
        except OSError:
            log.debug("saving the Hermes session failed", exc_info=True)

    @staticmethod
    def _period(every: str, now: float | None = None) -> str:
        t = time.localtime(now if now is not None else time.time())
        if every == "day":
            return time.strftime("%Y-%m-%d", t)
        if every == "week":
            return time.strftime("%Y-W%W", t)
        return "always"

    def _shape(self) -> str:
        """Which tools the session may have. Browser only counts with terminal and code on: Hermes
        has no browser without a shell, so "terminal off" must never depend on the browser setting."""
        if not self.cfg.allow_terminal:
            return "none"
        return "full" if self.cfg.allow_browser else "no_browser"

    def _stale(self) -> bool:
        """The saved session can't be reused: none yet, its period is over, it belongs to another
        profile, or it was created with other tool settings (a session's toolset can't be changed
        afterwards)."""
        st = self.state
        return not st.get("session_id") or st.get("shape") != self._shape() \
            or st.get("profile", "") != self.cfg.profile \
            or st.get("period") != self._period(NEW_SESSION_EVERY)

    def _mcp_servers(self) -> list[dict]:
        """The shim for this session only (no Hermes config change). The origin stops loops."""
        script = paths.ROOT / "scripts" / "connor_mcp.py"
        if not script.exists():
            return []
        return [{"name": "connor_task", "command": sys.executable, "args": [str(script)],
                 "env": [{"name": "CONNOR_MCP_ORIGIN", "value": "connor_task"}]}]

    # ------------------------------------------------------------------ connection + session
    async def _connect(self) -> ACPConnection:
        if self.conn is not None and self.conn.alive and self._conn_profile == self.cfg.profile:
            return self.conn
        await self._close()                        # a viewer is tied to the profile it started with
        try:
            argv = self._acp_argv()
        except (FileNotFoundError, ValueError):
            raise HermesProblem(NOT_INSTALLED) from None
        conn = ACPConnection(argv, env=winproc.child_env({}), cwd=str(self.workspace()), label="Hermes",
                             on_notification=self._on_notification, on_request=self._on_request,
                             on_exit=self._on_exit)
        await conn.start()
        self.conn, self.attached, self._conn_profile = conn, None, self.cfg.profile
        self._last_used = time.monotonic()         # or the idle watch closes it on its next pass
        return conn

    async def _close(self, grace: float = 3.0) -> None:
        conn, self.conn = self.conn, None
        self.attached = None
        if conn is not None:
            try:
                await conn.close(grace)
            except Exception:
                log.debug("closing Hermes failed", exc_info=True)

    def _on_exit(self, code: int | None, why: str) -> None:
        self.conn, self.attached = None, None
        self._status_changed()

    async def _ensure_session(self, apply_model: bool = True) -> str:
        """The session to prompt, created or loaded as needed, on the saved model unless told not
        to. Raises HermesProblem / ACPError."""
        async with self._lock:
            sid = await self._attach()
            self._remember_models()
            if apply_model:
                await self._apply_default_model(sid)
            return sid

    async def _attach(self) -> str:
        self._require_gateway()
        conn = await self._connect()
        if not self._stale():
            sid = str(self.state["session_id"])
            if self.attached == sid:
                return sid
            try:
                await self._load(conn, sid)
                self.state["usage"] = {}       # the counters start over on a load (seen live)
                self.fresh = bool(self.state.get("fresh"))   # made for a model list, never prompted
                return sid
            except ACPError as e:
                if isinstance(e, AgentGone):
                    raise
                log.info("loading the saved Hermes session failed, starting a new one: %s", e)
        return await self._new_session(conn)

    async def _new_session(self, conn: ACPConnection) -> str:
        if self._shape() == "full":
            sid = await self._plain_session(conn)
        else:
            try:
                sid = await self._create_restricted()
                await self._load(conn, sid)
            except HermesProblem:
                if not self.cfg.profile:
                    raise
                # A profile can drop these tools in its own `platform_toolsets.acp`; the CLI then
                # refuses a list naming more than the profile has. Only the read-back counts here,
                # so it is safe: a plain session that lists a terminal is refused all the same.
                if self.conn is None:
                    conn = await self._connect()
                sid = await self._plain_session(conn)
                self.attached = None
                await self._verify_tools(conn, sid)
                self.attached = sid
        self.state = {"session_id": sid, "shape": self._shape(), "profile": self.cfg.profile,
                      "period": self._period(NEW_SESSION_EVERY), "usage": {}, "fresh": True}
        self.fresh = True
        self._save_state()
        self._status_changed()
        return sid

    async def _plain_session(self, conn: ACPConnection) -> str:
        new = await conn.request("session/new", {"cwd": str(self.workspace()), "mcpServers": self._mcp_servers()},
                                 timeout=60)
        sid = str((new or {}).get("sessionId") or "")
        if not sid:
            raise ACPError("Hermes returned no session")
        self.config_options = list((new or {}).get("configOptions") or [])
        self.attached = sid
        return sid

    async def _load(self, conn: ACPConnection, sid: str) -> None:
        self._loading = True                       # the history replay isn't this turn's reply
        try:
            res = await conn.request("session/load", {"sessionId": sid, "cwd": str(self.workspace()),
                                                      "mcpServers": self._mcp_servers()}, timeout=120)
        finally:
            self._loading = False
        if (res or {}).get("configOptions"):
            self.config_options = list(res["configOptions"])
        if self._shape() != "full":
            await self._verify_tools(conn, sid)
        self.attached = sid

    async def _verify_tools(self, conn: ACPConnection, sid: str) -> None:
        """Read the session's real tool list back (answered without a model call)."""
        self._probe = []
        try:
            await conn.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "/tools"}]},
                               timeout=30)
            text = "".join(self._probe)
        except AgentGone:
            raise
        except ACPError as e:
            log.warning("reading Hermes's tool list failed: %s", e)
            raise HermesProblem(NO_BLOCK) from None
        finally:
            self._probe = None
        names = set(re.findall(r"[a-z][a-z0-9_]+", text))
        found = [n for n in SHAPES[self._shape()][1] if n in names]
        if found or "Available tools" not in text:
            log.warning("Hermes session refused: forbidden tools %s, list read: %s", found, "Available tools" in text)
            self.attached = None
            await self._close()                    # this connection is on a session that won't be used
            raise HermesProblem(NO_BLOCK)

    async def _create_restricted(self) -> str:
        try:
            short = await asyncio.wait_for(asyncio.to_thread(self._run_cli), RESTRICTED_TIMEOUT_S + 5)
        except asyncio.TimeoutError:
            short = ""
        if not short:
            raise HermesProblem(NO_BLOCK)
        for _ in range(10):
            sid = await asyncio.to_thread(self._find_session, short)
            if sid:
                return sid
            await asyncio.sleep(0.3)
        raise HermesProblem(NO_BLOCK)

    def _run_cli(self) -> str:
        """`hermes chat --source acp -t ...`: it makes the session, prints its id and then has no
        console to chat on. Connor only wants the session: the job ends the program right after."""
        try:
            argv = self._cli_argv("chat", "--source", "acp", "-t", SHAPES[self._shape()][0])
        except (FileNotFoundError, ValueError):
            return ""
        env = {k: v for k, v in winproc.child_env({"COLUMNS": "400"}).items() if k.upper() not in TERMINAL_IDS}
        job = self._cli_job = winproc.Job()
        try:
            proc = winproc.spawn(argv, env=env, cwd=str(self.workspace()), job=job, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            log.warning("starting the Hermes CLI failed: %s", e)
            job.close()
            return ""
        timer = threading.Timer(RESTRICTED_TIMEOUT_S, job.kill_all)
        timer.daemon = True
        timer.start()
        found = ""
        try:
            for raw in proc.stdout:
                m = SESSION_LINE.search(raw.decode("utf-8", "replace"))
                if m:
                    found = m.group(1)
                    break
        finally:
            timer.cancel()
            job.kill_all()
            try:
                proc.stdout.close()
                proc.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                pass
            job.close()
            self._cli_job = None
        return found

    def _find_session(self, short: str) -> str:
        """The banner shows the start of the id; the rest comes from Hermes's database, read-only."""
        db = self.profile_home() / "state.db"
        try:
            c = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=2.0)
        except sqlite3.Error:
            return ""
        try:
            rows = c.execute("SELECT id FROM sessions WHERE id = ? OR id LIKE ? ORDER BY started_at DESC LIMIT 2",
                             (short, f"local-{short}%")).fetchall()
        except sqlite3.Error as e:
            log.warning("reading Hermes's session list failed: %s", e)
            return ""
        finally:
            c.close()
        return str(rows[0][0]) if len(rows) == 1 else ""

    # ------------------------------------------------------------------ asking
    async def ask(self, text: str, turn_id: str | None = None) -> dict:
        """-> {"status", "message", "error"}: the finished reply, or status "working" when it runs
        past `wait_seconds` (it reports by itself then)."""
        text = str(text or "").strip()
        if not text:
            return {"status": "failed", "error": "What should Hermes do?"}
        cur = self.task
        if cur is not None and cur.running:
            return {"status": "busy", "error": "Hermes is still on the previous request. Wait for it or cancel it."}
        if self.state.get("lost") and not self._stale():
            return {"status": "lost", "error": LOST_TURN}
        t = self.task = HermesTask(text, turn_id)
        t.chain = self.follow_turns.get(turn_id or "", 0)
        try:
            self._require_gateway()
        except HermesProblem as e:
            t.error = str(e)
            self._finish(t, "failed")
            t.card_id = await self.ctx.card(CARD, t.card_data(), turn_id=turn_id)
            self._earcon()
            return {"status": "failed", "error": t.error}
        t.card_id = await self.ctx.card(CARD, t.card_data(), turn_id=turn_id)
        t.runner = self.ctx.spawn(self._run(t), name=f"hermes-{t.id}")
        self._changed()
        try:
            done, _ = await asyncio.wait({t.runner}, timeout=float(self.cfg.wait_seconds))
        except asyncio.CancelledError:             # barged in: the job goes on and reports by itself
            t.foreground = False
            t.follow = False                       # the user moved on: a notice, not a new turn
            if t.runner.done():
                self.ctx.spawn(self._announce(t))
            raise
        if not done:
            t.foreground = False
            return {"status": "working", "message": ""}
        return {"status": t.status, "message": t.message, "error": t.error, "question": t.question}

    async def _run(self, t: HermesTask) -> None:
        try:
            sid = await self._ensure_session()
            if t.cancelling:
                self._finish(t, "cancelled")
            else:
                await self._turn(t, sid)
        except HermesProblem as e:
            t.error = str(e)
            self._finish(t, "failed")
        except ACPError as e:
            log.warning("Hermes request failed: %s", e)
            t.error = "Connor couldn't reach Hermes."
            self._finish(t, "failed")
        except OSError as e:
            log.warning("Hermes request failed: %s", e)
            t.error = "Connor couldn't reach Hermes."
            self._finish(t, "failed")
        except asyncio.CancelledError:             # module stopping, or cancelled while it started
            await self._send_cancel()
            if t.running:
                self._finish(t, "cancelled")
            raise
        finally:
            self._last_used = time.monotonic()
            if t.running:
                self._finish(t, "cancelled")
        await self._conclude(t)

    async def _conclude(self, t: HermesTask) -> None:
        await self._persist_now(t)
        if t.status in ("failed", "unknown"):
            self._earcon()
        if not t.foreground and not await self._follow_up(t):
            await self._announce(t)

    def _connor_busy(self, agent: Any) -> bool:
        st = self.ctx.hub.state
        return bool(getattr(agent, "busy", False) or st.get("thinking") or st.get("speaking")
                    or st.get("hearing") or st.get("listening"))

    async def _follow_up(self, t: HermesTask) -> bool:
        """A job that outlived hermes_ask: the turn that asked for it has ended, and a tool result
        from it wouldn't reach later turns anyway. So its result starts a new turn, and Connor can
        finish what the user asked, such as sending what Hermes made. -> a turn was started.

        It waits for Connor to be free, because submit cancels a running turn and its speech. The
        result stays marked as data, exactly as when hermes_ask returns it."""
        if t.status != "done" or not t.follow or t.chain >= MAX_CHAIN:
            return False
        agent = self.ctx.service("agent")
        if agent is None:
            return False
        end = time.monotonic() + FOLLOW_WAIT_S
        while self._connor_busy(agent):
            if time.monotonic() >= end:
                log.info("Connor stayed busy, so the Hermes result goes out as a notice")
                return False
            await asyncio.sleep(FOLLOW_POLL_S)
        note = FOLLOW_UP + "\n" + clean.wrap_untrusted(t.message or "(no reply text)", MAX_RESULT_CHARS)
        if t.question:
            note += "\nHermes is asking something: ask the user, then send their answer with hermes_ask."
        turn_id = await agent.submit(note, source="hermes", shown=f"Hermes finished: {t.task[:80]}")
        self.follow_turns[turn_id] = t.chain + 1
        return True

    def _first_lines(self, task: str) -> str:
        """The prompt: the preamble on a session's first request, and the user's notes then and
        whenever they changed or haven't been sent yet (a session loaded after a restart)."""
        parts = [PREAMBLE] if self.fresh else []
        folder = self.save_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.warning("couldn't make the Hermes save folder: %s", e)
        notes = "\n".join([SAVE_NOTE.format(folder=folder), *self.cfg.notes])
        if self.fresh or notes != self._notes_sent:
            parts.append(f"Standing notes from the user, for this whole session:\n{notes}")
        self._notes_sent = notes
        return "\n\n".join([*parts, task])

    def save_dir(self) -> Path:
        custom = self.cfg.save_folder
        return Path(custom).expanduser() if custom else self.ctx.data_dir / "files"

    async def _turn(self, t: HermesTask, sid: str) -> None:
        text = self._first_lines(t.task)
        self.fresh = False
        if self.state.pop("fresh", None):
            self._save_state()
        self._pick = None                          # settled: _apply_default_model has just checked it
        t.model = self.model_name()
        t.status = "working"
        t.prompt_sent = True
        self._changed(force=True)
        conn = self.conn
        if conn is None:
            raise AgentGone("Hermes stopped")
        try:
            res = await conn.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
                                     timeout=None)
        except AgentGone:
            if t.cancelling:
                self._finish(t, "cancelled")
            else:
                t.error = "The connection to Hermes dropped. The job may still be finishing inside Hermes."
                self._finish(t, "failed")
            return
        except ACPError as e:
            detail = f"{e} {e.data or ''}"
            if _lost(detail):
                self.state["lost"] = True
                self._save_state()
                t.error = LOST_TURN
                self._finish(t, "unknown")
            elif t.cancelling:
                self._finish(t, "cancelled")
            else:
                log.warning("Hermes reported an error: %s", detail[:400])
                t.error = "Log in to Hermes first." if e.auth_required else "Hermes reported an error."
                self._finish(t, "failed")
            return
        res = res if isinstance(res, dict) else {}
        self._record_usage(t, res.get("usage"))
        stop = str(res.get("stopReason") or "end_turn")
        t.message = clean.clean_reply(t.raw)
        if stop == "cancelled" or t.cancelling:
            self._finish(t, "cancelled")
        elif stop == "refusal":
            t.error = "Hermes refused to continue."
            self._finish(t, "failed")
        else:
            t.question = looks_like_question(t.message)
            self._finish(t, "done")

    def _record_usage(self, t: HermesTask, usage: Any) -> None:
        cum = clean.counters(usage)
        if cum is None:
            return
        t.usage = clean.turn_usage(cum, self.state.get("usage"))
        self.state["usage"] = cum
        self._save_state()
        from ...usage import record
        record("hermes", t.model or self.model_name(), t.usage)

    def model_name(self) -> str:
        """The session's model without its provider. A model id can hold a colon of its own."""
        return M.bare(M.current(self.config_options), M.choices(self.config_options))

    # ------------------------------------------------------------------ the model
    def _models_path(self) -> Path:
        return self.ctx.data_dir / "models.json"

    def _restore_models(self) -> None:
        try:
            d = json.loads(self._models_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(d, dict):
            self._known_options = [o for o in d.get("options") or [] if isinstance(o, dict)]
            self._model_gone = str(d.get("gone") or "")

    def _save_models(self) -> None:
        p = self._models_path()
        try:
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"options": self._known_options, "gone": self._model_gone}, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(p)
        except OSError:
            log.debug("saving Hermes's model list failed", exc_info=True)

    def _remember_models(self) -> None:
        if M.option(self.config_options) is not None and self.config_options != self._known_options:
            self._known_options = list(self.config_options)
            self._save_models()

    def _live_options(self) -> list[dict]:
        live = self.conn is not None and self.conn.alive and self.attached
        return self.config_options if live and M.option(self.config_options) is not None else []

    def _set_gone(self, value: str) -> None:
        if self._model_gone != value:
            self._model_gone = value
            self._save_models()

    async def _send_model(self, sid: str, value: str) -> bool:
        """Set the session's model. -> it's in force now (False: it lands on the next turn). Raises
        ModelDeclined, or ACPError with nothing changed. Waits as long as a permission request may."""
        conn, opt = self.conn, M.option(self.config_options)
        if conn is None:
            raise AgentGone("Hermes stopped")
        if opt is None:
            raise ACPError("Hermes offers no model setting")
        async with self._model_lock:               # a saved model and a voice switch, one at a time
            self._switch = {"value": value, "declined": False}
            try:
                res = await conn.request("session/set_config_option",
                                         {"sessionId": sid, "configId": opt["id"], "value": value},
                                         timeout=self.hub.confirm_policy("hermes").ask_s + 30.0)
            except AgentGone:
                raise
            except ACPError as e:
                if self._switch["declined"] or "model_switch_cancelled" in f"{e} {e.data or ''}":
                    raise ModelDeclined() from None
                raise
            finally:
                switch, self._switch = self._switch, None
        if switch["declined"] or switch.get("refused"):
            raise ModelDeclined()
        read = (res or {}).get("configOptions")
        if isinstance(read, list) and read:                      # read back from Hermes
            now = M.current(read) == value
            # The turn can end between that reply and this line. What landed meanwhile is newer.
            if now or not switch.get("landed"):
                self.config_options = list(read)
        else:
            opt["currentValue"], now = value, True
        self._remember_models()
        self._status_changed()
        return now

    async def _apply_default_model(self, sid: str) -> None:
        """Before the first prompt. Whatever goes wrong here, the request goes on with what's set."""
        want = self.cfg.default_model
        if not want:
            return
        ch = M.choices(self.config_options)
        if not any(c["value"] == want for c in ch):
            if self._model_gone != want:
                self._set_gone(want)
                await self.ctx.notify("Hermes model", f"Hermes no longer offers {M.label(want)}, so it uses its own "
                                      "setting. The choice is kept in case it comes back.", level="warn")
            return
        self._set_gone("")
        if want == M.current(self.config_options) or self._model_declined == (sid, want):
            return
        try:
            await self._send_model(sid, want)
        except ModelDeclined:
            self._model_declined = (sid, want)
            await self.ctx.notify("Hermes model", f"The model didn't change: Hermes stays on "
                                  f"{M.label(M.current(self.config_options), ch)}.")
        except AgentGone:
            raise
        except ACPError as e:
            log.warning("couldn't set Hermes's model: %s", e)
            await self.ctx.notify("Hermes model", f"Hermes didn't take {M.label(want, ch)}, so it stays on "
                                  f"{M.label(M.current(self.config_options), ch)}.", level="warn")

    async def _settle_pick(self, refused: bool) -> None:
        """A pick made during a turn didn't land: the saved choice goes back to what it was."""
        p = self._pick
        if p is None or p.get("settled"):
            return
        p["settled"] = True
        if self.cfg.default_model == p["value"]:
            await self.ctx.update_settings({"default_model": p["previous"]})
        ch = M.choices(self.config_options)
        why = "Hermes refused it" if refused else "it wasn't approved"
        await self.ctx.notify("Hermes model", f"The model didn't change, because {why}: Hermes stays on "
                              f"{M.label(M.current(self.config_options), ch)}.")

    def _options_changed(self, config_options: Any) -> None:
        """Another surface changed something, or a pick landed at the end of a turn."""
        if not isinstance(config_options, list) or not config_options:
            return
        self.config_options = list(config_options)
        now, p = M.current(self.config_options), self._pick
        if p is not None and now == p["value"]:
            p["settled"] = True
        if self._switch is not None and now == self._switch["value"]:
            self._switch["landed"] = True
        self._remember_models()
        self._status_changed()

    def _model_info(self, options: list[dict]) -> dict:
        ch, want, cur = M.choices(options), self.cfg.default_model, M.current(options)
        return {"current": cur, "current_name": M.label(cur, ch) if cur else "", "default": want,
                "default_name": M.label(want, ch) if want else "",
                "default_offered": not want or not ch or any(c["value"] == want for c in ch)}

    async def list_models(self, refresh: bool = False) -> dict:
        """-> {choices, current, current_name, default, default_name, default_offered, live, problem}.
        Without refresh this never starts anything. Refresh attaches the session a request would
        use: its tool check runs, and no prompt reaches a model."""
        problem, opts = "", self._live_options()
        if not opts and refresh:
            try:
                await self._ensure_session(apply_model=False)
                opts = self._live_options()
            except HermesProblem as e:
                problem = str(e)
            except (ACPError, OSError) as e:
                log.warning("reading Hermes's models failed: %s", e)
                problem = "Connor couldn't reach Hermes."
        live = bool(opts)
        opts = opts or self._known_options
        return {"choices": M.choices(opts), "live": live, "problem": problem, **self._model_info(opts)}

    @staticmethod
    def model_labels(choices: list[dict], find: str | None = None) -> list[str]:
        shown = choices
        if find and str(find).strip():
            shown = [c for _, c in names.rank(str(find), choices, M.keys, limit=len(choices))]
        return [M.label(c["value"], choices) for c in shown]

    async def set_model(self, model: str | None, own_setting: bool = False) -> dict:
        """By voice: match the name against the session's list, switch, and keep it. -> {ok, message,
        declined?, options?}. Saved only once Hermes took it, so a no leaves everything as it was."""
        if own_setting:
            await self.ctx.update_settings({"default_model": ""})
            self._set_gone("")
            return {"ok": True, "message": "Hermes goes back to its own setting from its next new session."}
        q = str(model or "").strip()
        if not q:
            return {"ok": False, "message": "Say which model."}
        t = self.task
        problem, sid = "", self.attached
        if not (t is not None and t.running and sid):
            try:
                sid = await self._ensure_session(apply_model=False)
            except HermesProblem as e:
                problem, sid = str(e), None
            except (ACPError, OSError) as e:
                log.warning("reaching Hermes for a model switch failed: %s", e)
                problem, sid = "Connor couldn't reach Hermes.", None
        opts = self._live_options() if sid else self._known_options
        ch = M.choices(opts)
        if not ch:
            return {"ok": False, "message": problem or "Hermes doesn't list any models to choose from."}
        value, options = M.match(q, ch)
        if value is None:
            said = [M.label(c["value"], ch) for c in options]
            if said:
                return {"ok": False, "options": said, "message": names.did_you_mean(said, q, "Hermes model")}
            shown = self.model_labels(ch)
            more = f" and {len(shown) - 30} more" if len(shown) > 30 else ""
            return {"ok": False, "message": f"Hermes has no model called {q}. It has: {', '.join(shown[:30])}{more}."}
        name = M.label(value, ch)
        previous = self.cfg.default_model
        if sid is None:
            await self.ctx.update_settings({"default_model": value})
            return {"ok": True, "message": f"Saved. Hermes uses {name} from its next request. {problem}".strip()}
        if value == M.current(opts):
            await self.ctx.update_settings({"default_model": value})
            return {"ok": True, "message": f"Hermes is already on {name}, and it stays on it."}
        try:
            landed = await self._send_model(sid, value)
        except ModelDeclined:
            return {"ok": False, "declined": True,
                    "message": f"The model didn't change: Hermes stays on {M.label(M.current(self.config_options), ch)}."}
        except ACPError as e:
            log.warning("Hermes didn't take the model: %s", e)
            return {"ok": False, "message": f"Hermes didn't take {name}, so it stays on "
                                            f"{M.label(M.current(self.config_options), ch)}."}
        self._model_declined = None
        self._set_gone("")
        if not landed:                             # before anything can yield: the turn may end at any moment
            self._pick = {"value": value, "previous": previous, "settled": M.current(self.config_options) == value}
        await self.ctx.update_settings({"default_model": value})
        if landed:
            return {"ok": True, "message": f"Hermes now uses {name}, until you change it."}
        return {"ok": True, "message": f"Hermes is on a job, so {name} applies from its next turn. It stays until you change it."}

    def _finish(self, t: HermesTask, status: str) -> None:
        if not t.running and t.ended_ts:
            return
        t.message = t.message or clean.clean_reply(t.raw)
        t.status = status
        t.permission = None
        t.ended_ts = time.time()
        self._changed(force=True)

    async def _announce(self, t: HermesTask) -> None:
        """A job that outlived hermes_ask reports by itself. Failures are text and an earcon."""
        if t.status == "done":
            await self.ctx.notify("Hermes finished", t.message.strip()[:300])
            if t.question:
                await self.ctx.say("Hermes has a question.")
            else:
                await self.ctx.say(f"Hermes is done. {first_sentence(t.message)}".strip())
        elif t.status == "cancelled":
            await self.ctx.notify("Hermes request cancelled", t.error or t.task[:120])
        else:
            await self.ctx.notify("Hermes request failed", t.error or t.task[:120], level="warn")

    def _earcon(self) -> None:
        voice = self.ctx.service("voice")
        if voice is not None and hasattr(voice, "play_earcon"):
            try:
                voice.play_earcon("error")
            except Exception:
                log.debug("error earcon failed", exc_info=True)

    # ------------------------------------------------------------------ cancelling
    async def _send_cancel(self) -> None:
        conn, sid = self.conn, self.attached
        if conn is not None and sid:
            try:
                await conn.notify("session/cancel", {"sessionId": sid})
            except (ACPError, OSError):
                pass

    async def cancel(self, reason: str = "user") -> dict:
        t = self.task
        if t is None or not t.running:
            return {"ok": False, "message": "Hermes isn't working on anything."}
        t.cancelling = True
        self._drop_permission_prompt()
        if reason == "timeout":
            t.error = f"Stopped after {self.cfg.time_limit_minutes} minutes (time limit)."
        if not t.prompt_sent:                      # still connecting: nothing to cancel in Hermes yet
            if t.runner is not None:
                t.runner.cancel()
            return {"ok": True, "message": "Cancelled the Hermes request."}
        await self._send_cancel()
        for tc in t.tools.values():
            if tc["status"] in ("pending", "in_progress"):
                tc["status"] = "cancelled"
        self.ctx.spawn(self._force_stop(t), name=f"hermes-{t.id}-cancel")
        self._changed()
        return {"ok": True, "message": "Cancelling the Hermes request."}

    async def _force_stop(self, t: HermesTask) -> None:
        """Hermes answers the prompt with "cancelled"; if it doesn't, stop waiting for it."""
        await asyncio.sleep(CANCEL_WAIT_S)
        if t.running:
            await self._close()                    # fails the pending prompt: _turn finishes the task

    def _drop_permission_prompt(self) -> None:
        for cid, p in list(self.hub.confirms.items()):
            if p.kind in ("hermes_permission", "hermes"):
                self.hub.resolve_confirm(cid, False)

    def _on_hub_event(self, type: str, data: dict) -> None:
        # The stop button while hermes_ask is still waiting stops Hermes too. A job already running
        # in the background is left alone: stopping speech shouldn't end it.
        if type == "chat.cancelled":
            t = self.task
            if t is not None and t.running and t.foreground:
                self.ctx.spawn(self.cancel("user"))

    async def new_session(self, delete: bool = False) -> dict:
        """Leave the current session; the next request starts a fresh one. A lost turn stays
        unresolved in that old session, and nothing is sent again."""
        t = self.task
        if t is not None and t.running:
            return {"ok": False, "message": "Hermes is still working; cancel that first."}
        sid = self.state.get("session_id")
        note = "The next Hermes request starts a new session."
        if delete and sid:
            note += " " + await self._delete_session(str(sid))
        self.state = {}
        self.attached, self.fresh = None, False
        self._save_state()
        self._status_changed()
        return {"ok": True, "message": note}

    async def _delete_session(self, sid: str) -> str:
        """Hermes doesn't advertise session/delete today; the session then stays in its history."""
        try:
            self._require_gateway()
            conn = await self._connect()
        except (HermesProblem, ACPError, OSError):
            return "The old one stays in Hermes's history."
        if "delete" not in (conn.capabilities.get("sessionCapabilities") or {}):
            return "Hermes can't delete sessions, so the old one stays in its history."
        try:
            await conn.request("session/delete", {"sessionId": sid}, timeout=30)
            return "The old one was deleted."
        except ACPError as e:
            log.warning("deleting the Hermes session failed: %s", e)
            return "The old one stays in Hermes's history."

    # ------------------------------------------------------------------ agent -> client
    def _on_notification(self, method: str, params: dict) -> None:
        if method != "session/update":
            return
        u = params.get("update") or {}
        kind = u.get("sessionUpdate")
        if kind == "config_option_update":         # first: it can arrive during a load or the tool check
            self._options_changed(u.get("configOptions"))
            return
        if self._probe is not None:
            if kind == "agent_message_chunk":
                self._probe.append(_text(u.get("content")))
            return
        if self._loading:
            return
        t = self.task
        if kind == "agent_message_chunk":
            text = _text(u.get("content"))
            if (self._switch is not None or self._pick is not None) and M.is_pick_notice(text):
                if M.is_refused_notice(text):
                    if self._switch is not None:
                        self._switch["refused"] = True
                    else:
                        self.ctx.spawn(self._settle_pick(refused=True))
                return                             # not part of any reply: Connor says this itself
            if t is not None and t.running:
                t.raw = (t.raw + text)[-MAX_TEXT * 3:]
            elif text:
                self._on_late(text)                # e.g. a background subagent reporting back
                return
        elif kind in ("tool_call", "tool_call_update") and t is not None and t.running:
            self._tool(t, u)
        else:
            return
        self._changed()

    def _on_late(self, text: str) -> None:
        self._late.append(text)
        if self._late_timer is not None:
            self._late_timer.cancel()
        self._late_timer = asyncio.get_running_loop().call_later(
            LATE_QUIET_S, lambda: self.ctx.spawn(self._flush_late()))

    async def _flush_late(self) -> None:
        text, self._late, self._late_timer = clean.clean_reply("".join(self._late)), [], None
        t = self.task
        if not text or t is None:
            return
        t.message = f"{t.message}\n\n{text}".strip()[-MAX_TEXT:]
        self._changed(force=True)
        await self._persist_now(t)
        await self.ctx.notify("Hermes finished", text[:300])
        await self.ctx.say(f"Hermes has an update. {first_sentence(text)}".strip())

    def _tool(self, t: HermesTask, u: dict) -> dict:
        tid = str(u.get("toolCallId") or f"call{len(t.tools)}")
        tc = t.tools.get(tid)
        if tc is None:
            tc = t.tools[tid] = {"id": tid, "title": "", "kind": "other", "status": "pending", "files": [], "command": ""}
        if u.get("title"):
            tc["title"] = str(u["title"])[:300]
        if u.get("kind"):
            tc["kind"] = str(u["kind"])
        if u.get("status"):
            tc["status"] = str(u["status"])
        raw = u.get("rawInput")
        if isinstance(raw, dict) and raw.get("command"):
            tc["command"] = str(raw["command"])[:500]
        for loc in u.get("locations") or []:
            if isinstance(loc, dict) and loc.get("path") and str(loc["path"]) not in tc["files"]:
                tc["files"].append(str(loc["path"]))
        tc["title"] = tc["title"] or tc["kind"]
        return tc

    async def _on_request(self, method: str, params: dict) -> Any:
        if method == "session/request_permission":
            return await self._permission(params)
        if method == "elicitation/create":
            return {"action": "cancel"}            # Hermes asks in plain text; Connor relays that
        raise ACPError("method not found", -32601)

    async def _permission(self, params: dict) -> dict:
        """Connor's own policy for Hermes, whatever the coding agent's says. An unanswered request
        must pick a reject option: Hermes doesn't read "cancelled" as a no, and would keep waiting."""
        options = [o for o in (params.get("options") or []) if isinstance(o, dict) and o.get("optionId")]
        once = next((o for o in options if o.get("kind") == "allow_once"), None)
        # "allow_session" is a real session grant; Hermes's own "allow_always" is permanent: never that
        session = next((o for o in options if o.get("optionId") == "allow_session"), None)
        reject = next((o for o in options if o.get("kind") == "reject_once"), None) or \
            next((o for o in options if str(o.get("kind")).startswith("reject")), None) or \
            next((o for o in options if "deny" in str(o.get("optionId"))), None)

        def pick(o: dict | None) -> dict:
            return {"outcome": {"outcome": "selected", "optionId": o["optionId"]}} if o is not None \
                else {"outcome": {"outcome": "cancelled"}}

        if _asks_about_model(params):              # may come with no task running; never by policy
            return pick(once if await self._confirm_model(params, once is not None) else reject)
        t = self.task
        if t is None or not t.running or t.cancelling or self._stopped:
            return pick(reject)
        tc = self._tool(t, params.get("toolCall") or {})
        kind, policy = tc["kind"], self.cfg.permission_policy
        if once is not None and (policy == "allow_all" or (policy == "allow_reads" and kind in READ_KINDS)):
            tc["auto"] = True
            self._changed()
            return pick(once)
        lines = [f"Tool: {tc['title']}"]
        if tc["command"]:
            lines.append(f"Command: {tc['command']}")
        if tc["files"]:
            lines.append("Files:\n" + "\n".join(f"  {f}" for f in tc["files"][:12]))
        what = _SPOKEN_ACTION.get(kind, "use a tool")
        t.permission = {"title": f"Allow Hermes to {what}?", "tool": tc["title"], "kind": kind,
                        "files": tc["files"][:12], "command": tc["command"]}
        t.status = "needs_permission"
        self._changed(force=True)
        extra = {"id": "session", "label": "Allow for this session"} if session is not None else None
        try:
            choice = await self.hub.confirm_choice(
                t.permission["title"], "\n".join(lines), kind="hermes_permission",
                spoken=f"Hermes wants to {what}. Allow?", extra=extra)
        finally:
            t.permission = None
        if t.cancelling or not t.running or self._stopped:
            return pick(reject)
        t.status = "working"
        self._changed()
        if choice == "session" and session is not None:
            return pick(session)
        if choice == "yes" and once is not None:
            return pick(once)
        tc["status"] = "rejected"
        return pick(reject)

    async def _confirm_model(self, params: dict, can_allow: bool) -> bool:
        """Hermes's guarded-model question, always put to the owner: kind "hermes" never goes
        ahead on a timer, and the Permissions policy doesn't apply."""
        approved = False
        if can_allow and not self._stopped:
            tool = params.get("toolCall") or {}
            raw = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) else {}
            ch = M.choices(self.config_options)
            value = str((self._switch or self._pick or {}).get("value") or "")
            name = M.label(value, ch) if value else str(raw.get("model") or "another model").rsplit("/", 1)[-1]
            title = f"Switch Hermes to {name}?"
            detail = _text([c.get("content") for c in tool.get("content") or [] if isinstance(c, dict)])[:1500]
            t = self.task
            status = t.status if t is not None and t.running else ""
            if status:
                t.permission = {"title": title, "tool": name, "kind": "other", "files": [], "command": ""}
                t.status = "needs_permission"
                self._changed(force=True)
            try:
                approved = await self.hub.confirm_choice(
                    title, detail, kind="hermes",
                    spoken=f"Hermes asks before switching to {name}. Allow?") == "yes"
            finally:
                if status and t.running:
                    t.permission, t.status = None, status
                    self._changed(force=True)
        if not approved:
            if self._switch is not None:
                self._switch["declined"] = True
            else:
                await self._settle_pick(refused=False)
        return approved

    # ------------------------------------------------------------------ card updates
    def _changed(self, force: bool = False) -> None:
        t = self.task
        if t is None:
            return
        t.dirty = True
        now = time.monotonic()
        if force or now - t.last_emit >= UPDATE_EVERY_S:
            t.last_emit = now
            self._emit(t)
        elif not t.emit_pending:
            t.emit_pending = True
            asyncio.get_running_loop().call_later(UPDATE_EVERY_S, self._flush, t)
        self._status_changed()

    def _flush(self, t: HermesTask) -> None:
        t.emit_pending = False
        t.last_emit = time.monotonic()
        self._emit(t)

    def _emit(self, t: HermesTask) -> None:
        data = t.card_data()
        self.hub.emit_threadsafe("hermes_task.update", data)
        if t.dirty and time.monotonic() - t.last_persist >= PERSIST_EVERY_S:
            t.dirty, t.last_persist = False, time.monotonic()
            asyncio.ensure_future(self._persist(t.id, data))

    async def _persist_now(self, t: HermesTask) -> None:
        t.dirty, t.last_persist = False, time.monotonic()
        try:
            await self._persist(t.id, t.card_data())
        except Exception:
            log.exception("persisting the Hermes card failed")

    def _status_changed(self) -> None:
        mm = getattr(self.ctx, "manager", None)
        if mm is not None:
            mm.status_changed(self.ctx.module_id)

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(5)
            t = self.task
            now = time.time()
            if t is not None and t.running and not t.cancelling and \
                    now - t.started_ts > self.cfg.time_limit_minutes * 60:
                await self.cancel("timeout")
            elif (t is None or not t.running) and self.conn is not None and \
                    time.monotonic() - self._last_used > IDLE_CLOSE_MINUTES * 60:
                await self._close()
            self._status_changed()

    # ------------------------------------------------------------------ for the UI
    def module_status(self) -> tuple[str, str, str]:
        g = self.gateway()
        t = self.task
        if not g["installed"]:
            return "err", "Hermes not found", g["problem"]
        if t is not None and t.status == "needs_permission":
            return "warn", "Needs your OK", ""
        if t is not None and t.running:
            return "on", "Working", ""
        if not g["running"]:
            return "warn", "Hermes isn't running" if g["problem"] == NOT_RUNNING else "Profile not served", \
                g["problem"] if g["problem"] != NOT_RUNNING else "Connor doesn't start it. Open Hermes, then ask again."
        if self.state.get("lost"):
            return "warn", "Needs a new session", LOST_TURN
        return "on", "Ready", ""

    def status_dict(self) -> dict:
        t = self.task
        g = self.gateway()
        live = self._live_options()
        info = self._model_info(live or self._known_options)
        return {"installed": g["installed"], "gateway_running": g["running"], "problem": g["problem"],
                "profile": self.cfg.profile, "connected": bool(self.conn and self.conn.alive),
                "session": bool(self.state.get("session_id")), "lost": bool(self.state.get("lost")),
                "terminal": bool(self.cfg.allow_terminal), "browser": self._shape() == "full",
                "model": info["current_name"], "model_live": bool(live), "default_model": info["default"],
                "default_model_name": info["default_name"], "default_model_offered": info["default_offered"],
                "task": t.card_data() if t is not None else None}

    async def check(self) -> dict:
        """Start the viewer and ask what it is. No session, no model call."""
        try:
            self._require_gateway()
            conn = await self._connect()
        except HermesProblem as e:
            return {"ok": False, "message": str(e)}
        except (ACPError, OSError) as e:
            log.warning("Hermes check failed: %s", e)
            return {"ok": False, "message": "Connor couldn't reach Hermes."}
        info = conn.agent_info
        self._last_used = time.monotonic()
        return {"ok": True, "message": f"Connected to {info.get('title') or info.get('name') or 'Hermes'} "
                                       f"{info.get('version') or ''}".strip()}

    # ------------------------------------------------------------------ Connect Hermes to Connor
    def _mcp_add_args(self) -> list[str]:
        return ["mcp", "add", "connor", "--command", sys.executable, "--args",
                str(paths.ROOT / "scripts" / "connor_mcp.py")]

    def connected_in_config(self) -> bool:
        """Is there a `connor` entry under mcp_servers in the profile's config? (read only)"""
        try:
            text = (self.profile_home() / "config.yaml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        section = re.search(r"(?m)^mcp_servers:[ \t]*\n((?:[ \t#].*\n|[ \t]*\n)*)", text)
        return bool(section and re.search(r"(?m)^[ \t]+connor:", section.group(1)))

    def connect_plan(self) -> dict:
        flag = " ".join(["hermes", *self._profile_args()])
        where = f"the Hermes profile {self.cfg.profile}" if self.cfg.profile else "Hermes's default profile"
        return {"connected": self.connected_in_config(), "profile": self.cfg.profile,
                "command": " ".join([flag, *self._mcp_add_args()]),
                "what": (f"Adds a server named connor to the settings of {where}, using Hermes's official command. "
                         "Every session of that profile can then reach Connor, including ones from a messaging "
                         "platform you connect, so anyone who can talk to it there can use the tools listed here. "
                         + ("Anything that changes something goes ahead without asking, because Hermes's Permissions is "
                            "Allow all; Connor's own Confirmations rows (PC commands, Discord sends) still apply. "
                            if self.cfg.permission_policy == "allow_all" else
                            "Anything that changes something still asks you first. ")
                         + f"To undo it, run: {flag} mcp remove connor. "
                         "Hermes's docs differ on when a running gateway notices this: it may take about a minute, "
                         "or need a restart of Hermes. Connor never restarts it.")}

    async def connect(self, confirmed: bool = False) -> dict:
        """Only ever on the owner's click in the Modules tab: this changes Hermes's config."""
        if not confirmed:
            return {"ok": False, "message": "Not confirmed - nothing was changed."}
        where = f"The Hermes profile {self.cfg.profile}" if self.cfg.profile else "Hermes"
        if self.connected_in_config():
            return {"ok": True, "message": f"{where} is already connected to Connor."}
        try:
            self._require_gateway()
            argv = self._cli_argv(*self._mcp_add_args())
        except HermesProblem as e:
            return {"ok": False, "message": str(e)}
        except (FileNotFoundError, ValueError):
            return {"ok": False, "message": NOT_INSTALLED}
        ok = await asyncio.to_thread(self._run_mcp_add, argv)
        if not ok:
            return {"ok": False, "message": "Hermes didn't add the connection. Nothing was changed."}
        return {"ok": True, "message": "Added. New sessions should have it within about a minute; if they don't, restart Hermes."}

    def _run_mcp_add(self, argv: list[str]) -> bool:
        """It lists the shim's tools and asks whether to enable them all: yes."""
        job = winproc.Job()
        try:
            proc = winproc.spawn(argv, env=winproc.child_env({}), cwd=str(self.workspace()), job=job,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as e:
            log.warning("starting the Hermes CLI failed: %s", e)
            job.close()
            return False
        try:
            out, _ = proc.communicate(b"y\n", timeout=120)   # it may install its MCP packages first
        except subprocess.TimeoutExpired:
            job.kill_all()
            proc.communicate(timeout=5)
            return False
        finally:
            job.close()
        return proc.returncode == 0 and b"Saved" in out


def _asks_about_model(params: dict) -> bool:
    """Hermes's guarded-model request (gateway_server.py `_model_confirmer`), by either of its marks."""
    tool = params.get("toolCall") or {}
    raw = tool.get("rawInput") if isinstance(tool, dict) else None
    return isinstance(tool, dict) and (str(tool.get("toolCallId") or "").startswith("model-confirm-")
                                       or (isinstance(raw, dict) and "guards" in raw and "model" in raw))


def _text(content: Any) -> str:
    if isinstance(content, dict):
        return str(content.get("text") or "")
    if isinstance(content, list):
        return "".join(_text(c) for c in content)
    return ""
