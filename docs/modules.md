# Connor modules: building optional features

This guide is meant to be enough to build a new module from scratch. It covers how modules fit
into Connor, the complete module API, the core functions a module may use, the UI contract,
security and testing rules, a checklist, and a full worked example ("pomodoro timer").

Contents

1. [What a module is](#1-what-a-module-is)
2. [Architecture and dependency rules](#2-architecture-and-dependency-rules)
3. [Anatomy of a module](#3-anatomy-of-a-module)
4. [Module API reference](#4-module-api-reference)
5. [Lifecycle and threading](#5-lifecycle-and-threading)
6. [Settings, migrations and secrets](#6-settings-migrations-and-secrets)
7. [Tools](#7-tools)
8. [Core functions a module can use](#8-core-functions-a-module-can-use)
9. [UI contract](#9-ui-contract)
10. [Hub protocol of the module manager](#10-hub-protocol-of-the-module-manager)
11. [Security rules](#11-security-rules)
12. [Testing](#12-testing)
13. [Checklist](#13-checklist)
14. [Worked example: a pomodoro timer](#14-worked-example-a-pomodoro-timer)
15. [MCP servers: stdio programs, private installs, integrations](#15-mcp-servers-stdio-programs-private-installs-integrations)
16. [Coding agents over the Agent Client Protocol](#16-coding-agents-over-the-agent-client-protocol-coding_agent)
17. [User modules: package format, hot-swap, check script, the coding agent](#17-user-modules-package-format-hot-swap-check-script-the-coding-agent)
18. [Hermes](#18-hermes-hermes)

---

## 1. What a module is

Connor's **core** is always there: the hub, settings, keyring, database, agent/LLM, voice
(speech-to-text engines, TTS, hotkeys, wake word, earcons, audio devices and the shared "Listen
to" capture), scheduler/timers, memory/notes/todos, calculator/units/time, Wikipedia/define,
weather, display cards (text, list, sources, translation, fact check), image search, vision and
captures, OCR/QR, system status, PC control and the SteamVR overlay.

A **module** is an optional feature the user can switch on and off at runtime in the **Modules**
tab, without restarting Connor. When a module is off, its tools are not offered to the model,
its prompt text is gone, its hub commands and event listeners are removed, its services are
stopped, its UI tab and chat sub-tabs are hidden, and its card kinds no longer pop up in VR. Its
settings are kept.

Installed modules:

| id | what it owns |
|---|---|
| `markets` | `crypto_price`, `stock_quote`, `currency_convert`; the `price` card (+ VR pop-up). `yfinance` is optional (stocks only). |
| `song_id` | `identify_song` (Shazam via RapidAPI), the `song` card, the Shazam key. Uses the core's shared "Listen to" capture. |
| `live_translation` | the live interpreter (Azure Speech translation, or local recognition plus a core translator), `start/stop_translation`, `translation_status`, the `live_translation` card, VR subtitles (through the VR core's subtitle-bar API). |
| `vrchat` | Connor's replies (and live-translation lines) in the VRChat chatbox over OSC. Future VRChat features belong here. |
| `discord` | the hidden background Discord client, the persona (auto-replies and safety holds), the Discord tools, the Discord sub-tab of Chat (one conversation per friend and group), the Discord tab, `discord_draft` / `discord_autoreply` cards, friends' names as vocabulary. Persona profiles are core (`connor/personas`, the Voices tab), because Connor uses them with this module off. The module adds to them through `connor/personas/registry.py`: the owner's example lines and sample replies on Discord. |
| `coding_agent` | a generic Agent Client Protocol client: coding tasks on the user's ACP agent in their project folders (`coding_task_*` tools, the live `coding_task` card, permission prompts, follow-ups). See section 16. |
| `hermes` | the Hermes agent on this PC, in both directions: `hermes_ask` (the only eager tool) with its own permission policy and a Terminal and code setting, the `hermes_task` card, and `scripts/connor_mcp.py`, the MCP shim Hermes starts to reach Connor. See section 18. |
| `mcp_servers` | MCP servers the user adds - by URL (streamable HTTP / legacy SSE) or as a program Connor starts (stdio); their tools become `mcp_<server>_<tool>`. Private npm and Python (uv) installs into `Connor\tools\mcp\`. **Integrations** give a server curated tools instead: `foobar2000` (service `music`, the `music_*` tools, the `music_track` card, album art, library artists as speech vocabulary). See section 15. |

## 2. Architecture and dependency rules

```
                      +---------------------------------------------+
                      | core (connor/*)                             |
  UI (Electron) <---->|  hub  settings  secrets  db  agent  voice   |
  WebSocket hub       |  vr   tools registry  cards registry        |
                      |  history sources  prompts  vocab            |
                      |        ^                                    |
                      |        |  registries / hub / services only  |
                      |  connor/modules/__init__.py  (ModuleManager)|
                      +--------|------------------------------------+
                               | discovers, starts, stops
               +---------------+----------------+
               |               |                |
         modules/markets  modules/discord  modules/<yours>
```

Rules (enforced by `core/tests/modules/test_import_direction.py`):

- **Core code never imports a module package** (`connor.modules.<id>...`). It may import the
  manager (`connor.modules`), `connor.modules.base`, `connor.modules.migrate` and the module check
  `connor.modules.check`. Core features talk to
  modules only through registries (tools, card kinds, history sources, prompt fragments,
  vocabulary), hub events and `core.services[...]` lookups by name.
- **Modules never import each other.** They cooperate through hub events (e.g. `vrchat` listens
  to the `interpreter.subtitle` events of `live_translation`) or by declaring
  `requires.modules`. A module may import any core code and its own package.
- A module's UI lives in `app/renderer/modules/<id>.js` (+ helper files), registered with
  `defineModule()`. Core tabs never import module UI files directly, except
  `app/renderer/modules/index.js`, the list of all of them.
- Shared plumbing that more than one module needs goes into the core as a generic utility, not
  into a module (examples: `connor/mcp_client.py`, `connor/acp.py`, `connor/speakable.py`,
  `connor/voice/listen.py` capture, `connor/translate/`, the VR subtitle bar).

## 3. Anatomy of a module

```
core/connor/modules/<id>/
    __init__.py        one-line docstring (the package must exist for discovery)
    module.py          MODULE = <YourModule>() - the spec + hooks. Keep imports light:
                       discovery imports this file at startup and whenever settings load.
    settings.py        the pydantic settings model (optional)
    service.py         long-lived state / background work (optional)
    tools.py           @tool functions (optional; listed in Module.tools)
    ...                anything else the module needs
app/renderer/modules/<id>.js     UI: defineModule({id, section, cards, tab, chat, panel})
app/renderer/modules/index.js    add `import './<id>.js';`
core/tests/modules/test_<id>.py  tests
```

Discovery (`connor.modules.discover()`): every sub-package of `connor/modules/` whose name does
not start with `_` and which has a `module.py` exporting `MODULE`. `MODULE.id` must equal the
package name. A module that fails to import is listed as broken (red LED, error text) and never
affects the others.

## 4. Module API reference

Import from `connor.modules.base` (re-exported by `connor.modules`):
`Module, ModuleContext, Requires, Status, CardKind`.

### 4.1 `class Module` - class attributes

| attribute | type | default | meaning |
|---|---|---|---|
| `id` | `str` | (required) | `[a-z0-9_]+`, equals the package name. Used in settings keys, tool ownership, hub command prefixes. |
| `name` | `str` | (required) | shown in the Modules tab. |
| `description` | `str` | `""` | one or two plain sentences for users. |
| `version` | `str` | `"1.0"` | shown next to the name. |
| `default_enabled` | `bool` | `False` | on/off for users without an explicit choice (`settings.modules.enabled[id]`). |
| `requires` | `Requires` | `Requires()` | see 4.3. Unmet = the module cannot run. |
| `settings_model` | `type[BaseModel] \| None` | `None` | pydantic model stored at `settings.modules.<id>`. |
| `secrets` | `dict[str, str]` | `{}` | keyring names -> labels the module uses; listed in the Keys tab (tagged with the module id). |
| `tools` | `list[str]` | `[]` | dotted module paths imported when the module starts (their `@tool`s belong to the module). |
| `cards` | `list[CardKind]` | `[]` | card kinds the module emits (registered while running). |
| `ui` | `dict` | `{}` | `{"order": int}` (sort order in the Modules tab, lower first, default 100), `{"tab": {"id", "label"}}` (the module contributes a tab), `{"chat_subtabs": True}` (it contributes chat conversations). Informational for the UI; the renderer file does the work. |

### 4.2 `class Module` - hooks

All hooks receive the module's `ModuleContext` (`ctx.core` is the Core). They run on the event
loop thread. Exceptions are caught and logged; they never take down the core.

```python
async def start(self, ctx: ModuleContext) -> None
    # Bring the module up: create services (ctx.add_service), hub commands (ctx.command),
    # event listeners (ctx.on_event), history sources... Raising = the module goes to "err"
    # and everything registered so far is undone. Time limit: 20 s.

async def stop(self, ctx: ModuleContext) -> None
    # Undo what start() did that the context doesn't track (see 5.2). Time limit: 8 s.

def prompt(self, ctx) -> str | None
    # Text added to the system prompt's "Tools" section while the module runs, as one bullet
    # ("- " is added if missing). It is part of the CACHED prompt prefix: keep it static for a
    # given settings state - no clock, counters, live status or per-turn data.

def turn_hint(self, ctx, text: str) -> str | None
    # A short note added to the CURRENT user message only (never to the cached prompt or the
    # stored history), e.g. which of the module's tools fit what was just asked. Called on every
    # message: in-memory work only, None when nothing fits.

def vocab_words(self, ctx) -> list[str]
    # Names speech recognition should know AND may correct near-misses to (people, contacts).
    # Called on every utterance: return cached data, no I/O.

def vocab_bias(self, ctx) -> list[str]
    # Words that only bias the recognizers (titles, artists, product names); never used for
    # post-correction. Capped by the core (MUSIC_WORDS_MAX = 30). Cached data only.

def status(self, ctx) -> Status | dict | None
    # Current LED + text, polled every 5 s while running and after settings changes.
    # None = "on, Running" (or the last ctx.set_status push). Must be cheap and non-blocking.

def on_settings(self, ctx, new, old) -> None
    # settings.modules.<id> changed; new/old are settings_model instances. Runs on the thread
    # that saved the settings (usually the loop; can be a worker thread) - schedule async work
    # with ctx.hub.loop.call_soon_threadsafe / ctx.hub.run_coro_threadsafe.

def on_secrets_changed(self, ctx, name: str) -> None   # may be async
    # Any keyring secret was set or cleared (name only, never the value).
```

### 4.3 Value types

```python
@dataclass
class Requires:
    python: list[str] = []      # importable top-level names, e.g. ["yfinance"]
    secrets: list[str] = []     # keyring names that must be set
    modules: list[str] = []     # other modules that must be running (started first if wanted)
    platform: str | None = None # sys.platform prefix, e.g. "win32"
```

Unmet requirements: the module does not start; `modules.list` reports `available: false`,
`missing: [human-readable reasons]` and the LED is red with the first reason. The user's choice
(enabled) is kept: when the missing secret is set (`secrets.set`), the manager starts the module
by itself. Use `requires` only for hard needs; for optional extras report a `warn` status instead
(markets does this for `yfinance`).

```python
@dataclass
class Status:
    led: Literal["on", "warn", "err", "off"] = "off"
    text: str = ""      # short, shown next to the LED (e.g. "Connected · 12 tools")
    detail: str = ""    # tooltip / longer explanation
```

LED meaning (same as everywhere else in the UI): `on` green = working; `warn` amber = working
with a problem, or waiting (connecting, not logged in); `err` red = not working; `off` dark =
switched off / idle by choice. Never put secrets, raw speech or message contents in status text.

```python
@dataclass
class CardKind:                        # connor/cards.py
    kind: str                          # the card kind you emit with ctx.card(kind, data)
    label: str = ""                    # short tag (pop-up caption)
    popup: Callable[[Canvas, dict, dict], str] | None = None   # VR pop-up renderer -> title
    popup_images: Callable[[dict], list[str]] | None = None    # image URLs fetched first
    popup_eligible: Callable[[dict], bool] | None = None       # pop up only when True
    popup_seconds_factor: float = 1.0  # 1.5 for images / covers
    conversation: Callable[[dict], str | None] | None = None   # chat conversation ("general")
    replay: bool = True                # False: a history source re-creates these items
    shareable: bool = True             # the Discord persona may offer it to a friend as a picture
```

A kind without `popup` never pops up in VR (drafts, live boxes, long content) or on the desktop overlay, which uses the same rule. Set `shareable=False` on any card a friend would never want or that can hold private things (coding work, drafts, live transcripts); new cards are shareable unless you do.

### 4.4 `ModuleContext` reference

Everything registered through the context is undone automatically when the module stops.

| member | meaning |
|---|---|
| `ctx.module_id`, `ctx.module`, `ctx.core`, `ctx.hub` | identity and core handles |
| `ctx.log` | `logging.getLogger("connor.modules.<id>")` |
| `ctx.settings` | this module's settings object (the `settings_model` instance), always current |
| `ctx.app_settings` | the whole `Settings` (general, llm, stt, tts, vr...) - read only |
| `await ctx.update_settings(patch)` | validate + save `settings.modules.<id>` and broadcast `settings`; returns the new section |
| `ctx.secret(name)` | keyring value or `None` (env `CONNOR_<NAME>` overrides, for tests) |
| `ctx.data_dir` | `data/modules/<id>/` (created on first use) - the module's own files |
| `ctx.cache_dir` | `data/cache/<id>/` - safe to delete any time |
| `ctx.file_url(path)` | URL the UI / VR panel can load for a file under `data/` |
| `@ctx.command(name)` | register a hub command `fn(data, client)` (sync or async); name it `<id>.<verb>` |
| `ctx.on_event(fn)` | observe every hub event `fn(type, data)` (sync or async, loop thread) |
| `ctx.on_app_settings(fn)` | listen to any settings change `fn(settings, changed_sections)` |
| `await ctx.emit(type, data)` / `ctx.emit_threadsafe(...)` | broadcast an event to all UI clients |
| `await ctx.card(kind, data, turn_id=None)` | show a card (persisted in chat history) -> card id |
| `await ctx.notify(title, text, level="info", haptic=False)` | toast on desktop + VR |
| `await ctx.confirm(title, detail, kind, auto_approve_s=None, spoken=None, timeout=None, soft_title=None, soft_spoken=None)` | ask the user; how it asks follows `kind` and the user's Confirmations settings (see 8.1) |
| `await ctx.say(text)` | speak a short sentence (no-op when TTS is off) |
| `ctx.service(name)` | `core.services.get(name)` (core: `voice`, `agent`, `vr`, `scheduler`, `db`) |
| `await ctx.add_service(svc)` | start `svc` (needs `.name`, `start()`, `stop()`) and register it in `core.services`; stopped + removed in reverse order on stop |
| `ctx.spawn(coro, name=None)` | background task, cancelled when the module stops |
| `ctx.add_cleanup(fn)` | run `fn()` (sync or async) on stop |
| `ctx.on_hotkey(name, combo, fn)` | a global hotkey while the module runs. `fn(pressed)` runs on the event loop, on press and on release. Call again to change the keys, `""` = none. Returns `""`, or why the keys can't be used: one combination fires one binding, so Connor's own keys are refused |
| `ctx.on_vr_action(action, fn)` | a controller button while the module runs: an action in `vr/actions.json` and `MODULE_ACTIONS` (`docs/vr-bindings.md`, Adding an action). `fn(pressed)` runs on the event loop; a held action is released if SteamVR goes away |
| `ctx.add_history_source(prefix, source)` | chat conversations `<prefix>:<name>` (see 8.3) |
| `ctx.set_status(led, text, detail="")` | push a status now (thread-safe) |

## 5. Lifecycle and threading

### 5.1 Order of events

1. **Discovery** (process start, and lazily when settings are first validated):
   `module.py` of every module is imported; settings models and secret labels are registered.
2. **Settings load**: `settings.modules.<id>` is validated with the module's model (invalid
   stored fields are dropped one by one, never the whole section); pending migrations run first
   (section 6.3).
3. **Core services start** (`connor/core.py: SERVICE_MODULES`: db, voice, agent, scheduler, vr).
4. **Modules start**, in `ui.order` then id order, each one that is wanted (`enabled`) and whose
   requirements are met: tools imported, card kinds registered, `start(ctx)` awaited.
5. At runtime: `modules.enable` / `modules.disable` (Modules tab), or a settings patch of
   `modules.enabled`, start/stop modules immediately. Disabling a module also stops modules that
   require it.
6. **Shutdown**: modules stop in reverse order (each `stop(ctx)` + context teardown), then the
   core services.

### 5.2 What the context undoes for you

When a module stops (disabled, failed to start, or Connor exits), the manager:
cancels `ctx.spawn` tasks; stops and unregisters services added with `ctx.add_service`
(reverse order); runs `ctx.add_cleanup` callbacks; removes hub commands, event listeners,
settings listeners and VR frame handlers; unregisters card kinds and history sources.

It also **adopts** hub commands, event listeners, settings listeners and frame handlers that
your services registered *directly* (`hub.command(...)`, `hub.on_event(...)`,
`settings.on_change(...)`) **during `start()`** - so wrapping an existing service class is
enough. Anything registered later (after `start()` returned) must go through the context or be
removed in `stop()`.

Tools stay in the registry but are only offered/callable while the module runs. Tools you
add dynamically (`registry.add(ToolSpec(..., module=<id>))`) you must remove yourself
(`registry.remove(name)`), as `mcp_servers` does.

### 5.3 Failure isolation

`start()` raising or timing out, or `status()` raising: logged with the module id, the module
shows a red LED with the error, the rest of Connor carries on. `stop()`, `prompt()`, `turn_hint()`
and the vocabulary hooks raising: logged and skipped; the LED doesn't change. Never catch-and-ignore
everything inside your module either: report problems through `status()` so the user sees them.

### 5.4 Threads

- Everything in the module API runs on the **asyncio event loop** (`ctx.hub.loop`) unless noted.
  Never block it: use `await asyncio.to_thread(fn)` (or `ctx.core` tools' `ctx.run_sync`) for
  disk, CPU-heavy or blocking library calls, and timeouts on network calls.
- From other threads (SDK callbacks, device threads): use `ctx.emit_threadsafe(...)`,
  `ctx.hub.run_coro_threadsafe(coro)` or `ctx.hub.loop.call_soon_threadsafe(fn)`. Settings
  listeners and `on_settings` can run on the thread that saved settings.
- Long-running work: an `asyncio` task via `ctx.spawn`, or a daemon thread you stop in
  `stop()` (with a deadline: never let shutdown hang; the core force-exits after 10 s).

## 6. Settings, migrations and secrets

### 6.1 Settings

```python
class PomodoroSettings(BaseModel):
    focus_min: int = Field(25, ge=1, le=180, title="Focus", description="Minutes per focus session")
```

- Stored in `data/settings.json` under `modules.<id>`; `modules.enabled.<id>` is the on/off
  switch. Defaults fill in automatically for new fields and new modules.
- Read: `ctx.settings.focus_min` (module code), `ctx.module_settings` (in a tool of the module),
  `core.settings.s.modules.section("<id>")` (anywhere).
- Write: `await ctx.update_settings({"focus_min": 30})`, or
  `core.settings.update({"modules": {"<id>": {...}}})` then emit `settings`. Updates are
  validated strictly (a bad value raises and nothing is saved).
- UI binds to `modules.<id>.<field>` (see 9.2). `title` / `description` / `ge` / `le` /
  `Literal` show up in the generic settings form; mark internal fields with
  `Field(..., json_schema_extra={"hidden": True})`.
- A tuning knob most people never change goes in the Advanced tab instead: `Field(30, title="Keep
  open", description="Minutes", json_schema_extra={"advanced": True, "group": "Pomodoro"})`. Built-in
  modules write the same thing with `advanced(30, group="Pomodoro", title=..., description=...)`
  from `connor.config`. It works with no UI code: the field leaves the generic form and `m.form`,
  and the Advanced tab draws it, with a Default button and a place in Find, while the module is
  enabled. The key doesn't change, so moving a field there moves no saved value. Don't also bind it
  in your own section: a setting has one control.
  Extras: `group` (the box it goes in; without one, your module's name), `labels` (names for a
  `Literal`'s values, or they show raw), `options` (a fixed list for a plain string), `ui_min` /
  `ui_max` (limits the control applies, softer than `ge` / `le`), `required` (refuse an empty value).
- **Never mark a safety, permission, privacy or confirmation setting advanced**, nor a limit on what
  gets sent. These stay in plain view, and `core/tests/test_advanced_settings.py` fails on the built-in ones.
- Never store secrets, tokens or personal message content in settings.

### 6.2 Settings changes

Prefer `Module.on_settings(ctx, new, old)`. If a service needs to react itself (e.g. close a
connection when its URL changes), register `settings.on_change(fn)` in its `start()` (adopted)
and check `"modules" in changed`, then compare its own section.

### 6.3 Migrations (`connor/modules/migrate.py`)

When a feature that used to live elsewhere becomes a module, add a migration **step** that
moves the old keys into `modules.<id>` and decides the initial on/off state - "whatever the user
had before keeps working":

```python
@step("pomodoro")
def _pomodoro(raw: dict) -> None:
    old = section(raw, "timers_extra")                       # an old top-level section
    move(old, module_section(raw, "pomodoro"), {"focus": "focus_min"})
    set_enabled(raw, "pomodoro", bool(old.get("enabled", False)))
```

Guarantees: steps run once each (recorded in `modules.migrated`), in order, on the raw JSON
before validation; the untouched file is copied to `settings.backup-<timestamp>.json` first; a
failing step is logged and retried on the next start; fresh installs mark every step done.
Never move or rename user data on disk in a migration (databases, caches, exports): keep using
the old paths from the module code instead.

### 6.4 Secrets

- Declare names in `Module.secrets` (`{"weather_api_key": "Weather station API key"}`); they
  appear in the Keys tab (tagged with the module) even while the module is off, so the user can
  add the key before enabling it. Dynamic names: `connor.secrets.register(name, label, owner=id)`.
- Read with `ctx.secret(name)` / `connor.secrets.get(name)`. Stored in Windows Credential
  Manager via `keyring` (service "Connor"); env var `CONNOR_<NAME>` overrides (tests/dev).
- Set from UI: `secrets.set {name, value}` (Keys tab) or your own command that calls
  `connor.secrets.set(name, value)` and emits `secrets` (as `mcp_servers.set_token` does).
- Never log, emit, show or put secrets in settings, card data, tool results or status text.

## 7. Tools

```python
from connor.tools.base import ToolContext, ToolResult, tool

@tool(
    name="pomodoro_start",                       # ^[a-zA-Z0-9_-]{1,64}$, unique across Connor
    description="Start a pomodoro ... Use for 'start a pomodoro'.",   # what + when, for the model
    params={"type": "object", "properties": {"minutes": {"type": "number"}}},  # JSON Schema
    category="info",                             # informational
    eager=False,                                 # True: sent with every request (see below)
    smart=False,                                 # move the turn to the smart model: "vision" (it looks at an image:
                                                 # llm.route_to_smart is not "never"), True (either routing choice).
                                                 # category="pc" follows llm.route_to_smart = "captures_and_pc"
    enabled=None,                                # optional predicate(core) -> bool
)
async def pomodoro_start(ctx: ToolContext, minutes: float | None = None) -> ToolResult:
    ...
    return ToolResult.text("Pomodoro started: ...")
```

- **Ownership**: a tool defined in a file under `connor/modules/<id>/` belongs to that module
  automatically (`ToolSpec.module`); list the file in `Module.tools`. The registry offers it only
  while the module runs and refuses calls otherwise. Dynamic tools pass `module=<id>`.
- **Eager vs deferred**: with Anthropic models Connor sends only *eager* tools with every
  request; the rest are found on demand through the tool-search tool (cheaper prompts, more
  tools). Mark everyday, latency-sensitive tools `eager=True` (markets' prices, the main music
  controls); leave rarely used / many tools deferred (all MCP server tools).
- **ToolContext**: `ctx.settings` (all settings), `ctx.module_settings`, `ctx.http` (shared
  `aiohttp.ClientSession`, 20 s default timeout, Connor user agent), `ctx.secret(name)`,
  `ctx.service(name)`, `await ctx.card(kind, data)` (tied to the turn), `await ctx.notify(...)`,
  `await ctx.confirm(title, detail, kind, auto_approve_s=None, spoken=None, soft_title=None, soft_spoken=None)`,
  `await ctx.run_sync(fn, *a)` (worker thread), `ctx.file_url(path)`, `ctx.turn_id`, `ctx.core`.
- **ToolResult**: `ToolResult.text(s)`, `ToolResult.error(s)` (`is_error`), `ToolResult.image(img,
  caption)` (bytes/path/PIL -> JPEG for the model), `.add_text(s)`. Plain `str` returns are
  wrapped. Exceptions become an error result automatically (`"<tool> failed: ..."`).
- **Result text is the model's only view** of what happened: compact, factual, no secrets. Put
  rich detail in a card. Tell the model what to say when phrasing matters ("Reply with exactly:
  ...", as `start_translation` does).
- **Confirm-gate** anything that sends, deletes, buys, changes settings outside Connor or acts
  on other people's data (8.1). The system prompt tells the model not to ask "are you sure?"
  itself - the tool asks.

## 8. Core functions a module can use

### 8.1 Hub (`ctx.hub`, connor/hub.py)

```python
await hub.emit(type, data)                 # broadcast to every UI client + in-process listeners
hub.emit_threadsafe(type, data)            # from any thread
hub.state                                  # {"listening","thinking","speaking","hearing","continuous",
                                           #  "wake","vr":{...},"stt_ready","tts_ready"}
await hub.set_state(**kw)                  # only for core-owned keys; prefer your own events
await hub.card(kind, data, turn_id=None)   # -> card_id
await hub.notify(title, text="", level="info"|"warn"|"error"|"alarm", haptic=False, speak=False)
approved = await hub.confirm(title, detail="", kind="generic", timeout=None,
                             auto_approve_s=None, spoken=None, soft_title=None, soft_spoken=None)
hub.confirm_policy(kind)                   # -> Policy(soft_s or None, ask_s, never): how that kind asks now
hub.user_talking() -> bool                 # the user is speaking right now
```

`confirm` shows a dialog on the desktop and the VR panel and reads `spoken` (or "<title>? Say yes
or no.") aloud; the user can click or say yes/no. Timeout = `False`; `timeout=None` waits the
user's Ask wait (`settings.confirm.ask_timeout_s`, 90 s by default). **How it asks follows
`kind`**: the user's Confirmations settings (General tab, docs/protocol.md "Confirmations") can
make a built-in kind a **soft confirmation** that goes ahead by itself after N s unless the user
cancels (button, "stop"/"no", or saying anything else); it never fires while they are
mid-sentence, or **Don't ask**, where `confirm` returns True at once with no dialog (the log still
records the kind). Both only for PC commands (`shell`, `close_app`) and Discord sends (`discord`,
`discord_image`, `discord_bridge_start`); the other kinds are decided by the module's own setting
(an MCP server's Confirm; the Permissions of Hermes and the coding agent for the agent's requests, for
starting a coding task and for Hermes asking Connor to change something, where Allow all means no
question) and always ask once they reach the hub, and `power`, `kill`, installs, `discord_safety`,
`hermes` and deleting a coding task's session always ask. Then the hub speaks what is about to happen instead of a question (built from
`spoken` or the title; pass `soft_spoken=` for your own words, `{seconds}` becomes the wait) and
shows `soft_title` if given. A user module's own kinds always ask. `auto_approve_s=5` makes one call
soft by itself - use it only for actions the user explicitly asked for that are easy to undo or
low-risk. `kind` is also a tag the UI may use for routing (e.g. `discord_safety` confirms appear in
that friend's chat tab). Keep `title` short (a question), put specifics in `detail`, and never
speak ids or paths: pass `spoken=` when the title contains them.

### 8.2 Cards and chat history

- `await ctx.card(kind, data)` emits `card {card_id, kind, data, turn_id}`; the desktop chat and
  the VR panel render it with the registered renderer (9.3); unknown kinds fall back to a
  key/value table.
- Data must be JSON-serialisable. URLs to local files: `ctx.file_url(path)` (files must live
  under `data/`). They are stored as `connor-file:/<rel>` in history and rebuilt per session, so
  images keep working after restarts.
- Every card is persisted in `chat_log` (conversation from `CardKind.conversation`, default
  `general`) and replayed by `history.get` unless `CardKind.replay=False`.
- A card that changes later (a live box): emit once, update the UI through your own events, and
  rewrite the stored data with `await connor.agent.history.update_card_data(kind, key, value,
  data)` (matched by a stable key in the data, e.g. `session_id`).

### 8.3 History sources (extra chat conversations)

```python
class MyHistory:
    prefix = "pager"
    async def items(self, name: str | None, limit: int, before: float | None, earlier: bool = False):
        ...  # -> (items oldest first, has_more); name=None: items for the "All" view
    async def conversations(self) -> list[dict]:
        ...  # [{"id": "pager:alice", "label": "alice", "kind": "pager", "last_ts": ...}]
ctx.add_history_source("pager", MyHistory())
```

Items are dicts with `type`, `ts`, `conversation` plus your fields; custom `type`s are rendered
by your chat hook (9.5). The Discord module's persona service is the reference implementation
(`DM` and `draft` items).

### 8.4 VR (`ctx.service("vr")`, connor/vr/service.py)

```python
vr.connected -> bool                        # SteamVR attached (Connor never launches SteamVR)
await vr.show_image(url_or_path, caption="")
await vr.haptic(hand="both", duration_ms=40, amplitude=0.5)
vr.subtitle_show(pil_rgba_image, width_m, distance_m) -> bool   # the subtitle bar overlay
vr.subtitle_hide()
vr.take_pending_capture(max_age_s=20) -> capture_id | None
await vr.capture_view() -> Capture
vr.on_action(name, fn) -> undo              # prefer ctx.on_vr_action (4.4)
```

**Answer pop-ups** come from your `CardKind.popup`: `popup(canvas, data, images) -> title`, drawn
on `connor.vr.popup.Canvas` (720 px wide): `c.text(s, size=26, color=TEXT, bold=False,
max_lines=3, indent=0)`, `c.gap(px)`, `c.image(pil, max_w, max_h, x=None, advance=True)`,
`c.y` (current height); helpers `popup.num(v)`, `popup.sparkline(c, values, color)`; colours
`ACCENT, TEXT, DIM, UP, DOWN`. Images listed by `popup_images(data)` are fetched first and
passed as `images[url] -> PIL image`. Pop-ups are optional (`vr.popup_cards`) and the newest
card wins; keep them glanceable. Rendering runs in a worker thread: keep it pure.

### 8.5 Voice (`ctx.service("voice")`, connor/voice/service.py)

```python
await voice.say(text)                 # one-shot speech (respects tts.enabled); prefer ctx.say
reply = voice.open_reply(turn_id); reply.feed(delta); await reply.close()   # streaming speech
await voice.stop_speaking()
voice.is_speaking -> bool
voice.play_earcon(kind)               # "listen_start" "listen_stop" "error" "notification" "alarm"
                                      # "continuous_on" "continuous_off" "tick" "thinking"
                                      # "chatbox_start" "chatbox_stop" "chatbox_fail"
voice.vocab_words() -> list[str]      # everything the recognizers are biased toward
voice.on_utterance(cb)                # async cb(text, meta) - the agent's hook; modules should
                                      # not compete with the agent for utterances
# speech that isn't meant for Connor (the vrchat module's speech.py is the worked example)
voice.reserve_mic(owner); voice.release_mic(owner)   # Connor's always-open listeners hear silence
voice.open_mic(on_chunk)              # shared-mode stream of the STT mic: start / stop
voice.open_stream(engine, locale, on_partial=None)   # "azure" | "webspeech": push / start / finish / abort
voice.open_translation_stream(locale, to_lang)       # Azure hears and translates: .translation after finish
voice.stream_ready(engine) -> (ok, why)
voice.record_stream_seconds(seconds, what)           # Azure audio you streamed, for the monthly count
```

- Contribute vocabulary with `vocab_words` / `vocab_bias` (4.2), not by editing settings.
- **Speech for something other than Connor.** Reserve the mic while you capture, or Connor's barge-in
  monitor and voice activation can hear it and act on it. The talk key still works: while
  `hub.state["listening"]` is true the mic is Connor's, so pass `deaf=` to `ContinuousListener` and let
  your capture hear silence. Don't emit `stt.*` events.
- **Wake-word privacy (hard rule).** In voice-activated mode everything the microphone hears
  passes `connor/voice/wake_gate.py`; only text after the wake word leaves it. Modules must never
  read raw recognizer output from an always-open mic, or log/store/emit speech that did not pass a
  gate. A module with an always-on feature uses `connor/voice/gated.py`: `GatedSpeech.hear()` returns
  a `GateOutput` or None and keeps the transcript, with a local `SpeechToText` only, and the module
  reports nothing about what didn't pass, not even that someone spoke. That gate is anchored: the
  wake word counts only as the first thing said. Capturing PC audio or the room for a feature the
  user asked for (song ID, live translation) is fine while that feature runs.
- **Audio capture**: `connor.voice.listen` (the shared "Listen to" device, `stt.listen_device`):
  `await listen.capture_audio(ctx, target, seconds)`, `await listen.resolve_target(settings)`,
  `listen.DeviceStream(target, on_chunk, rate=16000)` for continuous capture, hub commands
  `listen.devices` / `listen.test`. The Voice tab shows the "Listen to" box only while a module
  that uses it runs: add your module id to `listenUsers` in `app/renderer/tabs/voice.js`.
- **TTS speaking rules** (what Connor says aloud): short spoken sentences, no markdown, no URLs,
  and never ids, file names, paths, error codes, tokens or JSON. Put details on screen (card,
  notify detail) and say the headline. Errors: show them; at most say "that didn't work".

### 8.5a Translating speech (`ctx.service("translate")`, connor/translate/)

Two small interfaces, so a feature that turns speech into another language needs nothing from
`live_translation`, and neither module imports the other. Both are blocking: call them from one
worker thread of your own, never from the event loop. Whoever calls `load()` must call `close()`,
on every path. Nothing is held before `load()`.

```python
from connor.voice.local_stt import open_stt

stt = open_stt(ctx.core, language="en")  # SpeechToText, connor/voice/local_stt.py
tr = ctx.service("translate").lease("gemma")    # or "translategemma", "llm"; a Translator, connor/translate/base.py
ok, why = tr.ready()                     # False: show `why`, it's written for the user
stt.load(); tr.load()

r = stt.transcribe(segment.audio, language="en", speech_s=segment.speech_ms / 1000)
# no known language: pass languages=("en", "ja") instead, never leave Whisper an open guess
t = tr.translate(r.text, r.language, "ja", glossary={"world": "ワールド"})   # translategemma ignores it, see below

tr.close(); stt.close()
```

- `SpeechToText.transcribe(audio, *, language=None, languages=None, speech_s=None) -> Transcript`:
  16 kHz mono float32 audio that Silero already cut (`voice/vad.py`: `SileroStream`, `Segmenter`).
  Use `Transcript.text`, `.language`, `.dropped` and `.language_probs`. The text never goes to the
  logs. Whisper is shared with Connor's own STT, and calls queue behind each other. To use another
  engine, match the protocol and return it from `open_stt`.
- `open_stt(core, *, engine="", language="")` picks the engine. `engine` is `"whisper"`, `"parakeet"` or
  `"parakeet_gpu"`, and empty follows `stt.engine`. `language` is what the audio is in, and empty means
  not known. Parakeet is English only, so it comes back only for audio known to be English, and only when
  it can run; the GPU engine falls to the CPU one. In every other case you get Whisper, so the language
  always fits. `stt.id` says which you got: tell the user when it isn't what they chose. Parakeet doesn't
  detect languages and raises on any other `language`. On the CPU it needs no GPU memory, and neither
  logs text. If the GPU server fails during a session, `transcribe` hands that line and the rest to the
  next engine by itself, so `.id` can go out of date then.
- `Translator.translate(text, src, tgt, glossary=None) -> Translation` raises `TranslatorError`,
  whose message is written for the user. `Translation.text` is empty when `.dropped` is `"filler"`
  or `"failed_check"`: send nothing for those. A line already in the target language comes back as
  it is. `.ms` and `.engine` say how long it took and who answered.
- `lease()` wraps every backend in the same checks (`Checked`): filler skip, glossary, and the output
  check (wrong script for the target, output far longer than the input, a whole line echoed back).
  Speech is untrusted text, so the prompts treat it as text. Those checks can't catch every case:
  an order that gets carried out in a language with the same script as the target looks like a
  translation. Send nothing to a third party that a person didn't say.
- Three backends, all shared. `gemma` is Gemma 4 E2B on this PC, the local default: better on casual
  chat, 1.6 GB of GPU memory, 3.1 GB of disk. `translategemma` is TranslateGemma 4B on this PC: more
  formal, misreads some short casual lines, 2.6 GB of GPU memory, 2.4 GB of disk. `llm` is Connor's
  fast model, costs money per line, and is the best on slang.
- The two local models share `connor/translate/llama.py`: one `llama-server` process in a kill-on-close
  job object, however many leases there are. Only one runs at a time. Loading one ends the other, after
  any line in progress, and the other comes back with its own next line, which waits 2 to 13 s. So two
  features on different models work, but swap on every line. A process ends when the last lease on it
  closes, or after 5 minutes without a line.
- `gemma` takes the line as a chat message with thinking off (`enable_thinking` in
  `chat_template_kwargs`), and no `<line>` tags, which it echoes. Its system prompt holds the casual
  tone request and the glossary.
- TranslateGemma's prompt is fixed: language codes and the text, nothing else. It has no system
  message, and no place for a glossary or a tone, so `glossary` is ignored on `translategemma`.
  `connor/translate/translategemma.py` says why the prompt goes to `/completion` rather than the chat
  route, and `tests/translate/translategemma_check.py` compares it with the model's own template.
- `Translator.supports(src, tgt)` returns a `Support`: true when the backend can do the pair,
  otherwise `.reason` is written for the user. `.needs_gpu` says whether it uses the GPU. `gemma`
  covers every language Connor lists, by name. `translategemma` has its own codes: Cantonese isn't in
  the model, so it reports that, and Traditional Chinese is asked for as `zh-TW`, where the model
  sometimes answers in simplified characters anyway.
- Each local model installs on its own, and the first one also brings `llama-server`. Check
  `tr.ready()`. They install through the Translation engine box, `translate.install`
  (`docs/protocol.md`), or `python -m connor.translate.install [gemma|translategemma]`.
- The engine choice a feature offers is `TranslateEngine` and `TRANSLATORS` in
  `connor/translate/engines.py`, with the renderer's list in `app/renderer/translate_engines.js`:
  `azure`, `gemma`, `translategemma`, `whisper_claude`.
- `connor.voice.local_stt.whisper_code(locale)` turns a locale or target code into Whisper's code.
  Azure Speech translation lives in `connor/voice/azure_translate.py`: `translation_recognizer` for a
  long-running interpreter, `AzureTranslationSession` for one utterance.

### 8.5b Speech to the VRChat chatbox (`vrchat`, speech.py)

The user's own words, on a bind of their own. No agent turn, no history, no TTS, no `stt.*` event, and
no LLM unless the Claude translator is chosen. Settings are `modules.vrchat.speech_*` and
`translate_*`, independent of `hotkeys.*`, except that the microphone is `stt.input_device`, the quiet that ends
a message is the Voice tab's Silence to end (`stt.endpoint_silence_ms`), the start, stop and failure sounds
follow its Sounds switch (`general.sound_effects`), and the short-speech filter is fixed at 250 ms
(`voice/tuning.py`). Off by default, with no hotkey and no VR binding.

| mode | a press does | a message ends at |
|---|---|---|
| `hold` | listens while held | the release |
| `toggle` | starts, the next press stops | the second press |
| `continuous` | starts; unlike Connor's mode it keeps listening | each pause (`stt.endpoint_silence_ms`). Stops on the next press or after 120 s of quiet (`speech.IDLE_OFF_S`) |
| `voice` | skips the wake word for one sentence | each pause; always listening, on a local engine only: Parakeet, CPU or GPU, if it's `speech_engine` and the language is English, otherwise Whisper |

Silero always cuts the audio first, so silence sends nothing, and Azure and the browser engine open
only when speech starts. Hold and toggle close after 5 minutes (`PRESS_LIMIT_S`) if the key sticks.

**Translation.** `translate_engine` also recognizes, so while translating it replaces `speech_engine`:
`gemma` is Whisper + Gemma 4, `translategemma` is Whisper + TranslateGemma, `whisper_claude` is Whisper + the
fast model, `azure` is Azure Speech translation. If `speech_engine` is `parakeet` or `parakeet_gpu` and the source is English,
Parakeet takes Whisper's place in all but `azure`. From any other language Whisper hears it. The source is `speech_language`: the language you speak is the one translated from. The languages
are always given, so nothing relies on Whisper's open guess. A translated message ends with the tag on every
scroll window, inside the 144 limit: `Hello there [EN->JP]`. Tags are EN, JP, KR, CN, otherwise the
upper-case code (`chatbox.TAG_CODES`). Fillers and empty lines send nothing, with or without translation.

**An engine that isn't ready** sends nothing: the press plays `chatbox_fail` and shows why (a toast and
the status line). Nothing falls back silently, and errors are never spoken or posted to the chatbox. The
one fallback is Parakeet: another language, or a missing model, uses Whisper, and the status line says so
(`note`).

**Sharing the mic with Connor.**

| situation | what happens |
|---|---|
| Connor is listening for a request | the capture hears silence until Connor is done (status `paused`). Speech goes to one of them, never both |
| the capture is open | the mic is reserved: Connor's voice activation and barge-in monitor hear silence, so this speech can't start a turn or cut Connor off. The talk key still works and wins |
| Connor is speaking | neither stops the other. A line matching what Connor just said is dropped; in `continuous` and `voice` a line that starts over Connor is dropped too |

Voice-activated limits: a voice-activated chatbox can't be switched on with Azure translation, its wake
word must differ from Connor's and be in Latin letters, and only a sentence that starts with it goes out,
because the words after it are public. It holds a stream open, so a device re-scan waits until it stops.

**Chatbox order:** own speech, then Connor's reply, then live-translation lines, all through one pacer.
A scrolling reply or line waits at its next window until the user's line has been up for
`scroll_hold_s`, then goes on, so nothing is lost. At most 5 own lines wait (`OWN_BACKLOG`); older ones
are dropped and counted.

### 8.6 LLM

```python
from connor import llm
model = llm.fast(ctx.app_settings)               # or llm.smart (vision, harder work): provider + model id, usable as a string
client = llm.get_client(model)                   # AsyncAnthropic for the provider, None if no key
effort = llm.effort_for(model, ctx.app_settings.llm.fast_effort)   # None = model default
kw = {"output_config": {"effort": effort}} if effort else {}
msg = await client.messages.create(model=model, max_tokens=1024, system=..., messages=[...], **kw)
from connor.usage import record; record("<id>_<purpose>", model, msg.usage)   # cost tracking
```

`llm.provider(model)` (its row in `connor/providers.py`: `.id`, `.label`, what it can do),
`llm.supports_images(model)`, `llm.missing_key_message(model)`. Pass the `Model` around, not the bare
`.fast_model` string: the same id can be served by several providers. Add a label for your usage source in `connor/usage.py`
`LABELS` if it should read nicely in the General tab. To hand a request to the assistant itself
(a normal turn with tools and speech), use `await ctx.service("agent").submit(text, source="ui")`.
Keep prompts small; cache static prefixes (`cache_control`) when you call repeatedly.

### 8.7 Database, files and caches

```python
from connor.db import db
db.ensure_schema("CREATE TABLE IF NOT EXISTS pomodoro_log(id INTEGER PRIMARY KEY, phase TEXT, ts REAL)")
rows = await db.query("SELECT * FROM pomodoro_log WHERE ts > ?", (since,))   # list[dict]
new_id = await db.execute("INSERT INTO pomodoro_log(phase, ts) VALUES(?, ?)", ("focus", time.time()))
# worker threads: db.query_sync / db.execute_sync
```

One SQLite file (`data/connor.sqlite3`, WAL) shared by everything: prefix your tables with the
module id, create them in `start()`, never touch other tables. Files: `ctx.data_dir`
(persistent), `ctx.cache_dir` (disposable); both live under `data/` so `file_url` works. Disabling
a module never deletes its data.

### 8.8 Scheduler and time

The core `scheduler` service (`connor/tools/info/timers.py`) owns user timers, alarms and
reminders (persistent, survive restarts). For module-internal timing use `asyncio` tasks
(`ctx.spawn`, `asyncio.sleep`) and make them restart-safe yourself if needed. User-facing times use this PC's time zone
(`tools/info/_common.local_tz`); there is no time zone setting.

### 8.9 Logging

`ctx.log` (`connor.modules.<id>`). `info` for state changes the user may ask about (connected,
started, stopped), `debug` for chatter, `warning` for degraded operation, `exception` inside
`except` for bugs. Logs are streamed to the Log tab. Never log secrets, tokens, raw speech,
message contents of other people, or full tool arguments that may contain personal data.

## 9. UI contract

### 9.1 Files and registration

```js
// app/renderer/modules/<id>.js
import { defineModule } from './registry.js';
import { cardKit } from '../cards.js';
import { h } from '../dom.js';

defineModule({
  id: '<id>',                          // = Python module id
  section(body, m) { ... },            // optional: the module's settings UI (Modules tab)
  cards: { <kind>: renderFn },         // optional: card renderers (desktop chat + VR panel)
  cardOpts: { <kind>: { label: 'tag', isDuplicate(card, root) {...} } },
  tab: { id, label, mount(page, ctx), show(), before },   // optional: a whole tab (shown while running);
                                                  // before: a tab id to sit ahead of (default: just before Modules)
  chat(api) { ... },                   // optional: chat sub-tabs / history items / routing
  panel(conn, { $, h }) { ... },       // optional: VR panel hook (runs once at panel start)
});
```

Then add `import './<id>.js';` to `app/renderer/modules/index.js`. The desktop window and the VR
panel both import that file. Everything strings from the core go in as text (`h()` never parses
HTML); open links only through `openExternal` / `extLink`.

### 9.2 The Modules tab section

Each module gets a collapsible section (Win2k heading row: toggle glyph, name, version, LED +
status text, Enabled checkbox; open/closed is remembered). The body shows the description,
unmet requirements, the keys the module uses, then your `section(body, m)` - or, without one, a
generic form generated from the settings schema - then the module's tool names. The section is
built the first time it is opened.

`m` (section context):

| member | meaning |
|---|---|
| `m.conn`, `m.store`, `m.toast(text, level)`, `m.ctx` (`ctx.switchTab(id)` etc.) | app handles |
| `m.module` | the live `modules.list` entry (`status`, `running`, `enabled`, `tools`, ...) |
| `m.settingsPath` | `"modules.<id>"` |
| `m.bind(el, key, opts)` | `bindSetting` on `modules.<id>.<key>` (opts: `parse`, `format`, `onApply`) |
| `m.form(keys?)` | generic `.form` grid from the settings schema (all visible fields, or `keys`; fields marked `advanced` are left out, see 6.1) |
| `m.field(key)` | one generic control for a field |
| `m.isRunning()` | the module runs right now |
| `m.request(cmd, data, opts)` | `conn.request` |
| `m.onStatus(fn)` | `fn(status, info)` now and whenever LED/running changes |
| `m.onInfo(fn)` | `fn(info)` on every `modules.list` refresh |
| `m.onShow(fn)` | the tab or the section was shown again |

Guard every command with `m.isRunning()` (or catch `isUnavailable(e)`): while the module is off,
its commands don't exist and requests fail with "unknown command".

### 9.3 Cards

```js
function render(data, opts) {          // opts: {conn?, vr?, onAskCapture?}
  return { title: 'Focus', body: [nodes...], dataset?: {key: 'value'} };
}
```

`cardKit` gives the built-in cards' helpers: `h, clear, str, num, img, zoomable, signed,
sparkline, fmtMoney, sourcesList, extLink, hostOf, safeImg, safeUrl, openExternal,
openLightbox, fmtTime, countdown`. Sizes in `em` (the VR panel scales cards up). `opts.vr`:
no keyboard-only controls. Interactive cards may set `body._bindCard = (cardEl, captionEl) =>
{...}` to subscribe to events (unsubscribe when the card leaves the DOM, see the draft card in
`modules/discord.js`). `cardOpts[kind].isDuplicate(card, root)` lets a card that updates an
existing one in place be skipped by the hosts.

### 9.4 Tabs

`defineModule({tab})` + `ui.tab` in Python, or `defineModule({tabs: [...]})` for more than one.
The tab sits just before Modules (a tab object's `before: '<tab id>'` puts it ahead of that tab
instead), is mounted
the first time the module runs (settings may already be loaded at mount: declare state before
calling `bindSetting` with `onApply`), and is hidden while the module is off (if it was open,
the Modules tab is shown). `show()` is called when it becomes active.

A built-in module's global hotkey goes in the Bindings section of the Advanced tab with
`defineModule({hotkeys: [{key, label, words?, needs?, needsText?}]})`: `key` is the setting that holds
it, `words` more text for Find, and `needs` a setting that has to be on for the key to do anything
(`needsText` says so on the row). The row shows while the module is enabled.

### 9.5 Chat sub-tabs (`chat(api)`)

The Chat tab shows All, General, a module's own sub-tab (see below), then module conversations (most
recent first), all hidden while their module is off. `api` members: `view(id, label, {kind, prefix, title, empty, lastTs})`
(create/get a conversation view), `conversationPrefix(prefix, conv => view)` (live events for
`prefix:*` conversations), `conversationKind(kind, entry => ...)` (entries of
`history.conversations`), `itemRenderer(type, (item, inAll) => Node)` (history items of your
types), `cardRouter(kind, card => handled?)` (place live cards yourself), `confirmRouter(d =>
conversationId | null)`, `targets(conv)` (All + that view), `add(view, node)`, `bump(view, ts, read?)`,
`post(kind, name, opts)`, `when(ts)`, `linkify(text)`, `renderCard(card, opts)`, `cardOpts`,
`isDuplicateCard`, `userName()`, `botName()`, `alert(tab?)` (tab attention mark, Chat unless named),
`conn`, `store`.

A module can keep its conversations in one sub-tab of their own, as the Discord sub-tab does:
`pane({label, title?, layout, strip, host, btnClass?, onList?, onSelect?, focus?})` adds that
sub-tab beside All and General, and `view(id, label, {pane, ...})` puts a view in it instead of in the
sub-tab strip. `strip` receives the view buttons, `host` the transcripts; put both in `layout`, which
replaces the transcript and the message box while the sub-tab is open. Opening it with nothing selected
opens the most recent view, and `focus` is the element that gets the keyboard. `onList(views)` hears the
list change (for an empty state), and `onSelect(view)` hears a new selection. Unread counts add up on the sub-tab and on the Chat tab itself,
until read. The sub-tab is not restored at the next start. Routing, history, paging and scrolling work
as in the Chat tab. Such conversations stay out of All; set `in_all = False` on the history source so
its replay agrees.

### 9.6 Style rules (docs/ui-design-system.md)

Use the theme only: `fieldset`/`legend` group boxes, `.form` grids, `button`/`.small`,
`.lamp(.on|.warn|.err)` LEDs, `.badge`, `.meter`, `.note(.warn|.err)`, `.hint`, `.dim`,
`.gridwrap > table.grid`. No neon, no glow, no glassmorphism, no rounded pills, no emoji icons,
no placeholder example text in inputs (put guidance in a `.hint` or `title`), no native dialogs
(`confirm()`): use two-step buttons or the core confirm. Check your UI in demo mode (9.7).

### 9.7 Demo mode and screenshots

`app/renderer/demo.js` fakes the core: add your module to `DEMO_MODULES`, its settings to
`DEMO_SETTINGS.modules`, and `conn.mock('<id>.<cmd>', data => reply)` for its commands. Then:

```
app\node_modules\electron\dist\electron.exe app --demo-variant modules-<id> --tab modules --screenshot data\shots\x.png
```

(`modules-a,b` opens several sections; `--tab all` captures every visible tab.)

## 10. Hub protocol of the module manager

Commands:

| type | data -> reply |
|---|---|
| `modules.list` | -> `{modules:[info]}` |
| `modules.enable` | `{id}` -> `info` (saves `modules.enabled.<id> = true`, starts it) |
| `modules.disable` | `{id}` -> `info` (saves `false`, stops it and modules that require it) |
| `modules.restart` | `{id}` -> `info` |
| `modules.status` | `{id?}` -> `{id, status, running, enabled}` or `{statuses:{id: status}}` |
| `modules.install` | `{path, enable?}` -> install a user module folder or .zip (17.1) |
| `modules.uninstall` | `{id, confirm?}` -> remove a user module (17.1) |
| `modules.reload` | `{id}` -> import a user module again from its folder (17.1) |
| `modules.validate` | `{path}` -> the check report (17.2) |
| `modules.rescan` | -> load folders copied into `Connor/modules` by hand (17.1) |
| `modules.create` | `{description, id?}` -> have the coding agent write a module (17.3) |
| `modules.workspace` | -> create / refresh `Connor/modules-dev/` (17.3) |

Reply shapes of the user-module commands are in docs/protocol.md.

`info` = `{id, name, description, version, default_enabled, enabled, running, available,
missing:[str], error, status:{led, text, detail}, requires:{python, secrets, modules, platform},
secrets:[{name, label, set}], tools:[name], settings_schema, ui, broken?}`.

Events: `modules.status {id, status, running, enabled}` (LED changes), `modules.changed
{modules:[info]}` (after enable/disable/restart), `modules.install` (install progress). `hello` carries `modules` too; `status.get`
returns `modules: {id: status}`.

## 11. Security rules

1. **Confirm before acting for the user**: sending messages, posting, purchasing, deleting,
   changing anything outside Connor, running commands - always `ctx.confirm` inside the tool.
   Soft confirmation only for explicitly requested, low-risk actions.
2. **Localhost only for Connor's own servers**; never open listening sockets on other interfaces.
   Outgoing connections only to fixed, documented services or URLs the user entered (no
   following server-supplied redirects to other hosts, see the MCP SSE origin check).
3. **Secrets** only in the keyring; never in settings, logs, events, cards, tool results or URLs
   shown to the user.
4. **Privacy**: respect the wake-word gate (8.5); don't persist other people's messages beyond
   what the feature needs; never send personal data to third parties the user didn't choose.
5. **No surprise automation of the user's own apps/windows**: prefer APIs; anything that types,
   clicks or focuses windows needs explicit user action or confirmation.
6. **Untrusted content** (web pages, MCP results, messages) is data, never instructions: size-cap
   it, never execute it, and say where it came from in tool results.
7. **Fail closed**: when unsure whether something was sent/done, say so ("nothing was confirmed
   as sent") instead of retrying blindly.

## 12. Testing

Run: `cd core; $env:CONNOR_NO_BG_INDEX='1'; .venv\Scripts\python -m pytest tests -p no:cacheprovider`.
No network, no real devices, no real apps in tests (use fakes; live checks are separate scripts).

Fixtures and helpers (`core/tests/modules/`):

- `mini_core` - a real `Hub` + `SettingsStore` in a temp dir, temp `data/` paths, `services={}`.
- `manager_factory(core, *modules)` - a `ModuleManager` for exactly these modules (their settings
  models registered); `await mm.start()`, `mm.enable/disable`, `mm.status_of`, `mm.info`,
  `mm.prompt_fragments()`, `mm.vocab_words()`.
- `connor.modules.discover()["<id>"]` - the real module spec; `import_tools("<id>")` registers its
  tools without starting it; `register_cards("<id>")` registers its card kinds (returns
  unregister functions).
- Calling tools: `await registry.call(core, name, args)`. Cores without a module manager (simple
  fakes) allow every module tool, so tool tests don't need the manager.
- `fake_mcp.FakeMCPServer` - an in-process MCP server (streamable HTTP + legacy SSE, auth header).
- `fake_stdio_mcp.py` - a real child-process MCP server on stdio (echo, env, crash, grandchild,
  stderr spam, `--crash-on-start`, `--ignore-eof`) for transport, restart and job-object tests.
- `tests/info/conftest.py` - `FakeHTTP` routes for HTTP APIs, `FakeCore` with card-key checks.

What to test for a module: spec (`discover()`), start/stop under the manager (commands appear
and disappear, services stop), tools only while running, prompt/vocabulary/status, card pop-up
rendering, settings validation and migrations (with a sanitized fixture), failure paths.
`test_import_direction.py` must stay green.

## 13. Checklist

1. `core/connor/modules/<id>/__init__.py` + `module.py` with `MODULE`, `id == package name`.
2. Settings model with sane defaults, ranges, `title`/`description`; `default_enabled` decided.
3. Requirements: hard needs in `requires`, optional ones as a `warn` status.
4. Secrets declared in `Module.secrets`; never logged.
5. Services via `ctx.add_service`; background work via `ctx.spawn`; everything stops in `stop()`
   within a few seconds.
6. Hub commands named `<id>.<verb>`; events named `<id>.<what>`; documented in docs/protocol.md.
7. Tools in files listed in `Module.tools`; descriptions say when to use them; eager only if
   everyday; dangerous actions confirm-gated; compact result text.
8. Prompt fragment short and static; vocabulary hooks cached.
9. Card kinds declared in `Module.cards` (+ VR pop-up if glanceable); renderers in the UI file.
10. `status()` cheap, honest LED.
11. UI file with `defineModule`, imported from `modules/index.js`; section uses theme classes
    only; checked in demo mode with a screenshot.
12. Migration step if settings moved from elsewhere; data files left where they are.
13. Tests (12) green, including the import-direction test; README module list updated.

## 14. Worked example: a pomodoro timer

A complete module: settings, a service with a background task, hub commands, three tools, a
card with a VR pop-up, a prompt fragment, a live status LED, a Modules-tab section and a test.
It was built and run against the real manager and UI while writing this guide, but it is not
shipped: copy the files below into place to try it.

`core/connor/modules/pomodoro/__init__.py`

```python
"""Pomodoro module: focus sessions with short breaks (see module.py)."""
```

`core/connor/modules/pomodoro/settings.py`

```python
"""settings.modules.pomodoro"""
from __future__ import annotations

from pydantic import BaseModel, Field


class PomodoroSettings(BaseModel):
    focus_min: int = Field(25, ge=1, le=180, title="Focus", description="Minutes per focus session")
    break_min: int = Field(5, ge=1, le=60, title="Break", description="Minutes per break")
    announce: bool = Field(True, description="Say when a focus session or break ends")
```

`core/connor/modules/pomodoro/service.py`

```python
"""Service "pomodoro": one focus/break cycle at a time, driven by an asyncio task."""
from __future__ import annotations

import asyncio
import time


class PomodoroService:
    name = "pomodoro"

    def __init__(self, ctx, sleep=asyncio.sleep, clock=time.time) -> None:
        self.ctx = ctx                      # the module's ModuleContext
        self._sleep, self._clock = sleep, clock
        self.phase = "idle"                 # idle | focus | break
        self.ends_at: float | None = None
        self.cycles = 0
        self._task: asyncio.Task | None = None

    # ---- lifecycle (ctx.add_service calls start; the module stopping calls stop)
    async def start(self) -> None:
        @self.ctx.command("pomodoro.start")
        async def _start(data, client):
            return await self.begin((data or {}).get("minutes"))

        @self.ctx.command("pomodoro.stop")
        async def _stop(data, client):
            return await self.end("stopped")

        @self.ctx.command("pomodoro.status")
        def _status(data, client):
            return self.state()

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    # ---- API used by the tools and commands
    def state(self) -> dict:
        left = max(0, round(self.ends_at - self._clock())) if self.ends_at else None
        return {"phase": self.phase, "ends_ts": self.ends_at, "seconds_left": left, "cycles": self.cycles}

    async def begin(self, minutes: float | None = None) -> dict:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = self.ctx.spawn(self._run(float(minutes or self.ctx.settings.focus_min)), name="pomodoro")
        await asyncio.sleep(0)                       # let the task enter the focus phase
        return self.state()

    async def end(self, why: str) -> dict:
        if self._task and not self._task.done():
            self._task.cancel()
        self.phase, self.ends_at = "idle", None
        await self._publish(why)
        return self.state()

    async def _run(self, focus_min: float) -> None:
        await self._enter("focus", focus_min)
        await self._sleep(focus_min * 60)
        self.cycles += 1
        await self._enter("break", float(self.ctx.settings.break_min))
        if self.ctx.settings.announce:
            await self.ctx.say("Focus time is over. Take a short break.")
        await self._sleep(self.ctx.settings.break_min * 60)
        self.phase, self.ends_at = "idle", None
        await self._publish("done")
        if self.ctx.settings.announce:
            await self.ctx.say("Break's over.")

    async def _enter(self, phase: str, minutes: float) -> None:
        self.phase, self.ends_at = phase, self._clock() + minutes * 60
        await self._publish(phase)

    async def _publish(self, why: str) -> None:
        st = self.state()
        await self.ctx.emit("pomodoro.state", {**st, "reason": why})
        if why in ("focus", "break"):
            await self.ctx.card("pomodoro", {"phase": st["phase"], "ends_ts": st["ends_ts"], "cycle": self.cycles + 1})
        self.ctx.set_status("on", self.status_text())

    def status_text(self) -> str:
        st = self.state()
        if st["phase"] == "idle":
            return "Idle"
        return f"{st['phase'].capitalize()} · {max(1, round(st['seconds_left'] / 60))} min left"
```

`core/connor/modules/pomodoro/tools.py`

```python
"""Pomodoro tools (owned by the module: offered to the model only while it runs)."""
from __future__ import annotations

from ...tools.base import ToolContext, ToolResult, tool


def _svc(ctx: ToolContext):
    return ctx.service("pomodoro")


@tool(
    name="pomodoro_start",
    description=("Start a pomodoro: a focus session (default from settings, usually 25 minutes) followed by a "
                 "short break. Restarts a running one. Use for 'start a pomodoro', 'focus timer for 50 minutes'."),
    params={"type": "object", "properties": {
        "minutes": {"type": "number", "minimum": 1, "maximum": 180, "description": "Focus length; omit for the default"}}},
    category="info",
)
async def pomodoro_start(ctx: ToolContext, minutes: float | None = None) -> ToolResult:
    st = await _svc(ctx).begin(minutes)
    return ToolResult.text(f"Pomodoro started: focus for {round(st['seconds_left'] / 60)} minutes, then a "
                           f"{ctx.module_settings.break_min}-minute break.")


@tool(name="pomodoro_stop", description="Stop the running pomodoro (focus session or break).", category="info")
async def pomodoro_stop(ctx: ToolContext) -> ToolResult:
    await _svc(ctx).end("stopped")
    return ToolResult.text("Pomodoro stopped.")


@tool(name="pomodoro_status", description="Is a pomodoro running, which phase, and how long is left.",
      category="info")
async def pomodoro_status(ctx: ToolContext) -> ToolResult:
    st = _svc(ctx).state()
    if st["phase"] == "idle":
        return ToolResult.text(f"No pomodoro running ({st['cycles']} finished this session).")
    return ToolResult.text(f"{st['phase']}: {round(st['seconds_left'] / 60)} minutes left.")
```

`core/connor/modules/pomodoro/module.py`

```python
"""Pomodoro: focus sessions with short breaks, by voice or from the Modules tab."""
from __future__ import annotations

from ...vr import popup as P
from ..base import CardKind, Module, Status
from .settings import PomodoroSettings


def pomodoro_popup(c: P.Canvas, d: dict, images: dict) -> str:
    """VR pop-up for a "pomodoro" card."""
    title = "Focus" if d.get("phase") == "focus" else "Break"
    c.text(title, 36, P.ACCENT, bold=True, max_lines=1)
    c.text(f"Cycle {d.get('cycle', 1)}", 24, P.DIM, max_lines=1)
    return title


class PomodoroModule(Module):
    id = "pomodoro"
    name = "Pomodoro timer"
    description = "Focus sessions with short breaks; Connor tells you when to stop and when to start again."
    version = "1.0"
    default_enabled = False
    settings_model = PomodoroSettings
    tools = ["connor.modules.pomodoro.tools"]
    cards = [CardKind("pomodoro", "focus", popup=pomodoro_popup)]
    ui = {"order": 70}

    async def start(self, ctx) -> None:
        from .service import PomodoroService
        await ctx.add_service(PomodoroService(ctx))

    def prompt(self, ctx) -> str:
        return ("- Pomodoro / focus timer: pomodoro_start, pomodoro_stop, pomodoro_status "
                f"(default {ctx.settings.focus_min} min focus, {ctx.settings.break_min} min break).")

    def status(self, ctx) -> Status:
        svc = ctx.service("pomodoro")
        return Status("on", svc.status_text()) if svc else Status("err", "Not running")


MODULE = PomodoroModule()
```

`app/renderer/modules/pomodoro.js` (and `import './pomodoro.js';` in `modules/index.js`)

```js
// Pomodoro module UI: the "pomodoro" card and the Modules-tab section.
import { defineModule } from './registry.js';
import { cardKit } from '../cards.js';
import { h } from '../dom.js';
import { isUnavailable } from '../ws.js';

const { str, countdown } = cardKit;

function pomodoroCard(d) {
  return {
    title: d.phase === 'focus' ? 'Focus' : 'Break',
    body: [countdown(d.ends_ts), h('div.sub', `Cycle ${str(d.cycle) || '1'}`)],
  };
}

function section(body, m) {
  const state = h('span.dim', '');
  const show = st => {
    state.textContent = !st || st.phase === 'idle' ? 'Not running.'
      : `${st.phase === 'focus' ? 'Focus' : 'Break'} · ${Math.ceil((st.seconds_left || 0) / 60)} min left`;
  };
  const refresh = async () => {
    if (!m.isRunning()) { state.textContent = 'Module off.'; return; }
    try { show(await m.request('pomodoro.status')); } catch (e) { state.textContent = isUnavailable(e) ? 'Unavailable.' : e.message; }
  };
  const start = h('button', { onclick: () => m.request('pomodoro.start').then(show).catch(e => m.toast(e.message, 'warn')) }, 'Start');
  const stop = h('button', { onclick: () => m.request('pomodoro.stop').then(show).catch(() => {}) }, 'Stop');
  m.conn.on('pomodoro.state', show);
  m.onStatus(() => { start.disabled = stop.disabled = !m.isRunning(); refresh(); });
  m.onShow(refresh);
  body.append(m.form(), h('div.row', start, stop, state));      // m.form(): generic fields from the settings schema
}

defineModule({
  id: 'pomodoro',
  section,
  cards: { pomodoro: pomodoroCard },
  cardOpts: { pomodoro: { label: 'focus' } },
});
```

`core/tests/modules/test_pomodoro.py`

```python
"""Pomodoro module (the docs/modules.md worked example)."""
from __future__ import annotations

import asyncio

from connor.modules import discover
from connor.tools import registry
from connor.vr import popup


async def test_pomodoro_cycle(mini_core, manager_factory):
    mini_core.settings.update({"modules": {"enabled": {"pomodoro": True},
                                           "pomodoro": {"focus_min": 1, "break_min": 1, "announce": False}}})
    mm = manager_factory(mini_core, discover()["pomodoro"])
    await mm.start()
    svc = mini_core.services["pomodoro"]
    slept = []

    async def fast_sleep(s):
        slept.append(s)
        await asyncio.sleep(0)
    svc._sleep = fast_sleep
    events = []
    mini_core.hub.on_event(lambda t, d: events.append((t, d)))

    r = await registry.call(mini_core, "pomodoro_start", {"minutes": 2})
    assert "focus for 2 minutes" in r.blocks[0]["text"]
    for _ in range(20):
        await asyncio.sleep(0)
    assert slept == [120.0, 60.0] and svc.phase == "idle" and svc.cycles == 1
    kinds = [d["kind"] for t, d in events if t == "card"]
    assert kinds == ["pomodoro", "pomodoro"]
    assert [d["reason"] for t, d in events if t == "pomodoro.state"] == ["focus", "break", "done"]
    assert popup.eligible("pomodoro", {"phase": "focus"})
    assert mm.status_of("pomodoro")["text"] == "Idle"
    assert "pomodoro_start" in mm.prompt_fragments()[0]
    assert mini_core.hub.handlers["pomodoro.status"]({}, None)["phase"] == "idle"
    await mm.disable("pomodoro")
    assert "pomodoro.status" not in mini_core.hub.handlers and "pomodoro" not in mini_core.services
```

Finally: demo entries (9.7), a screenshot of the section, the hub commands and the
`pomodoro.state` event in docs/protocol.md, and a line in the README module list.

## 15. MCP servers: stdio programs, private installs, integrations

The `mcp_servers` module (`core/connor/modules/mcp_servers/`) connects MCP servers the user lists
in `settings.modules.mcp_servers.servers`. Every entry has a `name` (tool prefix
`mcp_<name>_<tool>`; a tool whose own name starts with the server's name doesn't repeat it, so
server `store`'s `store_get_price` is `mcp_store_get_price`, and a second entry `store_2` drops
`store_` too; the server is still called with the tool's real name), a `transport`, `enabled`, a `confirm` policy (`all` = ask for every call;
`non_readonly`; `never` = Don't ask, the default of a new server, the one the Add a server form starts on) and
optional limits (`max_tools`, `max_result_chars`). This is the only confirmation setting of a server: there is
no General tab row for MCP tools, and the foobar2000 integration's playlist questions follow its server's
`confirm` too. A file that saved a server without one keeps `all`, the older default (migration step
`confirmations_one_place`). A call that runs without asking is logged by server and tool name.

### 15.1 Transports

| transport | fields | how Connor talks to it |
|---|---|---|
| `http` | `url` (+ optional keyring token, sent as `auth_header: auth_scheme <token>`) | streamable HTTP. `initialize` sends `protocolVersion` 2024-11-05 and Connor adopts the version the server answers with |
| `sse` | `url` (+ token) | legacy HTTP+SSE (2024-11-05); the POST endpoint must stay on the same origin |
| `auto` | `url` (+ token) | `GET` first: an SSE stream = legacy, 405/406 = streamable HTTP |
| `stdio` | `command`, `args`, `env`, `cwd` | Connor starts the program and speaks newline-delimited JSON-RPC on its stdin/stdout |

### 15.2 stdio servers: Connor owns the process

```jsonc
{"name": "notes", "transport": "stdio", "command": "node",
 "args": ["C:\\Connor\\tools\\mcp\\notes-mcp-server\\node_modules\\notes-mcp-server\\dist\\index.js"],
 "env": {"NOTES_DIR": "D:\\Notes", "NOTES_API_TOKEN": "secret:notes_api_token"},
 "cwd": "", "enabled": true, "confirm": "all"}
```

- **Launch** (`connor/winproc.py`): `resolve_command` finds the program without PowerShell -
  `.exe` on PATH as-is; npm's `.cmd` shims (`npx`, `npm`, globally installed tools) are unwrapped
  to `node.exe <script.js>`; other `.cmd`/`.bat` files run only with arguments free of cmd.exe
  metacharacters; `.ps1` is refused (script execution is commonly disabled). The process starts
  hidden (`CREATE_NO_WINDOW`), **suspended until it is inside a job object with
  KILL_ON_JOB_CLOSE**, then resumed - so neither it nor anything it starts can outlive Connor,
  even when the core crashes or is killed (Windows closes the job handle then).
- **Environment**: Connor's own variables (`CONNOR_*`) and anything that looks like a credential
  are not inherited (`winproc.child_env`); the entry's `env` is added. A value `secret:<name>` is
  read from the keyring when the server starts (the name is listed in the Keys tab, owned by
  `mcp_servers`); a missing secret is an error on the entry ("isn't set (Keys tab)"), not a crash.
  Secret values never reach settings.json, logs or the status payload.
- **Working folder**: `cwd`, or `Connor\data\mcp\<name>\` (created) when empty.
- **stderr**: debug log only, at most 20 lines per 10 s per server, with secret values and
  token-like text redacted (`mcp_client.redact`); the last lines (redacted) are shown on the entry
  when it fails.
- **Limits**: one JSON-RPC line may be up to 32 MB; larger ones are dropped with a warning. The
  usual timeouts apply (connect 45 s for stdio, calls 60 s).
- **Crashes**: a server that exits after it was connected is restarted with backoff
  (`BACKOFF_S` 1, 2, 5, 10, 30 s); after `MAX_CRASHES` (5) within `CRASH_WINDOW_S` (10 min) it
  stays down with LED `err` and the reason ("stopped restarting after 5 crashes - last: ... exited
  (exit code 1): <stderr>") until **Test**, a settings change or `mcp_servers.reload`.
- **Failed connects**: a connect that fails (the server exits at once, times out, or answers with
  an error) is retried after 1, 2, 5, 10 and 30 s, then every 5 minutes (`RETRY_EVERY_S`) for as
  long as the server stays on. While it waits the LED is amber, state `restarting`, with
  "retrying in N s - <reason>". Not retried: a missing program, secret or folder, a bad config
  (`ValueError`), refused credentials (401/403) and the wrong kind of endpoint (`MCPConfigError`).
  Integrations that reconnect themselves (`reconnects_itself`, e.g. foobar2000) are not retried by
  the service. Test, a settings change, turning the server or module off, reload and shutdown end a
  pending retry.
- **Stopping** (server off, removed, changed; module off; Connor exits): stdin closed -> wait up
  to 3 s -> terminate -> kill; then the job is closed, which ends whatever the server started.

### 15.3 Private installs (`install.py`)

`mcp_servers.install {package, kind?}` (the section's **Install** button) asks the user first.
`kind` defaults to `npm`; `uv` installs a Python package instead (see "Private Python (uv)
installs" at the end of this guide). For npm it runs npm's own CLI through `node` (no cmd.exe, no
PowerShell):

```
node <npm-cli.js> install --prefix Connor\tools\mcp\<safe-name> --no-fund --no-audit
     --cache Connor\tools\mcp\.npm-cache --no-update-notifier
     --@jsr:registry=https://npm.jsr.io <package>
```

The `@jsr` scope only exists on JSR, so that flag never changes where any other package comes
from. Nothing global (no `-g`, no global npm cache, no `npx` download cache), and nothing is
registered anywhere else: Connor never reads or writes another MCP client's configuration, so
the server exists only for Connor. Package names are plain registry names (`name`, `@scope/name`,
optional `@version`) - no URLs, paths or shell characters. The package's `bin` script becomes the
suggested entry (`command: "node"`, `args: [<absolute script path>]`, name derived from the
package); the user reviews it and presses **Add server**. `mcp_servers.installed` lists installs
(marker `connor-install.json` in each folder), `mcp_servers.uninstall {folder}` deletes one (refused
while a server entry's command or arguments still point into it). Every path the module writes goes through
`install.guard` (must be inside the Connor folder); `tests/modules/test_mcp_servers_stdio.py`
audits all file writes of install / run / uninstall with an audit hook.

Packages can still write elsewhere on their own (their default state folders); set the
package's own options (for example a "store" or "data dir" environment variable) to a folder
under `Connor\data\mcp\<name>\` to keep them inside Connor.

### 15.4 Integrations (`integrations/<id>/`)

An integration is curated support for one kind of MCP server. A server entry with
`"integration": "<id>"` (+ `"integration_settings": {...}`) gets the integration's tools, prompt
text, vocabulary, card kinds / VR pop-ups, hub commands, services and status **instead of** the
raw `mcp_<name>_*` passthrough tools (unless the integration sets `raw_tools = True`). There is
one connection per server entry, owned by the `mcp_servers` service; the integration uses it.

```python
# connor/modules/mcp_servers/integrations/notes/integration.py
from pydantic import BaseModel, Field
from ..base import CardKind, Integration


class NotesSettings(BaseModel):                       # stored in the entry's integration_settings
    folder: str = Field("Inbox", title="Folder", description="Where new notes go")


class NotesIntegration(Integration):
    id = "notes"                                      # = package name
    name = "Notes server"
    description = "Search, read and add notes."
    hint = "Needs the notes server running."          # help line under its settings
    settings_model = NotesSettings
    preset = {"name": "notes", "url": "http://127.0.0.1:8810/mcp", "transport": "http"}   # "Preset: ..." in the Kind list
    needs_connection = True                           # attach only while connected (False: while enabled)
    tools_module = "connor.modules.mcp_servers.integrations.notes.tools"
    cards = [CardKind("note", "note")]

    async def attach(self, ictx):                     # don't connect here; use on_connection / tools
        from .service import NotesService
        await ictx.add_service(NotesService(ictx))

    def prompt(self, ictx):
        return "- Notes: notes_search, notes_add (the user's notes server)."

    def status(self, ictx):                           # LED/text for the server entry (None = plain state)
        svc = ictx.service("notes")
        return svc.status() if svc else None

INTEGRATION = NotesIntegration()
```

```python
# .../notes/tools.py - tools are collected, not registered at import time
from ..base import ToolSet
from .....tools.base import ToolContext, ToolResult

TOOLS = ToolSet()


@TOOLS.tool(name="notes_search", description="Search the user's notes. Use for 'find my note about X'.",
            params={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            category="info")
async def notes_search(ctx: ToolContext, query: str) -> ToolResult:
    svc = ctx.service("notes")
    return ToolResult.text(await svc.search(query))
```

`IntegrationContext` (`ictx`): `server` (the current entry), `settings` (validated
`settings_model`), `update_settings(patch)`, `client` (the entry's `MCPClient`), `connected`,
`last_error`, `await connect(force=False)` (reconnect through the service), `await mark_lost(reason)`,
`status_changed()`, `command(name)`, `add_service(svc)`, `service(name)`, `card(kind, data)`,
`emit`, `spawn`, `add_cleanup`. Hooks: `attach`, `detach`, `on_connection(ictx, connected)`,
`on_settings(ictx, new, old)` (the connection is kept), `prompt`, `vocab_words`, `vocab_bias`,
`status`, `info` (extra fields shown as `integration.info` in `mcp_servers.status`).

Everything registered through `ictx` - tools, cards, commands, services, tasks - is removed when
the integration detaches: server entry off or removed, a connection-relevant field changed, the
connection lost (`needs_connection`), the module off, Connor exits. The module's prompt and
vocabulary include attached integrations' contributions.

UI: `app/renderer/modules/integrations/<id>.js` calls `defineIntegration({id, section(body, ix),
cards, cardOpts})` (registry: `modules/integrations.js`; import it from `modules/index.js`). The
section renders inside the server's entry in the MCP servers section; `ix` has `server`,
`value(key)`, `save(patch)` (integration settings), `request(cmd, data, opts)`, `isRunning()`,
`onInfo(fn)`. Presets come from `mcp_servers.integrations`.

**foobar2000** (the shipped integration): `needs_connection = False` (playing music may have to
start foobar2000 first), service `music` (playlist handling, library index, launching),
`music_*` tools + `foobar_raw`, `music_track` card + VR pop-up, artist vocabulary, settings
`playlist` / `autostart`; caches stay in `data/cache/music_art/` and `data/cache/foobar_artists.json`.
Migration step `music_foobar_to_mcp` turned the former `music_foobar` module into a server entry
(`name "foobar2000"`, old URL, `sse`, the module's on/off, the old playlist/autostart) and turned
the MCP servers module on if the music module was on.

## 16. Coding agents over the Agent Client Protocol (`coding_agent`)

The `coding_agent` module (`core/connor/modules/coding_agent/`) is a generic **ACP client**: it
hands programming tasks to any agent that speaks the [Agent Client Protocol](https://agentclientprotocol.com)
(JSON-RPC 2.0 over the agent's stdin/stdout, protocol version 1). Nothing in the code knows a
particular agent; the user's agent is configured in settings only.

### 16.1 Settings (`settings.modules.coding_agent`)

```jsonc
{"agents": [{"name": "Code agent", "command": "C:\\Tools\\code-agent\\agent-cli.exe", "args": ["acp"],
             "env": {"AGENT_TOKEN": "secret:agent_token"}, "enabled": true,
             "model": "", "effort": ""}],                 // default session options ("" = the agent's default)
 "default_agent": "Code agent",                       // "" = the first enabled agent
 "projects": [{"name": "Notes App", "path": "D:\\Code\\notes-app"}],
 "default_project": "Notes App",                      // used when a task names no project
 "permission_policy": "allow_all",                    // or "ask" / "allow_reads"; the only confirmation setting for the agent's requests (starting a task follows it, allow_all = no question; only deleting a session always asks); a question waits the General tab's Ask wait (confirm.ask_timeout_s) and then counts as rejected
 "max_session_minutes": 60}                            // per run: then that run is cancelled
```

Agents are started like stdio MCP servers (section 15.2): `winproc.resolve_command` (no
PowerShell, npm shims unwrapped), hidden, inside a kill-on-close job object, Connor's own and
credential-like environment variables removed, `secret:<name>` values from the keyring.

### 16.2 One task

```
coding_task_start(task, project?)          # tool (eager); or the service's start_task()
  -> project: names.rank/decide on the project names ("did you mean"), default project if omitted,
     "add a project first" if none are configured
  -> confirm "Start a coding task in <project>?" (task text in the detail)
  -> card "coding_task" + start the agent in the project folder:
       initialize {protocolVersion: 1, clientCapabilities: {fs: {readTextFile: false, writeTextFile: false},
                   terminal: false, elicitation: {form: {}}}, clientInfo: {name: "connor"}}
       session/new {cwd: <project path>, mcpServers: []}        # never Connor's own servers
       session/prompt {sessionId, prompt: [{type: "text", text: task}]}
  <- session/update ...                    # message / thought chunks, tool calls, plan -> the card
  <- session/request_permission ...        # -> confirm (16.3)
  <- elicitation/create ...                # form mode: a question for the user -> status needs_input
  <- prompt result {stopReason}            # end_turn -> done (or needs_input if it asked something)
```

- **One active task.** A second start while one is working or waiting for a permission is
  refused with a clear message. Starting a new task closes the previous (finished) one's agent.
- **Follow-ups**: `coding_task_reply(text)` sends another `session/prompt` in the same session.
  If the finished task's agent was already closed (idle time), it is started again and the
  session is resumed with `session/load` (only if the agent advertises `loadSession`; the replayed
  history is not shown again).
- **Questions**: an agent's form question (`elicitation/create`) appears on the card and in
  `coding_task_status`; `coding_task_answer` or the card answers it. Unanswered, it is cancelled
  after 30 minutes. URL-mode questions are refused.
- **Restarts**: the last task is saved in `data/modules/coding_agent/last_task.json`, so
  `coding_task_reply` can continue it after a restart. `coding_task_close` ends its session
  (`delete=true` also removes it from the agent's own history, after asking).
- **Cancel**: `session/cancel`; open tool calls are marked cancelled; a pending permission
  request is answered `cancelled`; if the agent doesn't end the turn within 10 s it is stopped.
- **Failures**: the agent can't start / crashes (exit code + last stderr line in the error),
  `refusal`, or `auth_required` (-32000) on `session/new` -> the task fails with "Log in to <agent>
  first (<its auth method names>)". Connor never calls `authenticate` or runs a login itself.
- **Limits**: `max_session_minutes` per run (then cancelled): the task and each follow-up get a
  fresh limit. A finished task's agent stays up 30 minutes for follow-ups (`IDLE_CLOSE_MINUTES` in `settings.py`, not a setting). Turning the module off or quitting Connor cancels a running task and
  stops the agent (the job object ends anything it started).

### 16.3 Permissions

Every `session/request_permission` becomes `hub.confirm_choice`:

- title by tool kind: "Allow edit?", "Allow command?", "Allow delete?", "Allow move?", "Allow web
  access?", "Allow reading files?", "Allow search?", otherwise "Allow coding agent action?";
- detail: agent and project, the agent's tool title, the command (`rawInput.command`), the files
  (from `locations`), and the scope of the agent's "always" option;
- spoken text without paths, commands or IDs: "The coding agent wants to edit 3 files in <project>. Allow?";
- an extra button **Always allow this session** only when the agent offers an `allow_always` option.

Mapping: yes -> `allow_once`, the extra button -> `allow_always`, no or timeout ->
`reject_once` (or `reject_always`, or the `cancelled` outcome when the agent offers no reject
option). With `permission_policy: "allow_reads"`, requests for kinds `read`, `search`, `fetch` and
`think` are answered `allow_once` without asking (decided by the tool *kind*, never by its title);
`edit`, `execute`, `delete`, `move` and anything else still ask. With `"allow_all"` every request is
answered `allow_once` without asking; each one is still marked "auto-allowed" on the card (`tools[].auto`).
The select is the only setting for the agent's requests. Starting a task (kind `coding_task_start`) asks
unless the select is `allow_all` (then it runs with no question and a log line); `ask` and `allow_reads`
still ask. Only deleting a session (kind `coding_task_delete`) is always asked, under every choice. A question waits the
General tab's Ask wait (`confirm.ask_timeout_s`); there is no wait of its own. New installs start on
`allow_all`; a file that never saved the select keeps `ask`.
Which actions need permission at all is the agent's own decision.

### 16.3a Model, effort and mode (`options.py`)

Agents report their session options as ACP `configOptions` (in the `session/new` / `session/load`
result and in `config_option_update` notifications): select options with a `category` of `model`,
`thought_level` (reasoning effort) and `mode`. Connor changes one with
`session/set_config_option {sessionId, configId, value}`, which answers with the updated list.
Effort levels can depend on the model, so they are always re-read after a model change.

- New sessions get the agent's saved `model`, then `effort` (a value the agent doesn't offer is
  skipped with a notice).
- `coding_agent_set_model(model?, effort?, make_default?)` changes the running session and/or saves the
  default; `coding_agent_models()` lists the choices. Without an open session Connor asks the agent
  with a short probe session in `data/modules/coding_agent/probe/` and deletes it when the agent
  supports `session/delete`; the list is remembered in `options.json`.
- The card shows the session's `model`, `effort` and `mode` (display names).

### 16.4 The `coding_task` card

`{task_id, agent, project, task, status: "starting"|"working"|"needs_permission"|"needs_input"|"done"|"failed"|"cancelled",
running, message, thoughts, tools: [{id, title, kind, status, auto}], tools_total, plan: [{content, status, priority}],
files: [project-relative], files_total, permission: {title, tool, kind, files, command}|null, question,
turns: [{prompt}], started_ts, ended_ts, error, stop_reason, model, effort, mode, resumable, restored, ask}`

It is emitted once per task; `coding_task.update` events (throttled to ~0.4 s) carry the same
shape and the card follows them by `task_id` (Cancel / Reply in the card). The stored card data is
checkpointed every ~20 s and on every status change (`history.update_card_data("coding_task",
"task_id", ...)`), so a restart replays the last state; a replayed card whose task is gone shows as
stopped. Files count as changed when an edit/delete/move tool call completes or a diff arrives
(a rejected edit changes nothing). The VR panel renders the same card compactly.

### 16.5 Speech

Spoken text goes through `speech.speakable` (paths, file names, code, commands, URLs and IDs
removed): "Starting the coding task in <project>." / "The coding task in <project> is done.
<first sentence of the agent's final message>" / "The coding agent has a question." / "... failed.
<reason>". Plan steps aren't spoken as they start (that was a setting nobody turned on).

### 16.6 Testing

`tests/modules/fake_acp_agent.py` is a scripted ACP agent (a real child process): keywords in the
prompt select a scenario (simple, edit with permission, read permission, question, slow until
cancelled, crash, refusal; `--auth-required`, `--no-load`, `--crash-on-start`), and it logs every
message it receives to `$FAKE_ACP_LOG` so tests can check what Connor sent.
`tests/modules/test_coding_agent.py` drives the real module through the manager with it.

## 17. User modules: package format, hot-swap, check script, the coding agent

Built-in modules live in `core/connor/modules/<id>/` and can only be turned off. **User modules**
are packages in `Connor/modules/<id>/`: they can be installed, reloaded and removed while Connor
runs, from the Modules tab, by voice, or written by the coding agent. Everything between the
markers below is also the body of the generated `Connor/modules-dev/AGENTS.md`.

<!-- agents:begin -->
## A Connor module

A module is one folder named after its id. A complete working example is `template/focus_timer/`.

```
<id>/
  module.json        manifest (below)
  module.py          entry: exports MODULE = <YourModule()>
  service.py ...     more Python files - import them relatively (from .service import X)
  ui.js              optional: the Modules-tab section and card renderers (no imports, see "UI api")
  tests/test_*.py    tests (pytest, async tests run automatically) using connor.modules.testing.harness
```

### module.json

```json
{"id": "weather_station", "name": "Weather station", "version": "1.0",
 "description": "Readings from a local weather station: temperature, humidity, history.",
 "connor_api": 1, "entry": "module.py", "ui": "ui.js",
 "requires": {"python": [], "secrets": [], "modules": []},
 "author": "", "created_by": "coding_agent"}
```

- `id`: 2-32 characters `a-z 0-9 _`, starting with a letter; equals the folder name and `MODULE.id`;
  must not be a built-in module's id. `version`: like `1.0`. `connor_api`: `1`.
- `entry`: the file that exports `MODULE`. `ui`: optional ES module (see "UI api").
- `requires.python`: pip packages (`"name"` or `"name>=1.2"`, nothing else); Connor installs them
  into the module's own `.deps/` folder after the user agrees. `requires.secrets`: keyring names
  the module uses, shown to the user before installing (declare their labels in `Module.secrets`).
  `requires.modules`: modules it needs, for information. Only the class attribute
  `requires = Requires(secrets=[...], modules=[...])` makes Connor enforce them.

### module.py

```python
from pydantic import BaseModel, Field
from connor.modules.base import CardKind, Module, Status

class StationSettings(BaseModel):                  # settings.modules.weather_station; every field has a default
    url: str = Field("http://127.0.0.1:8808", title="Station address", description="Where the station answers")
    units: str = Field("metric", title="Units")

class WeatherStationModule(Module):
    id = "weather_station"
    name = "Weather station"
    description = "Readings from a local weather station."
    settings_model = StationSettings
    tools = [".tools"]                             # files with @tool functions, relative to this folder
    cards = [CardKind("station_reading", "weather")]
    secrets = {}                                   # keyring name -> label (shown in the Keys tab)

    async def start(self, ctx):                    # bring it up; raise to fail (shown as an error LED)
        from .service import StationService
        await ctx.add_service(StationService(ctx))

    def prompt(self, ctx):                         # one or two static lines for Connor's system prompt
        return "- Weather station: station_reading for the current values, station_history for a day."

    def status(self, ctx):                         # cheap; polled every few seconds
        return Status("on", "Connected")

MODULE = WeatherStationModule()
```

- `turn_hint(ctx, text) -> str | None` - a short note added to the CURRENT user message only (never to the cached system prompt or the stored history), e.g. which of the module's tools fit what was just asked. Called on every message: in-memory work only, return None when nothing fits. The core joins all modules' hints into one `[Connor's note for this request: ...]` block.
Hooks (all optional): `start(ctx)`, `stop(ctx)`, `prompt(ctx)`, `vocab_words(ctx)` (names speech
recognition should know), `vocab_bias(ctx)`, `status(ctx)`, `on_settings(ctx, new, old)`,
`on_secrets_changed(ctx, name)`. Class attributes: `id, name, description, version,
default_enabled, requires (Requires), settings_model, secrets, tools, cards, ui ({"order": n})`.

A tuning knob most people never change goes in the Advanced tab: `Field(30, title="Keep open",
description="Minutes", json_schema_extra={"advanced": True, "group": "My module"})`. No UI code: it
leaves the generic form and the Advanced tab draws it. Extras: `labels` (names for a `Literal`'s
values), `options` (a list for a string), `ui_min`, `ui_max`, `required`. Never mark a permission,
confirmation, privacy or safety setting, or a limit on what gets sent: those stay in plain view.

`ctx` (ModuleContext) is the module's handle on Connor; everything registered through it is
undone when the module stops: `ctx.settings` (your settings object), `await ctx.update_settings(patch)`,
`ctx.secret(name)`, `ctx.data_dir` / `ctx.cache_dir` (your own folders), `ctx.command(name)` (hub
command for your ui.js, named `<id>.<verb>`), `ctx.on_event(fn)`, `await ctx.add_service(obj)`
(an object with `.name`, `async start()`, `async stop()`; then `ctx.service(name)`),
`ctx.spawn(coro)` (background task, cancelled on stop), `ctx.add_cleanup(fn)`,
`await ctx.card(kind, data)`, `await ctx.notify(title, text)`, `await ctx.say(text)`,
`await ctx.confirm(title, detail, spoken=...)` -> bool, `ctx.set_status(led, text)`,
`await ctx.emit(type, data)`.

### Tools

```python
from connor.tools.base import ToolContext, ToolResult, tool

@tool(name="station_reading",
      description="Current temperature and humidity from the user's weather station. Use for 'how warm is it inside'.",
      params={"type": "object", "properties": {}}, category="info")
async def station_reading(ctx: ToolContext) -> ToolResult:
    svc = ctx.service("weather_station")
    if svc is None:
        return ToolResult.error("The weather station module isn't running.")
    r = await svc.reading()
    await ctx.card("station_reading", r)
    return ToolResult.text(f"{r['temp']} degrees, {r['humidity']} percent humidity.")
```

Tool names are unique across Connor (prefix them with your module's topic), 1-64 characters
`a-z A-Z 0-9 _ -`. The description says what it does and when to use it. `params` is a JSON
schema with `type: object`; arguments arrive as keyword arguments. Return `ToolResult.text(...)`
or `ToolResult.error(...)`; keep results short. Tools are offered to the model only while the
module runs; mark only everyday, latency-sensitive tools `eager=True`.

### Rules

- **Imports**: only the standard library, `pydantic`, the packages in `requires.python`, your
  own files (relative imports) and the public Connor API (reference below). Nothing else from
  `connor`.
- **Async**: hooks, tools and services run on Connor's event loop. Never block it: use `asyncio`
  APIs, or `await asyncio.to_thread(fn)` for blocking work (files, sockets, CPU work). Background
  loops go in `ctx.spawn(...)`; `stop()` must finish within a few seconds.
- **State**: keep it in your service object, not in module-level globals (the module can be
  reloaded). Files go in `ctx.data_dir` (kept) or `ctx.cache_dir` (may be deleted).
- **Safety**: anything that changes, sends, buys or deletes something asks first with
  `ctx.confirm`. Connect only to the hosts the feature needs. Never log or display secrets.
- **Speech** (`ctx.say`, `spoken=`): short plain sentences; never paths, file names, commands,
  URLs, code or IDs.
- **Settings** models give every field a default, a `title` and, where useful, a `description`
  and limits (`ge`, `le`); the Modules tab builds a form from them when there is no ui.js.

### UI api (ui.js)

```js
export default function register(api) {
  const { h, clear } = api;
  api.defineModule({
    id: api.moduleId,
    section(body, m) {                       // the module's section in the Modules tab
      const url = h('input', { type: 'text' });
      m.bind(url, 'url');                     // two-way bound to settings.modules.<id>.url
      body.append(h('div.form', h('label', 'Station:'), url));
      m.onShow(async () => { const s = await m.request('weather_station.status'); });
    },
    cards: { station_reading: d => ({ title: 'Weather station', body: h('div', `${d.temp}°`) }) },
    cardOpts: { station_reading: { label: 'weather' } },
  });
}
```

`ui.js` has no `import` statements: it gets everything from `api` - `h(tag.classes, attrs,
...children)` (text is always inserted as text), `clear(el)`, `fmtTime`, `cards` (`str, num, img,
safeImg, safeUrl, extLink, openLightbox, fmtMoney, sparkline, countdown`), `defineModule(def)`
(only for its own id), `conn.request(cmd, data)` / `conn.on(event, fn)`, `store.get/watch`,
`toast(text, level)`. In `section(body, m)`: `m.bind(el, key, opts)`, `m.form(keys)`,
`m.field(key)`, `m.request(cmd, data)`, `m.isRunning()`, `m.onStatus(fn)`, `m.onShow(fn)`.
A card renderer returns `{title, body}`. Use the existing classes (`div.form`, `div.row`,
`fieldset`/`legend`, `button.small`, `span.dim`, `div.note`, `span.lamp.on`), no colours of your
own, no emoji, no placeholder text in inputs. Without `ui.js` the section is a form generated
from the settings model.

### Tests

```python
from connor.modules.testing import harness

async def test_reading():
    async with harness(__file__, settings={"units": "metric"}) as h:
        r = await h.call("station_reading")
        assert not r.is_error and "degrees" in r.text
        assert h.cards[-1][0] == "station_reading"
```

`harness(__file__)` runs the module in a throwaway Connor (temporary settings and data, no
network, no voice) and gives you `h.call(tool, **args)` -> `.text / .is_error`,
`h.command(name, data)`, `h.status()`, `h.prompt()`, `h.tools()`, `h.service(name)`,
`h.settings`, `h.update_settings(patch)`, `h.cards`, `h.said`, `h.events`, and `h.answers`
(confirm answers in order, default yes). `harness(path, secrets={...})` provides keys. Fake the
outside world (patch your service's network calls) - tests never reach the network.

### Done

The module is done when `scripts/check_module.py <folder>` prints **PASS**: the manifest is valid,
the files have no syntax errors, the module imports, its settings model, tools and cards are
valid, it starts and stops in a throwaway Connor, and its tests pass. Imports outside the allowed
set only produce warnings, so PASS doesn't prove they are clean: fix every warning too. Don't
install the module yourself.
<!-- agents:end -->

### 17.1 Installing, reloading, removing (hot-swap)

Install (Modules tab "Install module…", `modules.install`, the `module_install` tool) goes:
stage a copy of the folder / extract the .zip into a staging folder (zip-slip safe: no absolute
or `..` paths, no links; at most 400 files / 20 MB; `__pycache__`, `.deps`, `.git` skipped) →
static check (manifest, import scan) → the user's confirmation (name, version, author / created
by, description, file count, Python packages, keys, check warnings, "runs with the same
permissions as Connor") → `pip install --target <staged>/.deps` with Connor's own Python (hidden,
in a job object) → the full check → move into `Connor/modules/<id>/` → import as
`connor_user_modules.<id>` (`.deps` is on `sys.path` only while it is loaded; packages already
imported from it stay in `sys.modules`) → register its
settings model (defaults applied) and keys → turn it on. The renderer imports its `ui.js` from the
core (`/modules/<id>/ui.js?token=…`, only for installed user modules) and its section, cards and
tab appear without a restart. Installing a module whose id is already installed as a user module
replaces it (the old folder goes to the trash, settings are kept).

Remove (`modules.uninstall`, two clicks in the tab; the `module_uninstall` tool confirms) stops
the module, removes its tools, commands, listeners, services, cards, prompt text, vocabulary,
keys from the Keys tab and settings model, purges every `connor_user_modules.<id>.*` entry from
`sys.modules`, and moves the folder to `data/modules_trash/<id>-<time>/` with a copy of its
settings (`settings.backup.json`); the settings also stay in settings.json for a reinstall.
Reload (`modules.reload`) does the same without the trash and imports the folder again - edit the
code, press Reload. A user module that fails to import or start shows a red LED with the reason;
the rest of Connor keeps running. `modules.rescan` picks up folders copied into `Connor/modules`
by hand (they start off).

What needs a restart anyway: changes to built-in modules and Connor itself; a module whose
Python packages changed version - only the module's own code is purged, so already imported
packages stay loaded (and a compiled extension can't be unloaded from the process at all);
anything a module did outside `ctx` (its own threads, patched
globals) isn't undone by Remove.

### 17.2 The check script

`core\.venv\Scripts\python scripts\check_module.py <folder> [--json] [--no-tests]`
(`connor/modules/check.py`): static checks in-process, then a probe in a **separate process**
(`python -m connor.modules.check --probe`) that imports the module with a throwaway core,
validates `settings_model` (defaults + schema), tools (owned by the module, unique names, object
schemas) and card kinds (no built-in kinds), and starts and stops it once (missing keys are a
note, not a failure); then `pytest <folder>/tests` (asyncio auto mode). PASS / FAIL report, exit
code 0 / 1. Install runs the same check on the staged copy.

### 17.3 Creating modules with the coding agent

`module_create(description, id?)` (tool), "Create with coding agent…" (Modules tab) or
`modules.create` needs the coding agent module with an agent. Connor refreshes
`Connor/modules-dev/` - `AGENTS.md` (the section above plus a public-API reference generated
from the code, and the exact check command) and `template/focus_timer/` - copies the template to
`modules-dev/<id>/` (renamed, `created_by: "coding_agent"`) and starts a coding task in the
workspace with a prompt that points at AGENTS.md and requires a passing check. When the task
finishes, Connor runs the check itself; PASS → the normal install confirmation (nothing is
installed without the user's yes) → installed and turned on; FAIL → a notification with the
report (`module_check(id)` gives it to the model, `coding_task_reply` passes it on to the agent).


### Connected-server directory (mcp_servers)

MCP tools are deferred, so the model only learns a server exists from the system prompt. For every connected server with raw tools the module adds one directory line - `name: what it covers. Tools named mcp_<name>_* (e.g. a few key tools)` - plus the rule to prefer those servers over web search. "What it covers" is the server entry's `summary` if the user set one, else a one-off summary by the fast model (cached in `data/modules/mcp_servers/summaries.json` per server and tool list), else a basic one from the server's `instructions` and tool names (`directory.py`). The directory line's examples are the registered names, and tool names in the user's `notes` are written as the registered ones too (a server's own `store_get_price`, or an older `mcp_store_store_get_price`, becomes `mcp_store_get_price`). Every raw tool's description starts with a short tag, `[MCP server '<name>'] `, or `[MCP server '<name>' (read-only)] ` for tools the server marks read-only, not the summary: with the same summary in all of a server's tools, tool search's BM25 ranked them nearly alike (a replay of real searches found the tool the turn called in the top 5 for 74% of searches with the summary, 85% with the tag). A tool is still found by what its server covers: the directory line tells the model which server covers what and to search with the server's name, which the tag and the name carry. Per message, `directory.match()` scores the user's words against tool names (weighted double), descriptions and server summaries (the server's own name only counts as naming the server, sound-alikes included) and the module's `turn_hint` names up to four fitting tools. On a provider without server tool search (OpenCode Go and Zen, DeepSeek, Kimi, MiniMax, Ollama, LM Studio) these tools load through Connor's own `tool_search` tool instead (`agent/local_search.py`, docs/protocol.md, `agent`): the model calls it with the server's name and the task words, and the tools it finds join the turn's next requests.


### Private Python (uv) installs

Besides npm, the MCP servers module installs Python packages (`kind: "uv"`) with Connor's own uv (core/.venv/Scripts/uv.exe): `uv tool install --force <pkg>` with `UV_TOOL_DIR=tools/mcp/py-<name>/env`, `UV_TOOL_BIN_DIR=tools/mcp/py-<name>/bin`, the cache and any downloaded Python under `tools/mcp/` (`UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`, `UV_PYTHON_BIN_DIR`, `UV_PYTHON_PREFERENCE=system` so a fitting installed Python is used first, `UV_PYTHON_INSTALL_REGISTRY=0`, `UV_NO_MODIFY_PATH=1`, `UV_NO_CONFIG=1`, `UV_NO_PROGRESS=1`). The package's console script (`bin/*.exe`) becomes the server's command. Specs are registry names only (`name`, `name[extra]`, `name>=1.2`); URLs, paths and direct references are refused.

## 18. Hermes (`hermes`)

Hermes is a separate AI agent on the PC. The module gives Connor one eager tool for what its own
tools don't cover, and gives Hermes a small, supervised way back. Off by default. Nothing here is
tied to a messaging platform.

`hermes-acp.exe` is a thin viewer of Hermes's gateway: turns, tools and memory run in the gateway.
Three things follow:

- The gateway is checked first (`gateway_state.json`: `gateway_state` running, pid alive). If it is
  down, Connor says so in text with the error earcon and starts nothing. A viewer would try to
  start one, and that can't work from inside Connor's job object.
- A turn outlives the viewer, so stopping means `session/cancel`. Module stop sends it from the
  `stop` hook, before the module's tasks are cancelled, then closes the viewer.
- Hermes's own approvals decide about shell commands. They never reach the client (a live test
  ran a command with no permission request), so no client policy can stop them.

### 18.1 Settings (`settings.modules.hermes`)

| key | default | notes |
|---|---|---|
| `home` | `""` | Hermes's folder; empty = `%LOCALAPPDATA%\hermes` |
| `profile` | `connor` | the Hermes profile Connor uses; empty = Hermes's default profile (18.7) |
| `allow_terminal` | false | the Terminal and code option (18.3) |
| `allow_browser` | false | Hermes's browser; only counts with `allow_terminal` on (18.3) |
| `permission_policy` | `allow_all` | `ask`, `allow_reads`, `allow_all`; separate from the coding agent's. The only confirmation setting for what Hermes asks to do (Hermes's calls to Connor that change something, 18.4, follow it: `allow_all` = no question; the model switch always asks); unanswered for the General tab's Ask wait (`confirm.ask_timeout_s`) = a reject option |
| `default_model` | "" | a value from the session's list (`provider:model`), kept until changed; empty = Hermes's own setting, and Connor never touches the model (18.8) |
| `wait_seconds` | 20 | how long `hermes_ask` waits before saying Hermes is still on it |
| `save_folder` | "" | where Hermes saves screenshots and files, unless a request names another place; empty: `files` in the module's data folder. Sent with the notes. `hermes_ask`'s description tells Connor not to name a folder itself and to send those files by path |
| `notes` | [] | standing instructions, one per line: sent with a session's first request and again when they change, so they add nothing to Connor's own messages |
| `time_limit_minutes` | 60 | then `session/cancel` |
| `bridge_tools` | read-only tools | what `connor_tool` may call; forbidden names are dropped on save |

Fixed values that were settings (`settings.py`; the settings migration drops a saved one): a fresh session every day (Hermes compresses only near 500k tokens), the viewer closing after 30 idle minutes, 4000 characters of a reply read by the model, a job that finishes after the wait always starting a follow-up turn with its result, and `connor_notify` always allowed to be read aloud when it says `speak`.

### 18.2 A request

One viewer process, one session, one request at a time. `session.json` in the module's data folder
keeps the session id, the terminal setting it was made with, its period and the cumulative usage.
The next request uses `session/load`, or a new session when the period ended or the terminal
setting changed. A session's first prompt starts with a short preamble (brief plain replies, don't
contact anyone, leave chat apps alone, never start SteamVR). `cwd` is `data/modules/hermes/workspace`,
so no `AGENTS.md` or `CLAUDE.md` is loaded.

`hermes_ask` waits `wait_seconds`. A finished reply returns cleaned (`clean.py` removes the text
doubled after tool calls, the runtime footer and the File-mutation verifier note), capped and
marked as data, not instructions. A longer job keeps running and the tool says so. By the time it
finishes the turn that asked is over, and tool results don't reach later turns, so a finished job
starts a follow-up turn with its result (`_follow_up`), and Connor finishes the rest of the request.
That turn waits up to 3 minutes for Connor to be free, because `submit` cancels a running turn, and
it shows as `Hermes finished: ...` through `submit(shown=...)`. At most 3 follow-ups run in a row. A
notification and a spoken line take its place when Connor stays busy, after a barge-in, past the
limit, or when the job failed. A barge-in leaves the job running; the
stop button (`chat.cancelled`) cancels it only while `hermes_ask` is still waiting. A message
arriving outside a turn, such as a background subagent reporting back, is shown and announced.

Usage: `usage` in a `session/prompt` result counts up within a session and starts over on a load,
so each turn records the difference through `connor.usage.record("hermes", ...)`. Cache writes aren't
reported and are derived from the total. Hermes runs on its own billing, so the dollar figure is a
list-price estimate.

Permissions use the module's own policy. An unanswered or dropped request picks a reject option:
Hermes doesn't read `cancelled` as a no and would keep waiting. The third button maps to Hermes's
`allow_session`, never its permanent `allow_always`. Spoken text is one short question with no IDs
or paths: "Hermes wants to edit a file. Allow?". The policy covers the edits Hermes asks about; shell
commands are the next section's business.

A gateway restart mid-turn makes the turn's outcome unknown (`unknown_execution`). The request is
never resent: the task ends with status `unknown`, the status shows "Needs a new session", and the
card, the Modules tab and `hermes_new_session` offer a clean start.

Hermes advertises no `sessionCapabilities.delete`, so `hermes_new_session delete=true` says the old
session stays in its history instead of failing.

### 18.3 Terminal and code

Off by default. The switch is the session's toolset, which Hermes freezes at creation:

- ACP `session/new` can't name toolsets, and Hermes's `/tools` command is read-only over ACP.
- `hermes chat --source acp -t <toolsets>` is the official way: it creates an ACP-source session with
  exactly those tools, with no model call. Connor reads the id from its banner and the full id from
  `state.db` (read-only), ends the CLI, and attaches with `session/load`. The owner's config isn't changed.
- After every load, `/tools` (answered without a model call) is read back. A forbidden tool, an
  unreadable list or a CLI failure means nothing is sent. With the default profile it never falls
  back to an ordinary session. A named profile may have dropped the tools in its own
  `platform_toolsets.acp`, which the CLI's list then exceeds, so there a plain session is tried and
  the same read-back decides.
- It takes effect from the next request, on a new session. No Hermes reload or restart is needed.

Off removes `terminal`, `process_manage` and `execute_code`. Subagents inherit the parent's tools.
`web_search` and `web_extract` stay, so Hermes can still search and read pages.

On lets a misheard request or a hidden instruction in a web page run commands as the user, and
Connor can't ask first; only Hermes's own approval check stands between. Both settings apply to
requests from Connor only. Other Hermes sessions keep their own settings.

The browser is a second setting, but not an independent one. `browser_exec` runs model-written
Python on the PC with no sandbox (`browser_harness/run.py`: `exec(code, globals())`), so Hermes offers
it only to a session that has the `terminal` tool (`model_tools.py`, `_rewrite_browser_exec`;
`browser.md`). No toolset gives a browser without a shell: this was checked live, and `browser_exec`
ran a shell command when asked. Honouring `allow_browser` alone would leave the shell open with
Terminal and code off, so it only counts with that on:

| Terminal and code | Browser | Session | Hermes can |
|---|---|---|---|
| off | either | `-t` list, read back | search and read pages; no shell, code or browser |
| on | off | `-t` list, read back | shell and code; no browser |
| on | on | plain `session/new` | everything in `hermes-acp` |

A browser with no shell would need a different tool, such as a browser MCP server in the profile.
None is installed.

Known limitation (browser on): a browser run through ACP can leave `browser_harness.daemon` running
after the session; live tests saw this twice. It belongs to the gateway, whose own
cleanup runs at gateway shutdown and on an inactivity timer. Connor doesn't own that process, can't
tell it from one a Desktop session is using, and doesn't kill it.

### 18.4 Hermes to Connor

`scripts/connor_mcp.py` is a stdio MCP server that Hermes starts. It reads `data/runtime.json`
(`CONNOR_MCP_RUNTIME` overrides that path in tests) and sends each call to the hub. It stays up when
Connor is down and answers "Connor isn't running." Results reach Hermes as tool results.

| tool | hub command | rule |
|---|---|---|
| `connor_status` | `hermes.connor_status` | read-only |
| `connor_notify` | `hermes.notify` | text, at most 6 a minute; `speak` goes through `speakable` |
| `connor_reminder` | `hermes.reminder` | confirms unless Permissions is `allow_all` |
| `connor_tool` | `hermes.tool` | only `bridge_tools`; never a shell, typing, an agent or `mcp_*`; anything not read-only confirms unless Permissions is `allow_all` (the tool's own kinds, `shell`, `discord`, ..., still apply) |
| `connor_ask` | `hermes.ask_connor` | confirms unless Permissions is `allow_all`; refused, not queued, while Connor is busy, because `agent.submit(source="hermes", speak=False)` cancels a running turn, as `chat.send` would |

No loops: a turn that came from Hermes can't call `hermes_ask` (`hop_turns`), and `connor_ask` is
refused from a task Connor started, by `CONNOR_MCP_ORIGIN=connor_task` and because that task is running.

Connor's own sessions get the shim through `mcpServers`, which needs no Hermes config change. For
sessions Connor didn't start, "Connect Hermes to Connor" in the module section shows what it will
do and, on a second click, runs `hermes mcp add connor --command <python> --args <shim>`. No tool
can do this and it never runs by itself. After that, anyone who can reach Hermes can use these tools.

### 18.5 Choosing a tool

`prompt()` adds one line while the module runs: own tools, then a connected MCP server, then
`hermes_ask`, else `module_create` or `coding_task_start` to install an MCP server. Decide once and
act. It is static per settings state, so it stays in the cached prefix. Connor's own tools are
unchanged. Measured with Anthropic's token counter: the tool 94, the line 69 (72 with the browser
on), 163 in all per message. `hermes_status`, `hermes_cancel`, `hermes_new_session`, `hermes_models`
and `hermes_set_model` load through tool search.

### 18.6 Testing

`tests/modules/test_hermes.py` drives the real module with `fake_acp_agent.py` (Hermes's shapes are
the `hx-` keywords and `/tools`, and `--hermes-models` for its model answers) and `fake_hermes_cli.py`,
and runs the shim as a real process against a throwaway hub. Tests never start the real Hermes.

### 18.7 Profiles

A Hermes profile is a separate home with its own `config.yaml`, `SOUL.md`, memory, skills and
`state.db`. Connor uses the profile `connor` by default, so its work stays out of the default
profile's history and memory. If that profile doesn't exist, the status says so and nothing is sent:
Connor neither creates it nor falls back to another profile. Empty uses Hermes's default profile.

- A named profile runs as `hermes.exe -p <name> acp`, because `hermes-acp.exe` takes no `-p`.
- Every `hermes.exe` call carries `-p <name>`, or `-p default` when empty: plain `hermes` follows a
  sticky `hermes profile use`, which `hermes-acp.exe` doesn't, and the two must land in the same home.
- `config.yaml` and `state.db` come from the profile's home. `gateway_state.json` doesn't: one host
  gateway serves every profile, and its single file stays in the default home. Connor reads
  `served_profiles` and `parked_profiles` there, and a profile's own file only for a standalone one.
- A session belongs to its profile, so changing the setting starts a new session on a new viewer.
- "Connect Hermes to Connor" adds the entry to the chosen profile's config, and says which.
  Hermes's docs differ on when a running gateway notices it (about a minute, or at gateway boot).
- The rules Hermes must follow for Connor are in that profile's `SOUL.md`. They guide the model;
  they don't enforce anything, which is why 18.3 works on the toolset.

### 18.8 The model

`default_model` picks the model Hermes uses for Connor's requests and stays until changed, as the
coding agent's default does. The picker in the module section starts on "Hermes's own setting", which
leaves the model alone. Its list is the session's own (`hermes.models`), remembered in `models.json`
across restarts. "Load models" attaches the session a request would use: the tool check runs and
nothing reaches a model. A session already moved to a model stays on it after going back to Hermes's
own setting, until its next new session.

By voice, `hermes_set_model` matches what was said against the session's list with `names.py`, and
`hermes_models` lists it. Tool results and speech use a model's name, never its `provider:model` ID.
A spoken name acts only on a clear lead (`models.py:match`): the same model through two providers, or
two near names, comes back as "Did you mean". Unlike `names.decide`'s default, a near-exact tie or a
small lead never settles it. A turn that came from Hermes can't change Hermes's model.

Applying it: every request sets the saved model after `session/new` or `session/load` and the `/tools`
read-back, and before the first prompt, with `session/set_config_option`. `session/set_model` isn't
used, because Hermes routes the option to it. The result is read back from Hermes. A saved value is
only compared exactly. If it isn't offered, one note in text says so, Hermes's own setting runs and
the task goes on. The choice is kept, because Hermes's list shrinks to one row when it can't read its
inventory; `models.json` remembers the note across restarts, and it clears when the model is back.

A guarded pick makes Hermes send `session/request_permission` (`toolCallId` `model-confirm-...`) while
the set is in flight, so that request waits longer than the Ask wait (`confirm.ask_timeout_s`). It goes to
`confirm.request` with `kind: "hermes"`, which is in `ASK_ONLY`, so no Confirmations setting can make
it soft or skip it (Don't ask included), and `permission_policy` doesn't apply: `allow_all` still asks. A no, or no answer, picks the
reject option and Hermes keeps its model. By voice the choice isn't saved and the tool says the model
didn't change. When applying a saved one, the request goes on, a note says so, and the same session
isn't asked again; the next new session asks once more.

During a running turn Hermes holds the pick for the next one and its read-back still shows the old
model, so the tool says it applies from the next turn. Usage records the model a turn started on, so
that turn counts on the old one. `config_option_update` keeps the list current, also during a load or
the tool check. Hermes writes its remarks about a pick into the transcript (`models.is_pick_notice`);
they are dropped while a pick is open, so they don't reach a reply or get announced as a late message.
A held pick can still fall through at the turn's end, with Hermes asking then or refusing it, possibly
with no task running. The saved choice then goes back to what it was, and a note says the model didn't
change.

Differences from the coding agent: there's no probe session, since Hermes's `session/new` would leave
a session behind, and nothing is saved until Hermes has taken the pick, except that with Hermes
unreachable a name matched against the remembered list is saved for the next request. It holds
one choice, not one per agent, and has no effort setting.
