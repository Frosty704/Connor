"""Service "coding_agent": runs coding tasks on an ACP agent (connor/acp.py), one at a time.

A task = one agent process started in the project folder (hidden, job object), `initialize`,
`session/new {cwd, mcpServers: []}` (Connor never hands its own servers to the agent), then one
`session/prompt` per turn (the task, later follow-ups via reply()). `session/update`
notifications feed the live `coding_task` card (message, collapsed thoughts, tool calls, plan,
files changed); `session/request_permission` becomes a confirm (policy "ask" / "allow_reads");
`elicitation/create` (form mode) becomes a question for the user (elicit.py).
After a turn the agent stays up for follow-ups for `IDLE_CLOSE_MINUTES`; a turn is cancelled
after `max_session_minutes` (a follow-up starts the limit afresh). The last task is saved, so
after a restart a reply continues it through `session/load`. Spoken text never contains paths,
commands or IDs (speech.py).

Hub commands: coding_agent.status, .tasks, .test {agent}, .cancel, .reply {text},
.answer {values?, text?, action?}, .options {agent?, refresh?, model?, cached_only?},
.set_options {model?, effort?, agent?, default?}, .close {delete?}.
Event: coding_task.update {card data} (throttled) - the card follows it by task_id.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from ... import names, secrets, winproc
from ...acp import INVALID_PARAMS, ACPConnection, ACPError, AgentGone
from . import elicit
from . import options as O
from . import speech
from .settings import IDLE_CLOSE_MINUTES

log = logging.getLogger(__name__)

CARD = "coding_task"
ACTIVE = ("starting", "working", "needs_permission")
TERMINAL = ("failed", "cancelled")
IDLE = ("done", "needs_input")
READ_KINDS = ("read", "search", "fetch", "think")
FILE_KINDS = ("edit", "delete", "move")
UPDATE_EVERY_S = 0.4
PERSIST_EVERY_S = 20.0
MAX_TEXT = 8000
MAX_THOUGHTS = 2500
MAX_TOOLS_SHOWN = 40
MAX_FILES_SHOWN = 40
CANCEL_WAIT_S = 10.0
HISTORY = 20
QUESTION_TIMEOUT_S = 30 * 60      # an unanswered agent question is cancelled after this


class CodingTask:
    def __init__(self, agent, project, text: str, origin: str = "voice") -> None:
        self.id = "ct_" + uuid.uuid4().hex[:10]
        self.agent = agent                       # settings.Agent
        self.agent_label = agent.name
        self.project = project                   # settings.Project
        self.task = text
        self.prompt = text                       # the first prompt sent to the agent
        self.on_done = None                      # async fn(task) after a turn that ends done
        self.origin = origin
        self.status = "starting"
        self.turns: list[dict] = [{"prompt": text, "reply": ""}]
        self.message = ""                        # the current turn's agent text
        self._msg_id: str | None = None
        self.thoughts = ""
        self.tools: dict[str, dict] = {}
        self.plan: list[dict] = []
        self.files: dict[str, None] = {}         # ordered set of changed files
        self.permission: dict | None = None
        self.question = False
        self.error = ""
        self.stop_reason = ""
        self.started_ts = time.time()
        self.turn_started_ts = self.started_ts   # the time limit counts per turn (a follow-up starts afresh)
        self.ended_ts: float | None = None
        self.session_id: str | None = None
        self.conn: ACPConnection | None = None
        self.card_id: str | None = None
        self.runner: asyncio.Task | None = None
        self.cancelling = False
        self.dirty = False
        self.last_persist = time.monotonic()
        self.last_emit = 0.0
        self.emit_pending = False
        self.loading = False
        self.config_options: list[dict] = []     # ACP session config options (options.py)
        self.ask: dict | None = None             # pending agent question (elicit.py): message, fields, future
        self.restored = False                    # loaded from disk after a restart (no live agent yet)

    @property
    def running(self) -> bool:
        return self.status in ACTIVE or self.ask is not None      # a turn waiting on a question still runs

    def rel(self, path: str) -> str:
        """Project-relative display name of a path the agent reported."""
        p = str(path or "")
        root = self.project.path.rstrip("\\/")
        if p.lower().startswith(root.lower()) and len(p) > len(root):
            return p[len(root):].lstrip("\\/") or p
        return p

    def card_data(self) -> dict:
        tools = list(self.tools.values())
        files = list(self.files)
        return {
            "task_id": self.id, "agent": self.agent_label, "project": self.project.name, "task": self.task[:2000],
            "status": self.status, "running": self.running or (self.status in IDLE and bool(self.conn and self.conn.alive)),
            "message": self.message[-MAX_TEXT:], "thoughts": self.thoughts[-MAX_THOUGHTS:],
            "tools": [{"id": t["id"], "title": t["title"], "kind": t["kind"], "status": t["status"],
                       "auto": bool(t.get("auto"))} for t in tools[-MAX_TOOLS_SHOWN:]],
            "tools_total": len(tools), "plan": list(self.plan),
            "files": [self.rel(f) for f in files[:MAX_FILES_SHOWN]], "files_total": len(files),
            "permission": dict(self.permission) if self.permission else None, "question": self.question,
            "turns": [{"prompt": t["prompt"][:500]} for t in self.turns],
            "started_ts": self.started_ts, "ended_ts": self.ended_ts, "error": self.error,
            "stop_reason": self.stop_reason, **self.option_names(),
            "resumable": bool(self.session_id) and self.status in IDLE + TERMINAL and not self.running,
            "restored": self.restored,
            "ask": ({"message": self.ask["message"][:3000], "fields": self.ask["fields"], "error": self.ask.get("error", "")}
                    if self.ask else None),
        }

    def option_names(self) -> dict:
        s = O.summary(self.config_options)
        return {k: (s[k]["current_name"] if s.get(k) else "") for k in ("model", "effort", "mode")}

    def summary(self) -> dict:
        return {"task_id": self.id, "project": self.project.name, "task": self.task[:300], "status": self.status,
                "started_ts": self.started_ts, "ended_ts": self.ended_ts, "files_total": len(self.files),
                "error": self.error, "last_message": self.message[-600:]}


def _persist_default():
    async def persist(task_id: str, data: dict) -> bool:
        try:
            from ...agent import history
        except Exception:
            return False
        return await history.update_card_data(CARD, "task_id", task_id, data)
    return persist


class CodingAgentService:
    name = "coding_agent"

    def __init__(self, ctx, persist=None) -> None:
        self.ctx = ctx
        self.core = ctx.core
        self.hub = ctx.hub
        self.task: CodingTask | None = None
        self.history: collections.deque[dict] = collections.deque(maxlen=HISTORY)
        self.last_test: dict = {}
        self._persist = persist or _persist_default()
        self._watchdog: asyncio.Task | None = None
        self._options: dict[str, list[dict]] = {}   # agent name -> last seen config options

    @property
    def cfg(self):
        return self.ctx.settings

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        c = self.ctx.command
        c("coding_agent.status")(lambda data, client: self.status_dict())
        c("coding_agent.tasks")(lambda data, client: {"tasks": self.list_tasks()})
        c("coding_agent.test")(self._cmd_test)
        c("coding_agent.cancel")(lambda data, client: self.cancel("user"))
        c("coding_agent.reply")(self._cmd_reply)
        c("coding_agent.answer")(lambda data, client: self.answer(
            values=(data or {}).get("values"), text=(data or {}).get("text"),
            action=str((data or {}).get("action") or "accept")))
        c("coding_agent.options")(lambda data, client: self.get_options(
            (data or {}).get("agent"), bool((data or {}).get("refresh")), (data or {}).get("model") or None,
            cached_only=bool((data or {}).get("cached_only"))))
        c("coding_agent.set_options")(lambda data, client: self.set_options(
            model=(data or {}).get("model"), effort=(data or {}).get("effort"), agent=(data or {}).get("agent"),
            default=bool((data or {}).get("default"))))
        c("coding_agent.close")(lambda data, client: self.close_session(delete=bool((data or {}).get("delete"))))
        self._restore()
        self._watchdog = self.ctx.spawn(self._watch(), name="coding-agent-watchdog")

    async def stop(self) -> None:
        t = self.task
        if t is not None and t.conn is not None:
            if t.running:
                t.error = t.error or "Stopped when Connor closed - reply to continue it."
                self._finish(t, "cancelled")
            await self._close(t)
            await self._persist_now(t)
        if t is not None:
            self._save_state(t)

    # ------------------------------------------------------------------ surviving restarts
    def _state_path(self) -> Path:
        return self.ctx.data_dir / "last_task.json"

    def _save_state(self, t: CodingTask | None) -> None:
        """The last task, so a restart can show it and continue its session (session/load)."""
        import json
        p = self._state_path()
        try:
            if t is None:
                p.unlink(missing_ok=True)
                return
            d = {"id": t.id, "agent": t.agent.name, "project": t.project.name, "task": t.task, "status": t.status,
                 "session_id": t.session_id, "card_id": t.card_id, "turns": [{"prompt": x["prompt"][:4000],
                 "reply": (x.get("reply") or "")[-4000:]} for x in t.turns[-20:]], "message": t.message[-MAX_TEXT:],
                 "files": list(t.files)[:MAX_FILES_SHOWN], "started_ts": t.started_ts, "ended_ts": t.ended_ts,
                 "error": t.error, "stop_reason": t.stop_reason, "agent_label": t.agent_label,
                 "history": list(self.history)}
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)
        except OSError:
            log.debug("saving the coding task state failed", exc_info=True)

    def _restore(self) -> None:
        import json
        try:
            d = json.loads(self._state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.history = collections.deque(d.get("history") or [], maxlen=HISTORY)
        agent = self.agent_cfg(d.get("agent"))
        proj = next((p for p in self.cfg.projects if p.name == d.get("project")), None)
        if agent is None or proj is None:
            return
        t = CodingTask(agent, proj, str(d.get("task") or ""), "restored")
        t.id, t.session_id, t.card_id = d.get("id") or t.id, d.get("session_id"), d.get("card_id")
        t.turns = d.get("turns") or t.turns
        t.message, t.error, t.stop_reason = d.get("message") or "", d.get("error") or "", d.get("stop_reason") or ""
        t.files = dict.fromkeys(d.get("files") or [])
        t.started_ts, t.ended_ts = d.get("started_ts") or t.started_ts, d.get("ended_ts") or time.time()
        t.agent_label = d.get("agent_label") or agent.name
        t.restored = True
        status = d.get("status") or "done"
        if status in ACTIVE:                        # it was working when Connor stopped
            status = "cancelled"
            t.error = t.error or "Stopped when Connor restarted - reply to continue it."
        t.status = status
        t.question = status == "needs_input"
        self.task = t

    async def close_session(self, delete: bool = False) -> dict:
        """End the current / last task's agent session so nothing continues it; delete=True also
        removes it from the agent's own session history (asks first)."""
        t = self.task
        if t is None:
            return {"ok": False, "message": "There is no coding task session to close."}
        if delete and t.session_id:
            ok = await self.ctx.confirm(f"Delete the coding agent's session for {t.project.name}?",
                                        f"Agent: {t.agent_label}\nTask: {t.task[:600]}\n\nThis removes the "
                                        "conversation from the agent's own history.", kind="coding_task_delete",
                                        spoken="Delete the coding agent's session? Say yes or no.")
            if not ok:
                return {"ok": False, "declined": True, "message": "Kept the session - nothing was deleted."}
        if t.running:
            await self.cancel("user")
            for _ in range(int(CANCEL_WAIT_S * 10) + 20):
                if not t.running:
                    break
                await asyncio.sleep(0.1)
        deleted = False
        if delete and t.session_id:
            conn = t.conn if (t.conn is not None and t.conn.alive) else None
            own = conn is None
            try:
                if own:
                    conn = self._connection(t.agent, t.project.path)
                    init = await conn.start()
                else:
                    init = {"agentCapabilities": {"sessionCapabilities": {"delete": {}}}}
                caps = (init.get("agentCapabilities") or {}).get("sessionCapabilities") or {}
                if "delete" in caps:
                    await conn.request("session/delete", {"sessionId": t.session_id}, timeout=30)
                    deleted = True
            except ACPError as e:
                log.warning("deleting the agent session failed: %s", e)
            finally:
                if own and conn is not None:
                    await conn.close()
        await self._close(t)
        t.session_id = None if (deleted or not delete) else t.session_id
        if t.status in ACTIVE or t.status == "needs_input":
            t.status = "cancelled"
        t.ended_ts = t.ended_ts or time.time()
        t.restored = False
        rest = [h for h in self.history if h["task_id"] != t.id]
        self.history = collections.deque([t.summary()] + rest, maxlen=HISTORY)
        self._changed(force=True)
        await self._persist_now(t)
        self.task = None
        self._save_state(None)
        self._status_changed()
        if delete and not deleted:
            return {"ok": True, "message": "Closed the session, but the agent couldn't delete it from its history."}
        return {"ok": True, "message": "Closed and deleted the coding agent's session." if deleted else
                "Closed the coding task's session - it can't be continued now."}

    # ------------------------------------------------------------------ configuration
    def agent_cfg(self, name: str | None = None):
        agents = [a for a in self.cfg.agents if a.enabled]
        if name:
            return next((a for a in agents if a.name.casefold() == name.casefold()), None)
        want = self.cfg.default_agent
        return next((a for a in agents if want and a.name.casefold() == want.casefold()), None) or \
            (agents[0] if agents else None)

    def find_project(self, name: str | None) -> tuple[Any, list[str], str]:
        """-> (project, did-you-mean options, problem text)."""
        projects = list(self.cfg.projects)
        if not projects:
            return None, [], ("No coding projects are set up yet. Add one in the Modules tab (Coding agent -> "
                              "Projects), then ask again.")
        if not str(name or "").strip():
            d = self.cfg.default_project
            p = next((p for p in projects if d and p.name.casefold() == d.casefold()), None)
            if p is None and len(projects) == 1:
                p = projects[0]
            if p is None:
                opts = [p.name for p in projects]
                return None, opts, "Which project? " + ", ".join(opts[:-1]) + f" or {opts[-1]}." if len(opts) > 1 else ""
            return p, [], ""
        chosen, options = names.decide(names.rank(name, projects, lambda p: [p.name, Path(p.path).name]))
        if chosen is not None:
            return chosen, [], ""
        if options:
            return None, [p.name for p in options], names.did_you_mean([p.name for p in options], name, "project")
        known = ", ".join(p.name for p in projects)
        return None, [], f"There is no coding project called '{name}'. Projects: {known}."

    def _env(self, agent) -> tuple[dict, list[str]]:
        extra, values = {}, []
        refs = agent.secret_refs()
        for k, v in agent.env.items():
            if k in refs:
                got = secrets.get(refs[k])
                if not got:
                    raise ACPError(f"the secret '{refs[k]}' for {k} isn't set (Keys tab)")
                extra[k], values = got, values + [got]
            else:
                extra[k] = v
        return winproc.child_env(extra), values

    def _connection(self, agent, cwd: str, task: CodingTask | None = None) -> ACPConnection:
        try:
            argv = winproc.resolve_command(agent.command, agent.args)
        except (FileNotFoundError, ValueError) as e:
            raise ACPError(f"can't start {agent.name}: {e}") from None
        env, values = self._env(agent)
        return ACPConnection(
            argv, env=env, cwd=cwd, label=agent.name, redact_values=values,
            on_notification=(lambda m, p: self._on_notification(task, m, p)) if task else None,
            on_request=(lambda m, p: self._on_request(task, m, p)) if task else None,
            on_exit=(lambda code, why: self._on_exit(task, code, why)) if task else None)

    # ------------------------------------------------------------------ start / reply / cancel
    async def start_task(self, text: str, project: str | None = None, origin: str = "voice",
                         turn_id: str | None = None, workspace: dict | None = None,
                         title: str | None = None, on_done=None) -> dict:
        """workspace={"name", "path"}: run in that folder instead of a configured project (e.g.
        Connor's module workspace); title: what the card / confirm show instead of the prompt;
        on_done(task): awaited after each turn that ends "done"."""
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "message": "What should the coding agent do?"}
        cur = self.task
        if cur is not None and cur.running:
            return {"ok": False, "busy": True, "message": (
                f"A coding task is already running in {cur.project.name} ({cur.status.replace('_', ' ')}). "
                "Wait for it, reply to it, or cancel it before starting another one.")}
        agent = self.agent_cfg()
        if agent is None:
            return {"ok": False, "message": "No coding agent is set up. Add one in the Modules tab (Coding agent)."}
        if workspace is not None:
            from .settings import Project
            proj = Project(name=str(workspace["name"]), path=str(workspace["path"]))
        else:
            proj, options, problem = self.find_project(project)
            if proj is None:
                return {"ok": False, "options": options, "message": problem}
        if not Path(proj.path).is_dir():
            return {"ok": False, "message": f"The folder of the project {proj.name} doesn't exist."}
        shown = str(title or text)
        if self.cfg.permission_policy != "allow_all":
            ok = await self.ctx.confirm(f"Start a coding task in {proj.name}?", f"Agent: {agent.name}\nTask: {shown[:800]}",
                                        kind="coding_task_start", spoken=f"Start a coding task in {speech.speakable(proj.name, 60)}? "
                                        "Say yes or no.")
        else:                                       # Permissions = Allow all: no question, but the log says so
            ok = True
            log.info("coding agent: coding_task_start in %s ran without asking (Permissions: allow_all)", proj.name)
        if not ok:
            return {"ok": False, "declined": True, "message": "Not started - the user said no."}
        if cur is not None and cur.conn is not None:
            await self._close(cur)
        t = CodingTask(agent, proj, text, origin)
        t.task = shown                              # what the card shows; t.prompt is sent
        t.on_done = on_done
        self.task = t
        t.card_id = await self.ctx.card(CARD, t.card_data(), turn_id=turn_id)
        t.runner = self.ctx.spawn(self._run(t), name=f"coding-task-{t.id}")
        await self.ctx.say(f"Starting the coding task in {speech.speakable(proj.name, 60)}.")
        self._changed()
        return {"ok": True, "task_id": t.id, "project": proj.name, "message": (
            f"Started the coding task in {proj.name}. It runs in the background; the result comes later "
            "(coding_task_status). Don't describe results before it finishes.")}

    async def reply(self, text: str) -> dict:
        t = self.task
        text = str(text or "").strip()
        if t is None:
            return {"ok": False, "message": "There is no coding task to reply to."}
        if not text:
            return {"ok": False, "message": "What should I tell the coding agent?"}
        if t.ask is not None:
            return await self.answer(text=text)
        if t.running:
            return {"ok": False, "message": "The coding agent is still working; wait until it finishes or asks."}
        if t.status in TERMINAL and not (t.restored and t.session_id):
            return {"ok": False, "message": f"That coding task was {t.status}; start a new one."}
        if t.conn is None or not t.conn.alive:
            try:
                await self._reconnect(t)
            except ACPError as e:
                return {"ok": False, "message": f"The coding agent's session has ended ({e}). Start a new task."}
        t.turns.append({"prompt": text, "reply": ""})
        t.message, t._msg_id, t.question, t.error, t.stop_reason = "", None, False, "", ""
        t.ended_ts = None
        t.turn_started_ts = time.time()
        t.status = "working"
        if t.restored:                               # continued after a restart: a fresh live card
            t.restored = False
            t.card_id = await self.ctx.card(CARD, t.card_data())
        t.runner = self.ctx.spawn(self._turn(t, text), name=f"coding-task-{t.id}-reply")
        self._changed()
        return {"ok": True, "message": "Sent to the coding agent; it is working on it."}

    async def cancel(self, reason: str = "user") -> dict:
        t = self.task
        if t is None or not t.running:
            if t is not None and t.status in IDLE and t.conn is not None:
                await self._close(t)
                self._changed()
                return {"ok": True, "message": "Closed the finished coding task's session."}
            return {"ok": False, "message": "No coding task is running."}
        t.cancelling = True
        self._drop_permission_prompt(t)
        self._drop_question(t)
        if not t.session_id:                     # still starting: nothing to cancel in the agent yet
            if reason == "timeout":
                t.error = f"Stopped after {self.cfg.max_session_minutes} minutes (time limit)."
            self._finish(t, "cancelled")
            await self._close(t)
            await self._announce(t)
            return {"ok": True, "message": "Cancelled the coding task before it started."}
        if t.conn is not None and t.session_id:
            try:
                await t.conn.notify("session/cancel", {"sessionId": t.session_id})
            except AgentGone:
                pass
        for tc in t.tools.values():
            if tc["status"] in ("pending", "in_progress"):
                tc["status"] = "cancelled"
        if reason == "timeout":
            t.error = f"Stopped after {self.cfg.max_session_minutes} minutes (time limit)."
        self.ctx.spawn(self._force_stop(t), name=f"coding-task-{t.id}-cancel")
        self._changed()
        return {"ok": True, "message": "Cancelling the coding task."}

    async def _force_stop(self, t: CodingTask) -> None:
        """The agent must answer session/prompt with "cancelled"; if it doesn't, stop it."""
        await asyncio.sleep(CANCEL_WAIT_S)
        if t.running and t.cancelling:
            self._finish(t, "cancelled")
            await self._close(t)

    # ------------------------------------------------------------------ running a task
    async def _run(self, t: CodingTask) -> None:
        try:
            conn = t.conn = self._connection(t.agent, t.project.path, t)
            init = await conn.start()
            info = init.get("agentInfo") or {}
            t.agent_label = str(info.get("title") or info.get("name") or t.agent.name)
            try:
                new = await conn.request("session/new", {"cwd": t.project.path, "mcpServers": []})
            except ACPError as e:
                if e.auth_required:
                    t.error = self._login_hint(t.agent.name, conn)
                    self._finish(t, "failed")
                    await self._announce(t)
                    await self._close(t)
                    return
                raise
            t.session_id = str((new or {}).get("sessionId") or "")
            if not t.session_id:
                raise ACPError("the agent returned no session id")
            t.config_options = list((new or {}).get("configOptions") or [])
            self._save_state(t)
            await self._apply_defaults(t)
            if t.status in TERMINAL:              # cancelled while starting
                await self._close(t)
                return
        except (ACPError, OSError) as e:
            if t.status not in TERMINAL:
                t.error = t.error or f"Couldn't start the coding agent: {e}"
                self._finish(t, "failed")
                await self._announce(t)
            await self._close(t)
            return
        await self._turn(t, t.prompt)

    async def _turn(self, t: CodingTask, text: str) -> None:
        try:
            await self._turn_inner(t, text)
        finally:
            if t.status in TERMINAL:              # a failed / cancelled task keeps no agent running
                await self._close(t)

    async def _turn_inner(self, t: CodingTask, text: str) -> None:
        t.status = "working"
        self._changed()
        try:
            res = await t.conn.request("session/prompt", {"sessionId": t.session_id,
                                                          "prompt": [{"type": "text", "text": text}]}, timeout=None)
            stop = str((res or {}).get("stopReason") or "end_turn")
        except AgentGone as e:
            if t.status not in TERMINAL:
                t.error = t.error or f"The coding agent stopped unexpectedly{self._exit_note(e)}."
                self._finish(t, "cancelled" if t.cancelling else "failed")
                await self._announce(t)
            return
        except ACPError as e:
            if t.cancelling:
                stop = "cancelled"
            else:
                t.error = ("Log in to the coding agent first." if e.auth_required else f"The coding agent reported an error: {e}")[:400]
                self._finish(t, "failed")
                await self._announce(t)
                return
        t.stop_reason = stop
        t.turns[-1]["reply"] = t.message[-4000:]
        if stop == "cancelled" or t.cancelling:
            self._finish(t, "cancelled")
        elif stop == "refusal":
            t.error = "The coding agent refused to continue."
            self._finish(t, "failed")
        else:
            t.question = speech.looks_like_question(t.message)
            self._finish(t, "needs_input" if t.question else "done")
        await self._announce(t)
        if t.status == "done" and t.on_done is not None:
            try:
                await t.on_done(t)
            except Exception:
                log.exception("the coding task's on_done hook failed")

    def _finish(self, t: CodingTask, status: str) -> None:
        t.status = status
        t.permission = None
        t.ended_ts = time.time()
        t.cancelling = False if status != "cancelled" else t.cancelling
        rest = [h for h in self.history if h["task_id"] != t.id]
        self.history = collections.deque([t.summary()] + rest, maxlen=HISTORY)
        self._changed(force=True)
        self.ctx.spawn(self._persist_now(t))
        self._save_state(t)

    async def _announce(self, t: CodingTask) -> None:
        """Notify + speak the outcome (no paths, commands or IDs in speech)."""
        where = speech.speakable(t.project.name, 60)
        if t.status == "done":
            gist = speech.first_sentence(t.message)
            extra = "" if t.stop_reason in ("end_turn", "") else " It stopped early."
            spoken = f"The coding task in {where} is done.{extra}" + (f" {gist}" if gist else "")
            await self.ctx.notify("Coding task done", f"{t.project.name}: {t.message.strip()[:300]}")
        elif t.status == "needs_input":
            spoken = "The coding agent has a question."
            await self.ctx.notify("The coding agent has a question", f"{t.project.name}: {t.message.strip()[-400:]}")
        elif t.status == "cancelled":
            spoken = f"The coding task in {where} was cancelled." if not t.error else \
                f"The coding task in {where} was stopped. {speech.speakable(t.error, 120)}"
            await self.ctx.notify("Coding task cancelled", t.error or t.project.name)
        else:
            spoken = f"The coding task in {where} failed. {speech.speakable(t.error, 140)}"
            await self.ctx.notify("Coding task failed", t.error or t.project.name, level="warn")
        await self.ctx.say(spoken.strip())

    @staticmethod
    def _exit_note(e: Exception) -> str:
        s = str(e)
        i = s.find("(exit code")
        return f" {s[i:s.find(')', i) + 1]}" if i >= 0 else ""

    @staticmethod
    def _login_hint(name: str, conn: ACPConnection) -> str:
        methods = ", ".join(str(m.get("name") or m.get("id")) for m in conn.auth_methods) or "its login command"
        return f"Log in to {name} first ({methods}), then start the task again."

    async def _reconnect(self, t: CodingTask) -> None:
        """A finished task's agent was closed: start it again and load the session (if the agent
        can) so a follow-up continues the same conversation."""
        conn = self._connection(t.agent, t.project.path, t)
        init = await conn.start()
        if not (init.get("agentCapabilities") or {}).get("loadSession") or not t.session_id:
            await conn.close()
            raise ACPError("the agent can't resume sessions")
        t.conn, t.loading = conn, True
        try:
            res = await conn.request("session/load", {"sessionId": t.session_id, "cwd": t.project.path,
                                                      "mcpServers": []}, timeout=120)
            if (res or {}).get("configOptions"):
                t.config_options = list(res["configOptions"])
        except ACPError:
            await conn.close()
            t.conn = None
            raise
        finally:
            t.loading = False

    async def _close(self, t: CodingTask) -> None:
        conn, t.conn = t.conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                log.debug("closing the agent failed", exc_info=True)

    def _on_exit(self, t: CodingTask, code: int | None, why: str) -> None:
        if self.task is not t:
            return
        if t.running and not t.cancelling and t.session_id:     # while starting, _run reports it
            t.error = f"The coding agent stopped unexpectedly (exit code {code})." if code is not None else \
                "The coding agent stopped unexpectedly."
        if t.status in IDLE:
            t.conn = None
            self._changed()

    # ------------------------------------------------------------------ agent -> client
    def _on_notification(self, t: CodingTask, method: str, params: dict) -> None:
        if method != "session/update" or self.task is not t or t.loading:
            return
        u = params.get("update") or {}
        kind = u.get("sessionUpdate")
        if kind == "config_option_update":
            if isinstance(u.get("configOptions"), list):
                t.config_options = list(u["configOptions"])
                self._options[t.agent.name] = t.config_options
                self._changed()
            return
        if kind == "agent_message_chunk":
            text = _text(u.get("content"))
            mid = u.get("messageId")
            if mid and t._msg_id and mid != t._msg_id and t.message and not t.message.endswith("\n"):
                t.message += "\n\n"
            t._msg_id = mid or t._msg_id
            t.message = (t.message + text)[-MAX_TEXT * 2:]
        elif kind == "agent_thought_chunk":
            t.thoughts = (t.thoughts + _text(u.get("content")))[-MAX_THOUGHTS * 2:]
        elif kind in ("tool_call", "tool_call_update"):
            self._tool(t, u, new=kind == "tool_call")
        elif kind == "plan":
            entries = [e for e in (u.get("entries") or []) if isinstance(e, dict)]
            t.plan = [{"content": str(e.get("content") or "")[:300], "status": str(e.get("status") or "pending"),
                       "priority": str(e.get("priority") or "")} for e in entries][:50]
        else:
            return                               # commands / modes / usage / session info: not shown
        self._changed()

    def _tool(self, t: CodingTask, u: dict, new: bool = False) -> dict:
        tid = str(u.get("toolCallId") or f"call{len(t.tools)}")
        tc = t.tools.get(tid)
        if tc is None:
            tc = t.tools[tid] = {"id": tid, "title": "", "kind": "other", "status": "pending", "files": [],
                                 "command": ""}
        if u.get("title"):
            tc["title"] = str(u["title"])[:300]
        if u.get("kind"):
            tc["kind"] = str(u["kind"])
        if u.get("status"):
            tc["status"] = str(u["status"])
        raw = u.get("rawInput")
        if isinstance(raw, dict):
            cmd = raw.get("command") or raw.get("cmd")
            if isinstance(cmd, list):
                cmd = " ".join(map(str, cmd))
            if cmd:
                tc["command"] = str(cmd)[:500]
        paths = [str(loc.get("path")) for loc in (u.get("locations") or []) if isinstance(loc, dict) and loc.get("path")]
        diffs = [str(c.get("path")) for c in (u.get("content") or []) if isinstance(c, dict) and c.get("type") == "diff"
                 and c.get("path")]
        for p in paths + diffs:
            if p not in tc["files"]:
                tc["files"].append(p)
        # changed = a diff arrived, or a file tool finished (a rejected / failed edit changed nothing)
        if diffs or (tc["kind"] in FILE_KINDS and tc["status"] == "completed"):
            for p in (diffs if tc["status"] in ("failed", "rejected") else tc["files"]):
                t.files.setdefault(p, None)
        tc["title"] = tc["title"] or (u.get("name") and str(u["name"])) or tc["kind"]
        return tc

    async def _on_request(self, t: CodingTask, method: str, params: dict) -> Any:
        if method == "session/request_permission":
            return await self._permission(t, params)
        if method == "elicitation/create":
            return await self._question(t, params)
        raise ACPError("method not found", -32601)        # no fs / terminal advertised

    async def _permission(self, t: CodingTask, params: dict) -> dict:
        cancelled = {"outcome": {"outcome": "cancelled"}}
        if self.task is not t or t.cancelling or t.status in TERMINAL:
            return cancelled
        tc = self._tool(t, params.get("toolCall") or {})
        options = [o for o in (params.get("options") or []) if isinstance(o, dict) and o.get("optionId")]
        by_kind: dict[str, dict] = {}
        for o in options:
            by_kind.setdefault(str(o.get("kind")), o)
        pick = lambda o: {"outcome": {"outcome": "selected", "optionId": o["optionId"]}}  # noqa: E731
        allow = by_kind.get("allow_once") or by_kind.get("allow_always")
        reject = by_kind.get("reject_once") or by_kind.get("reject_always")
        kind = tc["kind"]
        policy = self.cfg.permission_policy
        if allow is not None and (policy == "allow_all" or (policy == "allow_reads" and kind in READ_KINDS)):
            tc["auto"] = True                  # listed on the card as allowed automatically
            self._changed()
            return pick(by_kind.get("allow_once") or allow)
        files = [t.rel(f) for f in tc["files"]]
        lines = [f"{t.agent_label} · project {t.project.name}", f"Tool: {tc['title']}"]
        if tc["command"]:
            lines.append(f"Command: {tc['command']}")
        if files:
            lines.append("Files:\n" + "\n".join(f"  {f}" for f in files[:12]) + ("\n  …" if len(files) > 12 else ""))
        if by_kind.get("allow_always"):
            lines.append(f"'Always allow' = {by_kind['allow_always'].get('name') or 'remembered by the agent'}")
        title = speech.permission_title(kind)
        t.permission = {"title": title, "tool": tc["title"], "kind": kind, "files": files[:12], "command": tc["command"]}
        t.status = "needs_permission"
        self._changed(force=True)
        extra = {"id": "always", "label": "Always allow this session"} if by_kind.get("allow_always") else None
        try:
            choice = await self.hub.confirm_choice(
                title, "\n".join(lines), kind="coding_permission",
                spoken=speech.permission_spoken(kind, len(files), t.project.name), extra=extra)
        finally:
            t.permission = None
        if self.task is not t or t.cancelling or t.status in TERMINAL:
            return cancelled
        t.status = "working"
        self._changed()
        if choice == "always" and by_kind.get("allow_always"):
            return pick(by_kind["allow_always"])
        if choice == "yes" and allow is not None:
            return pick(by_kind.get("allow_once") or allow)
        tc["status"] = "rejected"
        return pick(reject) if reject is not None else cancelled

    # ------------------------------------------------------------------ agent questions
    async def _question(self, t: CodingTask, params: dict) -> dict:
        """elicitation/create (form mode): show the question, wait for the user's answer."""
        if self.task is not t or t.cancelling or t.status in TERMINAL:
            return {"action": "cancel"}
        if params.get("mode") != "form":
            raise ACPError("only form questions are supported", INVALID_PARAMS)
        if t.ask is not None:                       # one at a time; a second one is cancelled
            return {"action": "cancel"}
        message = str(params.get("message") or "The coding agent has a question.")
        fut = asyncio.get_running_loop().create_future()
        t.ask = {"message": message, "fields": elicit.fields(params.get("requestedSchema")), "future": fut, "error": ""}
        t.status, t.question = "needs_input", True
        self._changed(force=True)
        await self.ctx.notify("The coding agent has a question", f"{t.project.name}: {message.strip()[:400]}")
        gist = speech.first_sentence(message, 140)
        await self.ctx.say(f"The coding agent has a question. {gist}".strip())
        try:
            return await asyncio.wait_for(asyncio.shield(fut), QUESTION_TIMEOUT_S)
        except asyncio.TimeoutError:
            return {"action": "cancel"}
        finally:
            t.ask = None
            if t.status == "needs_input":
                t.status, t.question = "working", False
            self._changed(force=True)

    async def answer(self, values: dict | None = None, text: str | None = None, action: str = "accept") -> dict:
        """Answer the agent's open question: form values, or free text matched to the form."""
        t = self.task
        if t is None or t.ask is None:
            return {"ok": False, "message": "The coding agent isn't waiting for an answer."}
        fut = t.ask["future"]
        if fut.done():
            return {"ok": False, "message": "That question was already answered."}
        if action in ("decline", "cancel"):
            fut.set_result({"action": action})
            return {"ok": True, "message": "Told the coding agent you'd rather not answer."}
        try:
            content = elicit.validate(t.ask["fields"], values, text)
        except elicit.AnswerError as e:
            t.ask["error"] = str(e)
            self._changed(force=True)
            return {"ok": False, "message": f"That answer doesn't fit the question ({e}).\n"
                                            + elicit.describe(t.ask["message"], t.ask["fields"])}
        fut.set_result({"action": "accept", "content": content})
        shown = ", ".join(f"{k}: {', '.join(map(str, v)) if isinstance(v, list) else v}" for k, v in content.items())
        return {"ok": True, "message": f"Answered the coding agent ({shown}). It continues working."}

    def _drop_question(self, t: CodingTask) -> None:
        if t.ask is not None and not t.ask["future"].done():
            t.ask["future"].set_result({"action": "cancel"})

    def _drop_permission_prompt(self, t: CodingTask) -> None:
        for cid, p in list(self.hub.confirms.items()):
            if p.kind == "coding_permission":
                self.hub.resolve_confirm(cid, False)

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

    def _status_changed(self) -> None:
        mm = getattr(self.ctx, "manager", None)
        if mm is not None:
            mm.status_changed(self.ctx.module_id)

    def _flush(self, t: CodingTask) -> None:
        t.emit_pending = False
        t.last_emit = time.monotonic()
        self._emit(t)

    def _emit(self, t: CodingTask) -> None:
        data = t.card_data()
        self.hub.emit_threadsafe("coding_task.update", data)
        if t.dirty and time.monotonic() - t.last_persist >= PERSIST_EVERY_S:
            t.dirty, t.last_persist = False, time.monotonic()
            asyncio.ensure_future(self._persist(t.id, data))

    async def _persist_now(self, t: CodingTask) -> None:
        t.dirty, t.last_persist = False, time.monotonic()
        try:
            await self._persist(t.id, t.card_data())
        except Exception:
            log.exception("persisting the coding task card failed")

    async def _watch(self) -> None:
        """Time limit for running tasks; close idle agents after IDLE_CLOSE_MINUTES."""
        while True:
            await asyncio.sleep(5)
            t = self.task
            if t is None:
                continue
            now = time.time()
            if t.running and not t.cancelling and now - t.turn_started_ts > self.cfg.max_session_minutes * 60:
                await self.cancel("timeout")
            elif t.status in IDLE and t.conn is not None and t.ended_ts and \
                    now - t.ended_ts > IDLE_CLOSE_MINUTES * 60:
                await self._close(t)
                self._changed()

    # ------------------------------------------------------------------ model / effort / mode
    def _live(self, agent) -> CodingTask | None:
        t = self.task
        if t is not None and t.agent.name == agent.name and t.session_id and t.conn is not None \
                and t.conn.alive and not t.loading and t.status not in TERMINAL:
            return t
        return None

    def _cache_path(self) -> Path:
        return self.ctx.data_dir / "options.json"

    def _cached(self, name: str) -> list[dict]:
        if name in self._options:
            return self._options[name]
        try:
            import json
            got = json.loads(self._cache_path().read_text(encoding="utf-8")).get(name) or []
        except (OSError, ValueError):
            got = []
        if got:
            self._options[name] = got
        return got

    def _remember(self, name: str, config_options: list[dict]) -> None:
        if not config_options:
            return
        self._options[name] = config_options
        try:
            import json
            p = self._cache_path()
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                d = {}
            d[name] = config_options
            p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        except OSError:
            log.debug("couldn't cache the agent's options", exc_info=True)

    async def _set_option(self, t: CodingTask, kind: str, value: str) -> None:
        opt = O.find(t.config_options, kind)
        if opt is None:
            raise ACPError(f"{t.agent_label} has no {kind} setting")
        res = await t.conn.request("session/set_config_option",
                                   {"sessionId": t.session_id, "configId": opt["id"], "value": value}, timeout=30)
        if isinstance((res or {}).get("configOptions"), list):
            t.config_options = list(res["configOptions"])
        else:
            opt["currentValue"] = value
        self._remember(t.agent.name, t.config_options)
        self._changed()

    async def _apply_defaults(self, t: CodingTask) -> None:
        """The agent's default model, then effort (effort levels depend on the model)."""
        for kind in ("model", "effort"):
            want = str(getattr(t.agent, kind, "") or "").strip()
            if not want:
                continue
            value, _ = O.match(want, O.choices(O.find(t.config_options, kind)), kind)
            if value is None:
                await self.ctx.notify("Coding agent", f"{t.agent.name} doesn't offer the {kind} '{want}' set as "
                                      "default; it uses its own default.", level="warn")
                continue
            if value == str((O.find(t.config_options, kind) or {}).get("currentValue") or ""):
                continue
            try:
                await self._set_option(t, kind, value)
            except ACPError as e:
                log.warning("couldn't set the default %s: %s", kind, e)
        self._remember(t.agent.name, t.config_options)

    async def _probe(self, agent, model: str | None = None) -> list[dict]:
        """Open a short-lived session (in the module's own folder, never a project) only to read the
        options, optionally with a model selected so its effort levels are listed, then delete it."""
        cwd = self.ctx.data_dir / "probe"
        cwd.mkdir(parents=True, exist_ok=True)
        conn = self._connection(agent, str(cwd))
        try:
            init = await conn.start()
            new = await conn.request("session/new", {"cwd": str(cwd), "mcpServers": []}, timeout=60)
            sid = str((new or {}).get("sessionId") or "")
            opts = list((new or {}).get("configOptions") or [])
            want = model or agent.model
            if sid and want:
                value, _ = O.match(want, O.choices(O.find(opts, "model")), "model")
                mo = O.find(opts, "model")
                if value and mo and value != mo.get("currentValue"):
                    res = await conn.request("session/set_config_option",
                                             {"sessionId": sid, "configId": mo["id"], "value": value}, timeout=30)
                    opts = list((res or {}).get("configOptions") or opts)
            if sid and "delete" in ((init.get("agentCapabilities") or {}).get("sessionCapabilities") or {}):
                try:
                    await conn.request("session/delete", {"sessionId": sid}, timeout=15)
                except ACPError:
                    log.debug("deleting the probe session failed", exc_info=True)
            return opts
        finally:
            await conn.close()

    async def get_options(self, agent: str | None = None, refresh: bool = False, model: str | None = None,
                          cached_only: bool = False) -> dict:
        """Models / effort levels / modes the agent offers, the current values and the saved defaults.
        cached_only: never start the agent - answer from the running task or the remembered list."""
        a = self.agent_cfg(agent)
        if a is None:
            return {"ok": False, "error": "No coding agent is set up."}
        t = self._live(a)
        live = t is not None and bool(t.config_options) and not model
        if live:
            opts = t.config_options
        else:
            opts = [] if (refresh or model) else self._cached(a.name)
            if not opts and cached_only:
                return {"ok": False, "cached": False, "error": "No remembered list yet - load it from the agent."}
            if not opts:
                try:
                    opts = await self._probe(a, model)
                except ACPError as e:
                    return {"ok": False, "error": f"Couldn't ask {a.name} for its options: {e}"[:400]}
                if not model:
                    self._remember(a.name, opts)
        s = O.summary(opts)
        return {"ok": True, "agent": a.name, "live": live, "model": s["model"], "effort": s["effort"],
                "mode": s["mode"], "defaults": {"model": a.model, "effort": a.effort}}

    async def set_options(self, model: str | None = None, effort: str | None = None, agent: str | None = None,
                          default: bool = False) -> dict:
        """Change model and/or effort: on the running task's session (if any) and, with default=True
        or when no session is open, as the agent's default for new tasks."""
        model, effort = (str(model or "").strip() or None), (str(effort or "").strip() or None)
        if not model and not effort:
            return {"ok": False, "message": "Say which model or effort level to use."}
        a = self.agent_cfg(agent)
        if a is None:
            return {"ok": False, "message": "No coding agent is set up."}
        info = await self.get_options(a.name)
        if not info.get("ok"):
            return {"ok": False, "message": info.get("error") or "The agent's options are unavailable."}
        new_model = None
        if model:
            new_model, opts = O.match(model, (info["model"] or {}).get("choices") or [], "model")
            if new_model is None:
                avail = [c["name"] for c in ((info["model"] or {}).get("choices") or [])]
                return {"ok": False, "options": opts, "message": names.did_you_mean(opts, model, "model") if opts else
                        f"{a.name} has no model called '{model}'. Models: " + ", ".join(avail[:30]) + "."}
        t = self._live(a)
        applied: list[str] = []
        try:
            if t is not None and new_model:
                await self._set_option(t, "model", new_model)
            # effort levels depend on the model: use the live session's, else probe with the new model
            if effort:
                if t is not None:
                    eff_choices = O.choices(O.find(t.config_options, "effort"))
                elif new_model:
                    probed = await self.get_options(a.name, model=new_model)
                    eff_choices = ((probed.get("effort") or {}).get("choices") or []) if probed.get("ok") else []
                else:
                    eff_choices = (info["effort"] or {}).get("choices") or []
                new_effort, _ = O.match(effort, eff_choices, "effort")
                if new_effort is None:
                    avail = ", ".join(c["name"] for c in eff_choices) or "none"
                    return {"ok": False, "message": f"That model has no effort level '{effort}'. Levels: {avail}."}
                if t is not None:
                    await self._set_option(t, "effort", new_effort)
            else:
                new_effort = None
        except ACPError as e:
            return {"ok": False, "message": f"{a.name} didn't accept the change: {e}"[:400]}
        names_now = t.option_names() if t is not None else {}
        if t is not None:
            applied.append("the current task")
        if default or t is None:
            agents = [x.model_dump() for x in self.cfg.agents]
            for x in agents:
                if x["name"] == a.name:
                    if new_model:
                        x["model"] = new_model
                        if not effort:
                            x["effort"] = ""         # the old level may not exist for the new model
                    if new_effort:
                        x["effort"] = new_effort
            await self.ctx.update_settings({"agents": agents})
            applied.append("new tasks (saved as the default)")
        pretty_model = names_now.get("model") or next(
            (c["name"] for c in ((info["model"] or {}).get("choices") or []) if c["value"] == new_model), new_model)
        bits = ([f"model {pretty_model}"] if new_model else []) + ([f"effort {new_effort}"] if new_effort else [])
        return {"ok": True, "model": new_model, "effort": new_effort, "applied": applied,
                "message": f"{a.name}: {' and '.join(bits)} for {' and '.join(applied)}."}

    # ------------------------------------------------------------------ status / commands
    def module_status(self) -> tuple[str, str, str]:
        agent = self.agent_cfg()
        if agent is None:
            return "warn", "No agent set up", "Add a coding agent below."
        t = self.task
        if t is not None and t.status == "needs_permission":
            return "warn", f"Needs you · {t.project.name}", "Waiting for your OK"
        if t is not None and t.status == "needs_input":
            return "warn", f"Needs you · {t.project.name}", "The agent asked a question"
        if t is not None and t.running:
            return "on", f"Running · {t.project.name}", t.task[:200]
        if self.last_test and not self.last_test.get("ok") and self.last_test.get("agent") == agent.name:
            return "err", "Agent failed its test", self.last_test.get("error", "")
        return "on", f"Ready · {agent.name}", ""

    def status_dict(self) -> dict:
        t = self.task
        return {"task": t.card_data() if t else None, "agent": (self.agent_cfg().name if self.agent_cfg() else None),
                "projects": [p.name for p in self.cfg.projects], "policy": self.cfg.permission_policy}

    def list_tasks(self) -> list[dict]:
        out = list(self.history)
        if self.task is not None and all(h["task_id"] != self.task.id for h in out):
            out.insert(0, self.task.summary())
        return out

    async def _cmd_reply(self, data: dict, client=None) -> dict:
        return await self.reply(str((data or {}).get("text") or ""))

    async def _cmd_test(self, data: dict, client=None) -> dict:
        """initialize only (never a session or a prompt): agent info, auth methods, capabilities."""
        name = str((data or {}).get("agent") or "")
        agent = next((a for a in self.cfg.agents if a.name == name), None) if name else self.agent_cfg()
        if agent is None:
            return {"ok": False, "error": f"no agent named {name!r}" if name else "no agent set up"}
        cwd = self.ctx.data_dir / "test"
        cwd.mkdir(parents=True, exist_ok=True)
        out: dict = {"ok": False, "agent": agent.name}
        conn = None
        try:
            conn = self._connection(agent, str(cwd))
            init = await conn.start()
            caps = init.get("agentCapabilities") or {}
            out.update(ok=True, protocol_version=init.get("protocolVersion"), agent_info=init.get("agentInfo") or {},
                       auth_methods=[{"id": m.get("id"), "name": m.get("name"), "type": m.get("type", "agent")}
                                     for m in conn.auth_methods],
                       capabilities={"load_session": bool(caps.get("loadSession")),
                                     "prompt": caps.get("promptCapabilities") or {},
                                     "mcp": caps.get("mcpCapabilities") or {},
                                     "session": caps.get("sessionCapabilities") or {}})
        except ACPError as e:
            out["error"] = str(e)[:400]
            if conn is not None and conn.stderr_tail:
                out["log"] = list(conn.stderr_tail)[-5:]
        finally:
            if conn is not None:
                await conn.close()
        self.last_test = out
        self._status_changed()
        return out


def _text(content: Any) -> str:
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text") or "")
        if content.get("type") == "resource_link":
            return f"[{content.get('name') or content.get('uri') or 'link'}]"
        return ""
    if isinstance(content, list):
        return "".join(_text(c) for c in content)
    return ""
