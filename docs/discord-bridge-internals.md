# Discord bridge — internals & rebuild guide

How Connor's **Discord bridge** works under the hood: a second Discord client (the build in
`bridge_build`: **Discord Stable** by default, PTB or Canary) running on a **hidden Windows desktop**, read and driven purely through **Windows UI Automation (UIA)**
and **posted window messages**. This file is for engineers who need to understand, debug or
**recreate it from scratch**. It lists every selector, constant, timing and every gotcha we hit.
The user-facing description is `docs/discord-bridge.md`.

State of the code this describes: `core/connor/modules/discord/bridge/` — `service.py` (service, worker,
live backend), `client.py` (all Discord-UI logic on plain node trees), `uia.py` (UIA snapshot layer),
`winapi.py` (desktop/process/input/capture plumbing). Tests: `core/tests/discord_bridge/`.
Verified against **Discord Stable 1.0.9266, English UI, Windows 11, Nov 2026**. PTB and Canary go through
the same bridge code but have only run against fakes (§2.4), and selectors can differ on a newer client.

---

## 0. Ground rules (non-negotiable design constraints)

* **The user's main client is never touched** — no focus, no input, no kill, no memory reads, no
  UIA on it from the bridge. Other builds' windows are only *skipped* while enumerating windows,
  and process filtering is by exe path. The chosen build gets the same treatment while it's open
  as the user's own client (see §2.4). The owner's own is Canary, so theirs stays on Stable.
* **No token, no client mods, no network.** No token extraction, no injection, no CDP/remote
  debugging, no Discord HTTP/gateway calls, no Local Storage/IndexedDB reads (they sit next to auth
  data — explicitly off-limits). Only: one Chromium accessibility flag, UIA, posted window messages,
  OS desktop plumbing, PrintWindow. It behaves like assistive technology at human pace.
* **Input only ever goes to the hidden desktop.** Every input primitive in `LiveBackend` is a no-op
  when the bridge runs on the visible desktop ("show" mode is read-only).
* **Never send to the wrong person.** Every send re-verifies the open DM (window title + composer
  label) right before Enter. Group DMs are never matched. Channels (`#…`) are refused.
* **Never report a send that went out as failed** (callers would retry → duplicates). See
  `last_send_status` (§5.1).
* **ToS:** automating a user account ("self-botting") violates Discord's Terms of Service. The user
  accepted that risk. Detection is still possible (command-line flag, typing cadence, timing) with
  consequences up to account termination. Keep volume low and pacing human.

---

## 1. Architecture & threading

### 1.1 Components

```
asyncio (Connor core loop)                    worker thread "discord-bridge" (STA, hidden desktop)
──────────────────────────                    ─────────────────────────────────────────────────────
DiscordBridge (service.py)                    _Worker.run():
  public API, hub commands, status              SetThreadDesktop(ConnorDiscord)  ← before ANY COM/window
  _call(fn, timeout) ──submit(fn)──► queue ──►  LiveBackend(desktop) → LiveTree() → CoInitializeEx(STA)
  persona/tools await results ◄──Future─────    DiscordUI(backend)  (client.py, all UI logic)
                                                loop: job from queue, else _poll() every bridge_poll_s
```

* **One worker thread owns every UIA/COM object** (`_Worker`, `daemon=True`, name
  `discord-bridge`). Order in `run()` matters: `desk.attach_current_thread()` →
  `user32.SetThreadDesktop(handle)` **must** happen on a fresh thread *before* it creates any
  window or COM object (SetThreadDesktop fails once the thread has windows/hooks). Then
  `LiveBackend` → `LiveTree` → `_Uia()` which calls `comtypes.CoInitializeEx(COINIT_APARTMENTTHREADED)`,
  `GetModule("UIAutomationCore.dll")`, `CreateObject(CUIAutomation)`. On exit it calls
  `CoUninitialize()` only if it was a `LiveBackend` (tests use fakes).
* **Job queue:** `queue.Queue` of `(fn, concurrent.futures.Future)`; `None` = shutdown. `_call(fn,
  timeout)` → `asyncio.wait_for(asyncio.wrap_future(worker.submit(fn)), timeout)`. A job is
  `fn(ui: DiscordUI) -> result`; exceptions are forwarded to the awaiting coroutine. **A timed-out
  `_call` does not stop the job** — it keeps running on the worker (relevant for long jobs; that's
  why favorites are chunked, §5.3).
* **Polling:** between jobs the worker waits `jobs.get(timeout=next_poll-now)`; on `queue.Empty` it
  runs `bridge._poll(ui)` then schedules the next poll after `bridge_poll_s`. Jobs always win over
  polls; a long job delays polling. `NotReady` (window/snapshot missing) during a poll →
  `_note_error` + `_maybe_relaunch()`; other exceptions → `last_error = "poll: …"`.
* Worker start: `_start_worker` waits `ready.wait(30)`; init errors surface as
  `"worker init failed: …"`. Stop: `shutdown()` + `join(5)`.
* **No polling until the bridge is up** (`mode` hidden/visible; re-checked every 0.1 s): the first
  poll used to run while `start_bridge` was still waiting for the window and logged a spurious
  `"Discord window not found on the bridge desktop"` after every launch.
* `DiscordUI` (client.py) is **backend-agnostic**: it only sees `Node` trees and a `Backend`
  protocol (`window, snapshot, title, post_char, post_key, activate, click, sleep, now` + optional
  `wheel, paste_image, file_dialog, cancel_file_dialog, capture`). All waits use `backend.now()` /
  `backend.sleep()` so tests run on a fake clock.

### 1.2 Lifecycle & modes

`mode ∈ stopped | starting | hidden | visible | error`.

* `start()` (core service start): autostarts when `settings.modules.discord.bridge == "background"`;
  subscribes to settings changes (switching the setting starts/stops the bridge live); starts the
  favorites maintenance ticker (§5.3).
* `start_bridge(takeover=True)`: `_ensure_client_hidden` (attach or launch, §2) → start worker →
  wait for the window `READY_TIMEOUT_S = 90 s` (polled every 1 s, `_call` timeout 100 s) →
  `mode = hidden` → `_prepare` (`_call` timeout 30 s): wait up to 25 s for the account panel
  (= logged in), set `logged_in`/`account`, and **park on Friends** if a DM is open.
* `stop_bridge(close_client=True)`, `stop()` (core stop) closes the client unless
  `bridge_keep_running`.
* `show()`: refuse if it's the user's own client (§2.4), else stop worker, kill the client, relaunch
  on the **visible** desktop (`lpDesktop WinSta0\Default`), worker in visible mode (read-only). Used
  to log in / look at it. Sets `_shown`, which `_kill_client` clears.
* `hide()`: kill, then `start_bridge(takeover=True)` on the hidden desktop.
* `_maybe_relaunch()` (worker thread, after `NotReady`): if the client's main process is gone, relaunch
  on the hidden desktop, **max 3 relaunches per 10 min** (`MAX_RELAUNCHES`), then
  `"<label> keeps exiting; not relaunching (use discord_bridge.start)"`. If it's been opened by hand
  in the meantime (§2.4), `mode = error` with the own-client text instead, and it stays theirs.
* **Switching build** (`_switch_build`, from the settings hook; §2.4).
* `_usable()`: only `mode == hidden` with a live worker; otherwise every API call returns
  `[]`/`False` with `last_error = "bridge not running hidden (mode=…)"`.

### 1.3 Public API (persona engine, tools)

```python
bridge = core.services["discord_bridge"]
bridge.on_incoming(cb)                               # cb(friend: str, msg: dict) async; called on the core loop
await bridge.recent_messages(friend, limit=30)       # oldest first; media resolved (§6); timeout 45 s
await bridge.read_messages(friend, limit, media=True, include_me=False)   # diagnostics variant; timeout 60 s
await bridge.send(friend, text) -> bool              # paced; last_send_status set (§5.1)
await bridge.send_image(friend, path, caption="") -> bool          # §5.2; timeout 120 s
await bridge.favorite_gifs(refresh=False) -> list    # [{slug,title,url|None,pct}] (§5.3)
await bridge.send_favorite_gif(friend, slug) -> bool # §5.4; timeout 240 s
await bridge.screenshot() -> Path | None             # §7
bridge.last_send_status                              # "confirmed" | "unconfirmed" | "failed"
bridge.status                                        # dict below
```

**Message dict** (`parse_messages`, `recent_messages`, `on_incoming` payload):

```python
{"author": "me" | "them", "name": "tomfox", "text": "…", "ts": 1793563174.101, "id": "1566542236383059969",
 "attachments": [{"url": str | None, "kind": "image|gif|video|file|sticker|embed", "name": str,
                  "path": "C:\\…\\data\\cache\\incoming_media\\<id>_<i>.png"  # optional, §6
                 }]}
```
`on_incoming` payloads are always `author: "them"` and carry a *copy* of the attachments list.
Text of a media-only message = its URLs, else tags `"[gif]"`, `"[sticker: Wumpus wave]"`, else
`"[attachment]"`.

**`status`** keys: `mode, running (worker alive AND the client's main process alive), logged_in,
desktop ("ConnorDiscord" | "Default" | None), last_error, pid, version (app-x.y.z), build, build_label,
own_client (the text to show when the build is the user's own client, else ""), account
{display, username}, current_channel, unread [{name, count}], watching (sorted names | "all"),
last_poll (epoch), poll_ms, sends_last_hour, favorite_gifs {refreshing, progress_pct, read,
seconds?}, last_send_status`. Every lifecycle change emits hub event `discord_bridge.status`.

**Hub commands:** `discord_bridge.status`, `.start {takeover?}`, `.stop {close_client?}`,
`.show`, `.hide`, `.builds` → `{builds: [{id, label, installed, version, own}], selected, active}`,
`.favorite_gifs {refresh?}` → list, `.send_favorite_gif {friend, slug}` →
`{ok, status, error}`, `.send_image {friend, path, caption?}` → `{ok, status, error}`,
`.screenshot` → `{path, url (core.file_url), title}` or `{error, …}`, `.read {friend, limit?,
media?, include_me?}` → `{messages, error}` (read-only diagnostics).

**Who uses it:** the persona (`persona/service.py`) attaches via `on_incoming`, builds context with
`recent_messages(friend, limit=50)` merged backwards with its local DM history (dedupe by id),
picks favorite GIF titles from `favorite_gifs()`, sends with `send` / `send_image` /
`send_favorite_gif`. Tools: `modules/discord/tools/send.py` (`discord_send_message`, plus the shared
`bridge_for_send(ctx)` readiness flow and `sent_text`/`failed_text` reporting),
`modules/discord/tools/image.py` (`discord_send_image`), `modules/discord/tools/persona.py`.

**There is no main-client path at all.** The old foreground automation of the user's own Discord
(Ctrl+K switcher + keyboard paste: `Driver`, `run_flow`, `send_image_desktop`, the `discord_open_dm`
tool) was removed at the user's request — it could drive Canary (a test once did), and bridge failures
are to be fixed in the bridge. The `modules.discord.bridge` setting value `"desktop"` is legacy and acts like
`"off"`.

**Readiness** (`DiscordBridge.readiness()` → `ready | starting | not_logged_in | visible | off |
stopped | error`; `ready()` = hidden + worker alive + the client running + logged in):
* `bridge_for_send(ctx)` (tools): `ready` → send; `off` (setting not "background" and not running) →
  `ctx.confirm("Start background Discord?", "Background Discord is off. Start it to send this?",
  kind="discord_bridge_start")` → approved: `ensure_ready(start=True)` (starts it **for this session
  only**; the saved setting = the user's autostart choice / Persona-tab checkbox is not changed) →
  declined: `"Background Discord is off - nothing was sent."`; `starting`/`stopped`/`error` →
  `ensure_ready()`; `not_logged_in` → "log in via the Discord tab's Show button, then Hide";
  `visible` → "press Hide". The tool confirms the message first, then (if needed) the start.
* `ensure_ready(start=None, timeout=45)`: starts the client (as a background task, so the wait stays
  bounded although `start_bridge` itself can take 90 + 30 s) when `start` is true or the setting is
  "background", then polls `readiness()` every 0.5 s until ready / a terminal state / 45 s.
* `_paced_send` (all sends incl. persona) calls `ensure_ready()` when not ready: a restart
  (`hide()` → mode `stopped` → `starting`) or a crash relaunch with the setting on is waited out
  instead of failing (`"bridge not running hidden (mode=stopped)"` used to fail persona drafts). With
  the setting off, persona sends fail with the "off" text (they never auto-start the client).
* Results: `sent_text` reports `unconfirmed` as sent + "Don't resend"; `failed_text` says nothing was
  confirmed and to check the DM before retrying.

### 1.4 The poll (`_poll`, every `bridge_poll_s`; config default 2.5 s, code fallback 6 s; ~50–100 ms)

1. Snapshot; update `logged_in`, `account`, `last_poll`; clear *transient* errors (prefixes
   `"Discord window not found"`, `"UI Automation snapshot failed"`, `"poll:"`).
2. Skip the rest unless `mode == hidden` and logged in.
3. `current_channel` from the window title. Unread map = unread strip (§3.5) ∪ `unread,` DM-list
   flags (count 1). Published as `status.unread`.
4. **Open DM:** `_collect(ui, cur, parse_messages(root), unread_hint=0)`.
5. **Unread DMs of watched friends** (names/usernames in `settings.modules.discord.friends`, or all with
   `bridge_watch_all`): `open_dm`, sleep 0.4 s, `_collect(…, unread_hint=n)`, extend
   `_active_until`. **Unwatched DMs are never opened** (opening marks them read for the account).
6. **Park:** if a DM is open and `now > _active_until` → `go_home()` (Friends). `_active_until` is
   extended by `bridge_park_after_s` (120 s) on every read/send/new message.

`_collect` (de-dup by **snowflake ids**, per `norm(display)` key in `_seen`):
* first look at a DM with `unread_hint == 0`: only set the baseline (max id) — no history replay;
* first look with `unread_hint > 0`: the last `min(hint, 10)` messages from "them" are new;
* later: every "them" message with id > baseline is new.
New ones → `_resolve_media(ids=fresh)` (§6) → `_dispatch` (marks DM activity; schedules
`cb(friend, payload)` with `asyncio.run_coroutine_threadsafe` on `hub.loop`). `friend` is the name
from `settings.modules.discord.friends` if it matches the display name, else the display name.

---

## 2. Launching the chosen build on the hidden desktop

### 2.1 The desktop
`HiddenDesktop("ConnorDiscord")`: `win32service.OpenDesktop(name, 0, False, GENERIC_ALL=0x10000000)`,
falling back to `CreateDesktop(name, 0, GENERIC_ALL, None)` — in **WinSta0** (same window station
⇒ same clipboard and same UIA access). Windows on a non-input desktop are never displayed and never
receive the user's keyboard/mouse; that desktop has its **own foreground/active window**, so
`SetForegroundWindow` there cannot affect the user (§4). Enumerate with
`EnumDesktopWindows(handle, WNDENUMPROC, 0)`. The handle is kept open for the bridge's lifetime.

### 2.2 Which exe, which flags
* **Do not use `Update.exe --processStart Discord.exe`** — when started on a non-default desktop it
  silently does nothing. Launch the build's newest `%LOCALAPPDATA%\<folder>\app-<x.y.z>\<exe>` directly
  (`winapi.BUILDS`: `Discord`/`Discord.exe`, `DiscordPTB`/`DiscordPTB.exe`,
  `DiscordCanary`/`DiscordCanary.exe`; `latest_app_exe(build)`: max by numeric version tuple among
  `app-*` dirs that contain the exe; Squirrel keeps old builds around).
* `CreateProcess(None, cmdline, …, CREATE_NEW_PROCESS_GROUP, cwd=exe.parent,
  STARTUPINFO.lpDesktop="WinSta0\\ConnorDiscord")` (`"WinSta0\\Default"` for show mode).
* Flags: **`--force-renderer-accessibility`** (mandatory; without it Chromium exposes an empty/near
  empty UIA tree) + `settings.modules.discord.bridge_extra_flags` (e.g. `--disable-renderer-backgrounding`
  if updates/rendering ever stall; not needed so far). Discord keeps each build's profile/session
  in its own `%APPDATA%\discord`, `\discordptb` or `\discordcanary`, which persists across hide/show.
  The bridge never reads or passes that folder.

### 2.3 Attach vs relaunch (`_ensure_client_hidden`)
First `_refuse_own_client` (§2.4): `OwnClientOpen`, nothing closed or launched. Then any client of
*another* build on our desktop is closed: only the bridge starts clients there, so it's left over from
before a switch (`bridge_keep_running`, or `stop {close_client:false}`). If the build's main process
exists: reuse it only if its cmdline contains all base flags **and** its main window is on our desktop.
Otherwise, with `takeover=True` (default) kill it and wait 1 s; with `takeover=False` raise
`"<label> is already running outside the bridge"`. A build is single-instance, so a client started by
the user/updater blocks ours.

### 2.4 Which build, and telling the user's client from ours
`self._build` is the build this bridge runs, read from `settings.modules.discord.bridge_build`
(`_chosen_build`). `_follow_setting` takes up a new value only in mode `stopped`/`error`, because what's
running is what later closes have to close, and forgets what's known about the old client. Paths:
* `is_build_exe(path, build)`: lowercase path, must end in `\<folder>\app-<digits.dots>\<exe>`. Nothing
  else in the path counts, so a Windows user name containing "canary" changes nothing, and
  `DiscordCanary\app-*\Discord.exe` is nobody's.
* `build_processes(build)`: `psutil` processes named that exe whose exe passes `is_build_exe`.
* Main process (`main_process`) = the one without `--type=` in its args.
* `kill_build(build)`: kills **only** those processes, `wait_procs(timeout=5)`.
* Main window: `find_main_window(hwnds, build)` — class `Chrome_WidgetWin_1`, exe passes
  `is_build_exe`, visible, title not containing "updater"; prefer title `"Discord"` or `"… - Discord"`,
  with ` PTB` or ` Canary` allowed after it. `LiveBackend.window()` caches the hwnd and re-validates
  (class + exe) each time, re-enumerating our desktop (or all top-level windows in show mode) when it's gone.
* Titles elsewhere (`title_channel`, `title_matches`) allow the same endings. **Unverified:** what PTB and
  Canary really put in their titles. The tolerant match is a precaution, not an observation.

**The guard** (`_is_users_client(p)`). A running main process of the build is the user's own, unless one
of these says it's the bridge's:
1. its cmdline has the base flags, which only the bridge starts it with;
2. it has a window on the hidden desktop (`has_window`, shown or not): Discord's updater restarting it there loses the flag but not the desktop;
3. `_shown`: the bridge put it on screen itself this session. A first login often updates, and Discord comes back on the user's desktop with a new pid and no flag.

When in doubt it's the user's, because being wrong that way only costs a message. A client with no window anywhere and no flag counts as theirs.

`takeover` doesn't override it. `start_bridge`, `show`, `hide`, `stop_bridge`, `stop` and `_kill_client` all go through it. Before this setting, `takeover=True`, the default everywhere, closed any Stable, and the error state counted as ours to close, so turning the setting off would have closed the user's client. `_kill_client` now checks too, so every way out of the error leaves it running.

* Refusal: `mode = error`, `last_error` and `status.own_client` = `"<label> is open as your own client: pick another build for the background client"`, no worker.
* While running (`_maybe_relaunch`): stricter, the process must also have a window on the user's desktop (`default_desktop_windows`, because `EnumWindows` on the worker only lists the hidden one). Discord restarting itself has no window for a moment, and calling that the user's would stop a healthy bridge.
* No retry: closing your own client doesn't start the background one by itself, because a hidden copy would swallow you reopening it. The next send or the checkbox does.

**Known false positive: autostart.** Discord can add itself to Windows startup, and a copy started that way looks exactly like the user's own client. The owner's install has no such entry (read 2026-11-08). Anyone else's dedicated build may, and needs its *Open Discord* setting turned off; the bridge doesn't change Discord's settings or the registry.

**Switching** (`_switch_build`, settings hook). Back to the same build or already there: nothing. Otherwise cancel a running favorites read (it writes to the old build's files), `stop_bridge()` closes the old client, `_follow_setting()`, and with `bridge == "background"` `start_bridge()`, because polling for DMs is why that setting exists; with it off the next send starts it, as for any start. Each build has its own `discord_favorite_gifs_<build>.json`, `.partial.json` and `discord_groups_<build>.json`; Stable keeps the plain names.

### 2.5 Login detection
Logged in ⇔ the account panel exists: button with class token `accountPopoutButton*` (fallback name
`"Manage profile and status"`). Display name / username = its texts or its siblings' texts
(`[display]`, `[username, status]`). Logged out: title `"Discord"` and a login form. Log in via
`discord_bridge.show` (QR/password by the user — Connor never handles credentials), then `hide`.

---

## 3. Reading the UI (UIA)

### 3.1 Snapshots
* `LiveTree.snapshot(hwnd)` = `IUIAutomation.ElementFromHandle(hwnd)` +
  **one** `BuildUpdatedCache(cacheRequest)` with `TreeScope_Subtree`, `TreeFilter =
  RawViewCondition`, cached properties: `Name, ControlType, AutomationId, ClassName,
  ValueValue (30045), LegacyIAccessibleValue (30093)`. One cross-process call; then
  `GetCachedChildren()` recursion builds a plain `Node` tree (cap 20 000 nodes).
  **Cost ≈ 50 ms for ~700–1300 nodes** (the two Value properties add no measurable cost).
* `Node(role, name, aid, cls, children, parent, val)`. `role` from control type:
  `50000 button, 50002 checkbox, 50003 combobox, 50004 edit, 50005 link, 50006 image, 50007
  listitem, 50008 list, 50009 menu, 50010 menubar, 50011 menuitem, 50018 tab, 50019 tabitem, 50020
  text, 50023 tree, 50024 treeitem, 50025 custom, 50026 group, 50027 thumb, 50030 document, 50032
  window, 50033 pane, 50034 header, 50036 table`, else `"other"`.
* **`val`** (cached Value, else LegacyIAccessible value) is read only for roles
  `link, image, group, custom, other, button, listitem`. **Chromium puts a link's href there**
  (verified: DM links → `https://discord.com/channels/@me/<channelId>`). **Gotcha:** for elements
  without the pattern, `GetCachedPropertyValue` returns UIA's *"not supported" sentinel* (a COM
  object), not `""` — always check `isinstance(v, str)`.
* Live actions on `LiveNode` (the element is kept): `invoke()` = InvokePattern.Invoke, else
  LegacyIAccessible.DoDefaultAction, else SelectionItem.Select; `value()` = live ValuePattern;
  `has_focus()`; `rect()` = `CurrentBoundingRectangle` (screen coords; None if empty);
  `scroll_down()` = ScrollPattern `Scroll(NoAmount=2, LargeIncrement=3)`; `scroll_into_view()` =
  ScrollItemPattern; `scroll_info()` = `(VerticalScrollPercent, VerticalViewSize)` if vertically
  scrollable; `set_scroll(pct)` = `SetScrollPercent(-1 /*NoScroll*/, pct)`; `resnapshot()` = cached
  rebuild of just this element's subtree (~2–5 ms for a 40-node panel, vs ~80 ms full).
* Helpers: `walk()` (DFS, document order), `find`, `find_all`, `by_aid`, `texts()` (text nodes +
  named childless images, i.e. emoji alt like `:dino_nugget:`), `has_cls(prefix)` (any class token
  starts with prefix — **Discord's CSS-module classes are `name_hash` / `name__hash`, so always
  match by prefix**, never the hash).
* All UIA calls must happen on the worker thread (STA).

### 3.2 Selectors (English UI; class fragments are prefixes)

| What | Selector |
|---|---|
| Window title | `"@<display> - Discord"` in a DM, `"Friends - Discord"` on Friends, `"Discord"` logged out / loading |
| Account panel | button cls `accountPopoutButton*` (name "Manage profile and status") |
| DM list entry | listitem with class token `dm_*` → link `"[unread, ]<display> (direct message)[, Pinned][, <status>]"` (group DMs: `(group message)`) + image `"<username>, <status>"` |
| Unread strip | aid `guild-list-unread-dms` → texts `"<display> , <n> unread message(s)"` |
| Friends/home link | link named `Friends` or `Friends <n>` |
| Message list | list cls `scrollerInner*` (name `"Messages in <display>"`) |
| Message item | listitem aid `chat-messages-<channelId>-<messageId>` (direct children of the list) |
| Author | aid `message-username-<id>` (only on the first message of a group) |
| Content | aid `message-content-<id>` (texts, emoji images, links; trailing `"(edited)"` dropped) |
| Accessories | aid `message-accessories-<id>` (attachments, embeds, stickers, reactions) |
| Composer | edit cls `slateTextArea*`, name `"Message @<display>"`; value `"\ufeff\n"` when empty |
| Message menu | posted right click on the message's text → menu aid `message` → menuitem aid `message-reply`; `message-devmode-copy-id-<id>` with developer mode |
| Reply bar | in `channelTextArea*`: button `"Replying to <display>"`, button `"Cancel reply"` (cls `closeButton*`), group aid `channel-reply-bar-a11y-description`. The composer keeps its name and focus |
| Sent reply | group aid `message-reply-context-<id>` (cls `repliedMessage*`) with `message-content-<replied id>` (cls `repliedTextContent*`) in it |
| Chat scroller | the ancestor of the list with a class named exactly `scroller`; the list's own `scrollerInner*` is as tall as the whole chat and has no ScrollPattern |
| Composer form | cls `channelTextArea*`; button row cls `buttons_*`; `+` = cls `attachButton*` ("More message options") |
| Composer buttons (narrow window) | `"Send a gift"`, `"Add Emoji"` (cls `emojiButton*`), `"Apps"`; on wider windows also a GIF button (and sticker) |
| Pending uploads | buttons `"Remove Attachment"` in the form; area cls `channelAttachmentArea*` / `uploadArea*` |
| Quick switcher | button `"Find or start a conversation"` → combobox cls `input_*` → listitems aid `quick-switcher-…`, names `"<display>, User, <username>"` / `"<name>, Server"` |
| Jump to bottom | button/link starting `"Jump To Present"` / `"Jump to bottom"` |
| Expression picker | tab aids `gif-picker-tab`, `emoji-picker-tab`, `sticker-picker-tab`; panels `*-picker-tab-panel`; container cls `positionContainer*`/`contentWrapper*` |
| GIF panel | aid `gif-picker-tab-panel` (role pane, name "GIFs"); search edit `"Search Klipy"` (provider is **Klipy**, formerly Tenor) |
| GIF categories | buttons cls `result_*` named `"Favorites"`, `"Trending GIFs"`, `"hello"`, … each > `categoryFade*` > `categoryText*` > text |
| GIF favorites view | `Back` button (cls `backButton*`) + text `"Favorites"` + edit `"Search Favorites"`; items = buttons cls `result_*` named **`<slug>`** with child button `"Remove from Favorites"` cls `favButton*` + group cls `gif_*` (`"Unable to play media."`) |
| GIF grid scroller | cls `scroller*` (e.g. `results__… scrollerBase__…`) inside the panel |
| Media (from DOM knowledge) | image: group `imageWrapper*` > button `"Image"` (cls `clickableWrapper*`) > image (alt/description or "Image"); the `originalLink` anchor is usually aria-hidden; gifv: video group cls `embedVideo*`, `"Add to Favorites"` button; file: link cls `fileNameLink*` (name = filename, href = CDN); sticker: image cls `sticker*` |

### 3.3 Finding / opening a DM (`open_dm(friend)`)
1. `match_friend(dm_entries(root), friend)`: normalise (`norm` = NFKC + casefold, every run of
   non-letters/digits (Unicode-aware, `[\W_]+`) → one space, strip; leading `@` removed — so `LULU`,
   `lulu` and `LuLu ♥` are the same key and names like `ғᴀᴄᴇʟᴇss_ØNE.EXE` keep their letters);
   **exact** match on display name or username among **1:1 DMs only**,
   else best `difflib` ratio **≥ 0.9** (0.875 is refused — e.g. `tomfoz` vs `tomfox`).
2. If found: already open (title) → done; else Invoke the DM link and wait ≤ 4 s for
   `title == "@<display> - Discord"`.
3. If the title already shows the friend → done.
4. **Quick-switcher fallback** (`_open_via_switcher`, for DMs scrolled out of the virtualized list):
   refuse `#channels`; Invoke `"Find or start a conversation"`, sleep 0.6 s, find the combobox, post
   the query **`@<name>`** (the `@` restricts results to users — without it a name with spaces matched
   a *server*), 0.05 s per char, wait 0.9 s; pick only options whose comma-split label has `"User"` as
   2nd part and whose display or username matches; **numeric user IDs** (15–21 digits) are accepted
   when exactly one User result exists. **Invoke the option — never Enter.** Verify the opened view
   is that user's DM (title `@…`, == display or `title_matches`) within 4 s, else Escape and fail
   (`"quick switcher result didn't open the friend's DM"`; also covers results that redirect elsewhere).

### 3.4 Parsing messages (`parse_messages(root, me)`)
* Only direct listitem children of the message list with aid `chat-messages-*`; id = last
  `-` segment. Dividers (thumb "November 1, 2026") ignored.
* **Author grouping:** Discord shows the username only on the first message of a group. Carry
  the last seen author forward; if the *first visible* item is a continuation, take the author from
  any descendant name containing `" , "` (`"Author , text , time"` aria label) → part before `" , "`.
* `author = "me"` iff the name (lowercased) is the account's display name or username
  (`Account.names()`), else `"them"`.
* `ts = ((id >> 22) + 1420070400000) / 1000` (Discord epoch) — e.g. `1566542236383059969` →
  `1793563174.101`.
* Text = concatenated `texts()` of the content node (emoji appear as their alt `:name:`), whitespace
  collapsed, trailing `(edited)` dropped. Items with no text, no attachments and empty accessories
  (calls, pins, system lines) are skipped.
* **Attachments** (`message_media`): URLs in the text that are media-like (GIF hosts tenor/giphy/
  gfycat/klipy, image/video extensions) + accessory walk: links (url = `val` or URL-looking name,
  label = name or inner image alt), images (non-emoji, named), video groups (cls contains
  `video`/`gifv` without inner link/image). Skipped subtrees: class prefixes `reaction`,
  `threadSuggestion`, `repliedMessage`, `hoverBar`, `buttonContainer`, buttons with "reaction" in
  the name. **Kind** (`media_kind`): sticker (cls/label) → strong: GIF host/`.gif` → gif, video
  ext → video, image ext → image → weak: `gif` in class/label or a "GIF" badge anywhere in the
  accessories → gif; `video` → video; role image/label "Image" → image; Discord CDN
  `/attachments/` → file; link with extension → file; else embed. Merge: dedupe by URL (keep the
  more specific kind/name), drop URL-less generic items when a URL'd one exists. **Discord hides
  the URL text of a GIF-only message** — the GIF shows up only as an embed.
* Plain web links in text are *not* attachments.

### 3.5 Unread detection
Unread strip (aid `guild-list-unread-dms`, regex `^(?P<name>.+?) , (?P<n>[\d,]+) unread messages?$`)
+ `unread, ` prefix on DM-list links. Opening a DM marks it read **for the whole account** (Canary
and phone too) — hence watch-list-only opening and parking on Friends.

---

## 4. Input without focus (the core trick)

### 4.1 Why the obvious things fail
* `SendInput`/`keybd_event`/`mouse_event` only reach the **input desktop** — useless on a hidden
  desktop, and they would hit the user's game.
* UIA `ValuePattern.SetValue` on Discord's Slate editor doesn't produce real input events (Slate
  ignores/clobbers it). UIA `SetFocus` alone doesn't route posted keys into the page.
* Posted key messages don't update the target thread's **key-state table**, so modifiers (Ctrl,
  Shift) are invisible to Chromium (`GetKeyState`).
* Discord **popouts** (expression picker, menus) ignore or immediately close on clicks/invokes while
  the window isn't the *active* window (verified: bare UIA Invoke on "Add Emoji" did nothing).

### 4.2 The recipe
1. **Activate on the hidden desktop:** `SetForegroundWindow(hwnd)` **called from the worker thread
   (attached to the hidden desktop)**. It makes Discord the active window *of that desktop* and can
   never become the user's foreground (non-input desktop).
2. **Focus the composer:** posted `WM_LBUTTONDOWN (0x0201, MK_LBUTTON)` + 40 ms + `WM_LBUTTONUP
   (0x0202)` at the element's centre (`ScreenToClient` of the UIA rect, `lParam = (y<<16)|x`). The
   real cursor doesn't move. `focus_compose`: up to 3 tries of activate → 0.2 s → click → 0.3 s
   until `HasKeyboardFocus`.
3. **Type:** one `WM_CHAR (0x0102)` per **UTF-16 code unit** (`lParam=1`; Chromium joins surrogate
   pairs, so emoji work). Slate treats it as real typing.
4. **Keys:** `WM_KEYDOWN (0x0100)` / `WM_KEYUP (0x0101)` with `lParam = 1 | scancode<<16 |
   extended<<24 [| 3<<30 for up]`, scancode via `MapVirtualKeyW(vk, 0)`; extended flag for
   `VK_END 0x23`, `VK_DELETE 0x2E`. Used: `VK_RETURN 0x0D` (send), `VK_ESCAPE 0x1B` (close
   popups/autocomplete/viewer/picker), `VK_BACK 0x08` + `VK_END` (clear drafts).
5. **Ctrl+V** (`post_ctrl_combo`): `AttachThreadInput(worker_tid, discord_ui_tid, TRUE)` (both on
   the same desktop) → `GetKeyboardState` → set `VK_CONTROL (0x11)` and `VK_LCONTROL (0xA2)` to
   `0x80` → `SetKeyboardState` → post `KEYDOWN Ctrl, KEYDOWN V, KEYUP V` → hold **0.35 s** while
   Discord processes them → post `KEYUP Ctrl` → restore the old key state → detach.
6. **Mouse wheel** (`post_wheel`, `WM_MOUSEWHEEL 0x020A`, delta in high word of wParam, screen
   coords in lParam) exists but **did not scroll Discord's GIF grid live** (§5.3).

### 4.3 Typing details
* `prepare_text`: single line — newlines (with surrounding spaces/tabs) → one space; runs of
  spaces/tabs collapsed. (A posted Enter would send early and Shift+Enter can't be posted reliably.)
* Refused: empty, > 2000 chars (`MAX_LEN`), starting with `/` (slash command).
* Speed: `cps = max(bridge_typing_cps (14), len/20)` → never longer than ~20 s; per-char delay
  `max(5 ms, gauss(1/cps, 0.3/cps))`. Every 40 chars re-check the title (`"channel changed while
  typing"`). After typing, wait ≤ 2 s until the composer value `texts_match`es (alnum-normalised
  equality/containment or ratio ≥ 0.8; composer values contain `\ufeff`/`\u200b`, stripped).
* Friends see **"<you> is typing…"** — it is real typing.
* If the text contains `:`, `@` or `#`, post **Escape** before Enter (closes emoji/mention/channel
  autocomplete which would otherwise swallow Enter), then 0.2 s.
* Drafts: `clear_compose` = focus → `VK_END` → `len(value)+2` × `VK_BACK` (10 ms apart), 2 attempts.
  Existing drafts are cleared before typing; failures clear the draft again.
* **Safety:** `_compose(display)` returns the composer only if its name normalises to
  `"Message @<display>"` (else logged once + refused). Before Enter: the composer still belongs to
  the DM and the title still shows it.
* **`ready_dm(friend)`** (used by every send): `open_dm` → wait ≤ 6 s (0.3 s steps) for
  `_compose(display)` → if it never appears: go to Friends, open the DM again, wait ≤ 6 s → else
  fail `"compose box not found / doesn't belong to the DM (re-opened once)"` before anything was
  typed or attached. Live cause (11:15 / 13:09, LuLu): after parking on Friends, invoking the DM
  link switches the **window title immediately but the chat and composer render later** (longer for a
  big DM); the old code checked the composer once right after `open_dm` and failed, while a retry a
  minute later worked.

---

## 5. Sending

### 5.0 Pacing / limits (`_paced_send`, shared by all sends)
* Must be `_usable()`; marks DM activity.
* Hourly cap `settings.modules.discord.bridge_max_sends_per_hour` — **default 0 = unlimited**; when set and
  reached: `False`, `last_error = "bridge hourly send limit reached (N/h, …; 0 = unlimited)"`.
  `sends_last_hour` counts successful (incl. unconfirmed) sends in a rolling hour.
* **≥ 4 s between sends** (asyncio sleep before submitting).
* Sets `last_send_status` (starts `"failed"`), extends `_active_until`, records errors as
  `"<what> to '<friend>': <reason>"` (or `"… sent but unconfirmed (…)"`).

### 5.1 Text (`DiscordUI.send`) and the confirmed/unconfirmed/failed rule
Open DM → snapshot ids (`before`) → type → (Escape if `[:@#]`) → re-check DM/composer/focus →
Enter → wait ≤ 8 s (step 0.4) for: composer empty **and** a new own message (`id ∉ before`,
`author == me`, `message_matches` — text match, or for a bare URL: matching attachment URL, or any
URL-less media because Discord hides GIF URL text).
* seen → **confirmed** (True)
* composer still has text → Enter didn't send → clear draft → **failed** (False,
  `"Enter didn't send; draft cleared"`)
* composer empty but not seen → `_scroll_chat_to_bottom()` and wait another 8 s → seen =
  confirmed, else **unconfirmed** (**True**, warning logged, `last_error = "message left the box
  but wasn't seen in the chat"`).
Why: the message list is **virtualized** — if the chat sits scrolled up (e.g. after cropping an
older image, §6), new messages render below the viewport and are not in the UIA tree. Returning
False there made callers retry → duplicates.
`_scroll_chat_to_bottom`: Invoke a "Jump To Present"/"Jump to bottom" button if present, else walk
up from the message list to the scroller and `SetScrollPercent(100)` if < 99.5 %.

A GIF can also be sent as text: `send(friend, url)` (Tenor/Giphy/Klipy URL) — verification handles
the hidden URL text.

### 5.2 Images (`send_image(friend, path, caption="")`)
Validation: file exists; extension in `.png .jpg .jpeg .gif .webp .bmp`; ≤ **10 MB** (Discord free
limit); caption prepared like text, not starting with `/`, ≤ 2000.
1. Open DM, composer must belong to it; `before` ids; **remove any pending upload** left in the
   composer (`_discard_uploads`: press "Remove Attachment" up to 6×, activate + Invoke / click);
   clear any text draft.
2. **Attach — (a) paste:** `focus_compose` → `LiveBackend.paste_image`: inside
   `_win.clipboard_image(path)` (snapshot the user's clipboard → set **CF_DIB (8)** = 24-bit BMP
   without its 14-byte file header, alpha flattened on white, **+ registered "PNG"** (keeps alpha;
   Chromium prefers it) **+ "ExcludeClipboardContentFromMonitorProcessing"** (keeps it out of Win+V
   history) → **always restore** the previous clipboard on exit, even on exceptions; holds the
   clipboard lock) → `post_ctrl_combo(hwnd, 'V')` → wait ≤ 4 s (0.2 s steps) for a pending upload.
   Clipboard snapshot skips GDI-handle formats (BITMAP, METAFILEPICT, PALETTE, ENHMETAFILE, DSP*)
   which Windows re-synthesizes; cap 64 MB.
   **(b) fallback — native upload dialog:** Escape a leftover menu; press `+` (activate + Invoke,
   else posted click) and wait ≤ 2 s for a menu item starting `"Upload a File"`; Invoke it (else
   click its rect). Some versions open the dialog straight from `+` (then wait 3 s for it). The
   common file dialog opens **on the hidden desktop**: find a visible `#32770` owned by Discord's pid
   with dialog item **1148** (filename ComboBoxEx32 → ComboBox → Edit) within 6 s (0.25 s steps), wait
   0.4 s, `SendMessageTimeout(edit, WM_SETTEXT, path, SMTO_ABORTIFHUNG, 3000 ms)`, then
   `PostMessage(dlg, WM_COMMAND, IDOK=1, hwnd(item 1))`; success when the dialog closes (≤ +4 s), then
   wait ≤ 8 s for the pending upload. Cancel on failure: `WM_COMMAND IDCANCEL=2`.
3. Require **exactly one** pending upload; re-check DM; type caption (Escape if `[:@#]`); ensure
   focus; Enter.
4. **Verify** (`_verify_upload`, window = `min(30, 8 + size_MB)` s, poll 0.5 s, scroll to bottom
   every 3 s): **confirmed** = composer has no pending upload and a new own message (any) is in
   the chat; an "uploading" item (class contains `uploadprogress`/`progressbar`/`uploading`/
   `progresscontainer`, or a text equal to the filename, in the chat area) extends the wait up to
   30 s from Enter; at the end **failed** if the attachment is still pending (Enter didn't send) else
   **unconfirmed** (True).
5. On any failure before it left the composer: cancel a dialog, **discard pending uploads** (so a
   later text message can never carry the image), clear the draft; write
   `data/logs/discord_send_image_debug.txt` + `.png`.
(There is no main-client counterpart any more — see §1.3.)

### 5.3 Favorite GIFs — reading (`favorite_gifs`)
**What UIA gives:** only the **slug** (button name, e.g. `hop-on-vrchat-vrchat`, `GIF 5`,
`GvsXaYhWQAAsFvx`). No href/src/description anywhere ⇒ entries are `{slug, title, url: None, pct}`
and GIFs are sent by *clicking* them (§5.4). `title` = `slug_title`: single-token slugs kept as-is;
else dashes/underscores → spaces, trailing tenor `gif-<digits>` / long id token / `gif` dropped,
lowercased (`cat-dance-gif-123` → `cat dance`, `ezgif-7-7f6c6d17b9` → `ezgif 7`).

**Opening the picker** (needs a composer ⇒ a DM): if no DM is open, open the first 1:1 DM **without
unread messages** (never marks anything new read) and go back to Friends afterwards.
* `_open_gif_picker`: if the composer has a GIF button (labels `"Open GIF picker"`, `"GIF"`,
  `"GIFs"`, `"Select GIF"`, …, or cls `gifButton*`/`gifPickerButton*`) press it; **in the narrow
  hidden window there is none** — press `"Add Emoji"` (cls `emojiButton*`) to open the expression
  picker, then Invoke the GIFs tab (aid `gif-picker-tab`; tries the node, its inner buttons, then up
  to 3 ancestors, 3 s each). Every press = **activate first**, Invoke, wait, else posted click
  (`_press`).
* `_open_favorites` — **state machine** on `gif_view_state(panel)`, ≤ 10 s:
  `loading` (panel present, tiles not rendered yet — **the panel renders the search box first and
  the tiles ~0.5 s later**; looking for the tile immediately caused "no 'Favorites' category") →
  wait 0.3 s; `categories` (Favorites tile present) → Invoke the tile (up to 3 tries, 2.5 s each,
  tile → inner buttons → 4 ancestors); `other` (Back button + another header: Trending, a category,
  search results) → Back (≤ 3); `favorites` (edit "Search Favorites", or Back + "Favorites" header, or
  favButtons without category tiles) → settle 0.5 s → done; `closed` → reopen.
* **The picker reopens in its last view/scroll position** ⇒ always position explicitly (also to
  0 %).
* **Closing:** Escape inside Favorites only goes **Back** to the category grid; so post up to 3
  Escapes (activate before each, 1 s waits), then toggle the button.

**Scanning the grid** (`_scan_favorites`): the grid is **virtualized** and huge (live: thousands of
favorites; viewport ≈ **0.1 %** of the content). Per step: re-snapshot only the panel
(`resnapshot`), parse visible items, record each new item's current scroll % as `pct`, then scroll:
* step = put the **lowest rendered item's top** at the viewport top (rendered overscan ⇒ no gaps),
  clamped to **0.8–3 viewports**; without geometry 0.8 viewport;
* scroll with `SetScrollPercent(target)` — **live it takes ~2.0 s per call** (steps exactly 2.0 s
  apart; other UIA clients unaffected — looks like a UIA provider timeout). `ScrollPattern.Scroll
  (LargeIncrement)` moves *less* than a viewport and was ~1.5 s/step. If a call takes > 1 s the
  scanner tries a posted `WM_MOUSEWHEEL` (delta = −px/100×120) — **live the wheel didn't move the
  grid**, so it automatically reverts (tried once per worker);
* end when `pct ≥ 99.95`, or the position is stuck for 3 steps; fallback without percentages:
  LargeIncrement / ScrollIntoView of the last item until 3 idle steps;
* `budget_s` → returns a **resume %**.
Throughput live ≈ 0.08 % per ~2 s ⇒ a full read of a few thousand favorites takes **hours**.

**Chunked, resumable reading** (`_refresh_favorites`, under `_gif_lock`):
* chunks of `FAV_CHUNK_S = 45 s` (`_call` timeout chunk + 90 s); between chunks the picker is closed
  and the client returns to Friends, so **polls/sends run in between**; reopening costs ~8 s/chunk;
* after every chunk the merged entries + resume % go to
  `data/cache/discord_favorite_gifs.partial.json` (`{started, updated, pct, gifs}`); a restart or
  failure resumes there (partials older than 2 days are dropped);
* a failed chunk is retried once (1 s pause); a second failure stops, keeps the partial, writes
  `data/logs/discord_gif_picker_debug.txt` + `.png`, sets `last_error "favorite_gifs: … (partial: N
  read, resumes at P %)"`;
* completion → `data/cache/discord_favorite_gifs.json` (`{ts, gifs}` sorted by `pct`), partial
  deleted, log `"read N favorite GIFs in S s"`; empty results are never cached.
**Cache policy:** `favorite_gifs()` returns the cache (or the partial) immediately; `refresh=True`
waits for a full read. Cache is "fresh" for **7 days**; a background re-read runs **at most daily**
(failed attempts count), an **unfinished** read is resumed every **30 min**, and only when there was
**no DM activity for 10 min** (incoming DM, read or send); a maintenance ticker checks every 5 min.
`status.favorite_gifs = {refreshing, progress_pct, read, seconds}`.

### 5.4 Favorite GIFs — sending (`send_favorite_gif(friend, slug)`)
* Service resolves `slug` against the cache/partial: exact slug or title (case-insensitive), else
  best fuzzy (`difflib` on `norm`) ≥ 0.8 → exact slug + recorded `pct`.
* Client: open the friend's DM (same safety), open Favorites; with a hint jump to `pct − 0.5` and
  walk ≤ 12 s; else (or if not found) walk from the top ≤ 150 s; fuzzy ≥ 0.8 over seen items → reopen
  and walk to it from its `pct`. Re-check DM + composer. **Activate** + Invoke the slug button —
  **Discord sends a picked GIF immediately and closes the picker.**
* Verify ≤ 10 s: new own message **or picker closed** ⇒ it went out → then confirm (scroll to
  bottom, look for the message) → **confirmed** or **unconfirmed** (True either way). If nothing
  happened (picker still open, item still shown, no message) → **one** posted-click retry → else
  `failed` (`"… nothing was sent (picker still open)"`). Never retries after the picker closed.

---

## 6. Incoming media → URL or pixels

Problem: uploaded images/GIFs reach the parser without a usable URL (the original anchor is
aria-hidden; `<img>/<video>` `src` is never exposed via UIA). The persona needs pixels.

`resolve_media(msgs, max_items=3, budget_s=10, ids=None, include_me=False)` (worker thread), called
by `recent_messages()` (all) and before dispatching new messages (`ids` = the fresh ones):
* Targets: newest ≤ 3 messages **from the friend since the account's last message** with
  image/gif/video/sticker attachments lacking `url` and `path` (`include_me` for diagnostics).
* Re-locate the message listitem, re-parse with `keep_nodes=True` (attachment index ↔ UIA node).
1. **`url` via the media viewer** (not for stickers): ScrollIntoView, press the nearest button
   ancestor (≤ 3 hops; activate + Invoke, else posted click), wait ≤ 2.5 s for a viewer (class
   contains `mediaviewer`/`zoomlightbox`/`imagemodal`/`carouselmodal`/`lightbox`/`mediamodal`, or the
   modal/layer/backdrop around a link/button named `Open in Browser`/`Open original`/`Original`/`Open
   in new tab`/`Download`). URL = that link's `val`, else any link/image `val` on a Discord media host
   (`cdn.discordapp.com`, `media.discordapp.net`, `images-ext-1/2.discordapp.net`); retried once after
   0.5 s. Always close with up to 3 activate+Escape.
2. **`path` via crop** (fallback): ScrollIntoView, 0.3 s, then `LiveBackend.capture`:
   `RedrawWindow(RDW_INVALIDATE 0x1 | RDW_UPDATENOW 0x100 | RDW_ALLCHILDREN 0x80 | RDW_FRAME 0x400)`
   + 0.25 s → **1 px size nudge** (`SetWindowPos(w+1)` 0.12 s, back, `SWP_NOMOVE|SWP_NOZORDER|
   SWP_NOACTIVATE`, 0.35 s) → capture A → repaint 0.2 s → capture B → equal (`ImageChops.difference
   (A,B).getbbox() is None`) ⇒ B, else 0.5 s → C. **Why:** PrintWindow on a non-input desktop can
   return a **stale frame** (seen: title said the DM, the capture showed Friends). Crop = element's
   `BoundingRectangle` minus the window's top-left, clamped; reject < 12 px or near-uniform (24×24
   grayscale range < 12 — loading placeholders, "Unable to play media"). Saved as
   **`data/cache/incoming_media/<msgid>_<i>.png`**.
* Results **and failures** are cached per `"<msgid>:<i>"` (polls never retry); crops on disk are
  reused after a restart. Side effect: cropping scrolls the chat up (one reason for the scroll-to-
  bottom logic in §5).
* Verified live: crops of sent images were pixel-perfect.

---

## 7. Screenshots & diagnostics
* `winapi.capture_window(hwnd, out)` / `capture_image(hwnd)`: `GetWindowDC` → compatible DC/bitmap →
  **`PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT = 2)`** → PIL `BGRX` → PNG. Read-only, any thread,
  works across desktops (no SetThreadDesktop needed). `bridge.screenshot()` → `data/shots/bridge.png`;
  hub `discord_bridge.screenshot` adds `url = core.file_url(path)` and the window title. Dev script:
  `scripts/bridge_screenshot.py`. Captures are disabled when the bridge runs with fake backends (tests
  must never touch real desktops — `HiddenDesktop.open()` can *create* a desktop).
* Failure dumps (UIA subtree via `debug_tree`: role, name, aid, cls, val + a screenshot next to it):
  `data/logs/discord_gif_picker_debug.txt/.png`, `discord_send_image_debug.txt/.png`,
  `discord_media_debug.txt/.png` (written by `discord_bridge.read`).
* Read-only inspection from *another* process is possible: attach a thread to `ConnorDiscord`
  (`SetThreadDesktop`), then UIA/PrintWindow on the Stable hwnd. `GetForegroundWindow` from another
  desktop returns 0 (can't tell the hidden desktop's active window that way).
* Logs: `connor.modules.discord.bridge.*` in `data/logs/connor.log` (sent/unconfirmed lines, relaunches,
  favorites progress, "SetScrollPercent took 2.0 s; switching to posted wheel", …).

---

## 8. Settings, files, constants

`settings.modules.discord` (`core/connor/modules/discord/settings.py`): `bridge` (`"background"` autostart | `"desktop"` |
`"off"`), `bridge_build` (`"stable"` default | `"ptb"` | `"canary"`, §2.4), `friends` [{name, user_id, auto_reply, notes, aliases}] (watch list), `bridge_poll_s` 2.5,
`bridge_watch_all` false, `bridge_typing_cps` 14, `bridge_park_after_s` 120, `bridge_keep_running`
false, `bridge_extra_flags` [], `bridge_max_sends_per_hour` **0 = unlimited** (Advanced tab, Discord persona, Sends per hour; an
auto-saved old default of 30 is reset to 0 once on load, §9).

Files: the build's `%LOCALAPPDATA%\<folder>\app-*\<exe>`, profile `%APPDATA%\<folder, lowercase>` (§2.4);
`data/cache/discord_favorite_gifs[_<build>].json`, `…partial.json`, `data/cache/discord_groups[_<build>].json`, `data/cache/incoming_media/`,
`data/shots/bridge.png`, `data/logs/discord_*_debug.{txt,png}`.

Service constants: `READY_TIMEOUT_S 90`, `MAX_RELAUNCHES 3 / 600 s`, `GIF_CACHE_TTL_S 7 d`,
`FAV_REFRESH_EVERY_S 1 d`, `FAV_IDLE_S 600`, `FAV_CHECK_S 300`, `FAV_RETRY_S 1800`,
`FAV_PARTIAL_MAX_AGE_S 2 d`, `FAV_CHUNK_S 45`, `MEDIA_MAX_ITEMS 3`, `MEDIA_BUDGET_S 10`; `_call`
timeouts: recent 45 s, read 60 s, send 90 s, send_image 120 s, send_favorite_gif 240 s, prepare 30 s.
Client: `MAX_LEN 2000`, `MAX_UPLOAD_BYTES 10 MiB`, `DISCORD_EPOCH_MS 1420070400000`.

---

## 9. Known limitations, failure modes and the fixes (history)

| Symptom | Cause | Fix |
|---|---|---|
| Tree empty | Stable started without `--force-renderer-accessibility` (by the user/updater) | `start` with takeover relaunches with the flag |
| Nothing launches on the hidden desktop | `Update.exe --processStart` silently no-ops off the default desktop | launch newest `app-*\Discord.exe` directly |
| Persona drafts "bridge failed to send (sent 0/2)" | hidden hourly cap 30 (multi-message replies hit it in ~15 min) silently blocked | default 0 = unlimited, one-time migration of the saved 30, explicit `"bridge hourly send limit reached"` |
| Quick switcher opened a server | names with spaces matched servers | `@` prefix, pick only `", User, "` results, Invoke (never Enter), verify `@…` title, Escape on mismatch |
| Images reached the persona as `[attachment]` | no attachment parsing | `attachments` with kinds; text stand-ins |
| "GIF picker button ('Open GIF picker') not found" | narrow hidden window: composer row only gift/Add Emoji/Apps | Add Emoji → GIFs tab; wide-window GIF button still supported |
| "expression picker didn't open (Invoke on 'Add Emoji')" | popouts ignore input while the window isn't active | activate on the hidden desktop first, posted-click fallback |
| "GIF Favorites view has no readable entries" | favorites expose only slugs | slug-based entries; send by clicking |
| "GIF picker has no 'Favorites' category" | panel renders search box before tiles | `gif_view_state` state machine |
| Picker didn't close | Escape in Favorites = Back | up to 3 Escapes, then toggle |
| Favorites read timed out at 120 s, results lost; hours for thousands | LargeIncrement < viewport, SetScrollPercent ~2 s/call, one long job | geometry steps, 45 s resumable chunks, partial file, cached `pct` hints, background/idle-only refresh |
| Posted wheel didn't scroll the GIF grid | Chromium ignores posted wheel there | auto-revert to SetScrollPercent |
| Crop showed the Friends page | stale PrintWindow frame on a non-input desktop | repaint + 1 px nudge + two matching captures |
| "image message not seen in the chat after sending" though it arrived | chat scrolled up (after a crop) → new message virtualized away | jump to present / scroll 100 %, size-scaled wait, upload-progress detection, `confirmed/unconfirmed/failed` (unconfirmed = True) |
| A failed image would ride along with the next text | pending upload left in the composer | discard pending uploads before and after any failed attempt |
| Ctrl+V did nothing | posted keys carry no modifier state | AttachThreadInput + SetKeyboardState Ctrl down while posting |
| `send_image to 'LuLu': compose box not found / doesn't belong to the DM`, retry a minute later fine | DM opened from the parked Friends page: title switches at once, composer renders later; checked once | `ready_dm`: wait ≤ 6 s for the composer, re-open once; Unicode/case-insensitive `norm` |
| Persona "bridge.send failed after 0" (16:52) | send during a restart (`hide()` → mode stopped) | `_paced_send` → `ensure_ready()` waits ≤ 45 s |
| Persona "bridge.send failed after 0" (06:16/06:17) | the old 30/h cap | default 0 = unlimited (see above) |
| `Discord window not found on the bridge desktop` after every launch | first poll ran during `start_bridge` before the window existed | no polling until mode hidden/visible |
| A test drove the user's Canary via the desktop fallback | main-client automation existed | removed entirely; sends only through the bridge |

Still true / by design:
* **Reading marks DMs read** account-wide → only watched friends are opened; park after 120 s idle.
* **Typing indicator** is visible to the friend. **Two clients may both notify** (muting Stable's
  notifications is the user's choice).
* Only what Discord has rendered is visible (≈ last 50 messages; virtualized lists).
* **English UI assumed** for: `(direct message)`, `(group message)`, `unread, `, `unread message(s)`,
  `Friends`, `Message @`, `Find or start a conversation`, `User`/`Server` switcher labels,
  `Manage profile and status`, `Add Emoji`, `GIFs`, `Favorites`, `Trending GIFs`, `Search Favorites`,
  `Back`, `Remove from Favorites`, `Remove Attachment`, `More message options`, `Upload a File`,
  `Jump To Present`, `Open in Browser`, `(edited)`. AutomationIds and class prefixes are used
  wherever possible; a localized client needs these strings translated.
* Layout depends on window width (GIF button present only when wide; the hidden window has been
  ~1287×804).
* Single-line messages only; no slash commands; DMs only (no channels, no group DMs).
* Discord updates can rename classes (hash suffix changes are fine; prefix changes are not) —
  `debug_tree` dumps + screenshots are the first diagnostic.
* Visible ("show") mode is read-only by construction.

---

## 10. Rebuild checklist (in order)

1. **Plumbing (`winapi`)**: the build table, exe path filter (`is_build_exe`), newest `app-*` finder, the
   build's process enumeration/kill, `HiddenDesktop` (Open/CreateDesktop, EnumDesktopWindows, SetThreadDesktop),
   `CreateProcess` with `lpDesktop`, main-window finder, the own-client guard. Verify: the client runs invisibly, the user's own untouched.
2. **UIA snapshot layer**: cache request (6 properties, subtree, raw view), Node tree, LiveNode actions
   (Invoke/LegacyDoDefault/Select, Value, focus, rect, Scroll/ScrollItem/SetScrollPercent, resnapshot);
   STA worker thread attached to the desktop *before* COM. Verify ~50 ms snapshots.
3. **Worker + service skeleton**: job queue, `_call` timeouts, poll loop, modes, start/stop/show/hide,
   relaunch limits, status, hub commands.
4. **Parsing**: account/login, DM entries, unread strip, title parsing, message list + author grouping +
   me/them + snowflake ts + content text.
5. **Navigation**: DM-link Invoke with title wait; quick-switcher fallback with `@`, User-label pick,
   ID support, title verification; go home.
6. **Input**: activate-on-hidden-desktop, posted click focus, WM_CHAR typing, key posting, draft
   clearing, composer-ownership checks.
7. **Text send** with confirmed/unconfirmed/failed + scroll-to-bottom; pacing/cap.
8. **Incoming**: `_collect` baselines, watch list, parking, dispatch to the core loop.
9. **Attachments parsing** (kinds, merges, hidden GIF URL text).
10. **Images**: clipboard snapshot/restore + CF_DIB/PNG, Ctrl via thread key state, pending-upload
    detection/cleanup, file-dialog fallback, size-scaled verification.
11. **GIF picker**: Add Emoji → GIFs tab → state machine → slugs; closing; scanning with geometry steps,
    chunks, partial persistence, caches, idle/daily policy; send by click with picker-closed rule.
12. **Media resolution**: viewer link, PrintWindow crop with repaint/nudge/compare, caches.
13. **Diagnostics**: PrintWindow screenshots, debug dumps, `read` command.
14. **Persona/tools integration** and docs.

## 11. Test strategy (no Discord needed)

* `core/tests/discord_bridge/bridge_fakes.py`: `FakeDiscord` produces `Node` trees **shaped like the
  live accessibility tree** (same roles, names, aids, class prefixes) and simulates behaviour:
  DM list/unread strip/quick switcher (incl. server results, redirects), message list with author
  groups, media accessories (image/gif/file/sticker/embed, reactions), composer + button row,
  expression picker (tabs, staged rendering, restored last view, Trending + Back, Escape-goes-Back),
  favorites grid (virtualized pages, ScrollPattern percentages, slow SetScrollPercent), pending
  uploads, `+` menu → file dialog, paste, media viewer with/without link, synthetic captures (gradient
  or blank), delayed delivery with an "uploading" item, hidden new messages, chat scrolled up with
  "Jump To Present". Popouts ignore input unless the window was activated (like live).
  `FakeBackend` implements the `Backend` protocol on a **fake clock** (`sleep` advances, `now` reads),
  so 30 s waits run instantly.
* `test_bridge_client.py` (parsing, navigation, send), `test_bridge_service.py` (worker, polling,
  watch list, parking, pacing/cap, settings migration, hub commands), `test_bridge_builds.py` (every
  build: paths, process names, the own-client guard, switching, on fake processes and desktops), `test_bridge_media.py`
  (attachments, GIF titles, favorites reading/chunks/resume/states, send_favorite_gif, cache policy),
  `test_bridge_images.py` (paste/dialog/cleanup/refusals/verification statuses, clipboard restore with
  a mocked clipboard), `test_bridge_incoming_media.py` (viewer URL, crops, caching, selection, budget,
  payloads), `test_bridge_tools.py` (the real send tools against the real service on the fake tree:
  no main-client code left, off → ask/start/send or decline, setting on but stopped/starting/
  restarting → wait, not logged in, shown, case-insensitive names, late composer + one re-open,
  unconfirmed reporting, no startup "window not found" noise).
* Rules: tests never touch the real desktop, clipboard or Discord (capture is a no-op with fake
  backends; clipboard functions are monkeypatched). Run from `core/`:
  `$env:CONNOR_NO_BG_INDEX='1'; .venv\Scripts\python -m pytest tests -p no:cacheprovider`.
* Live verification recipe: run the real core, trigger via hub (`scripts/devclient.py`, or a small
  websocket client with a long wait for slow commands), and watch read-only from a separate process
  (attach a thread to `ConnorDiscord`; UIA dumps filtered for the state of interest; PrintWindow
  screenshots). Only send to an account the user authorised for tests.
