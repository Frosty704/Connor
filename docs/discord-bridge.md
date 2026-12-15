# Discord background bridge (`discord_bridge`)

Lets Connor read DMs and reply **without stealing focus** (e.g. while the user is in a VR game).
It drives a *second* Discord client — the build chosen in `bridge_build`, **Discord Stable** by
default, or **PTB** or **Canary** — on a hidden Windows desktop via Windows UI Automation. The
user's main client, **any build other than the chosen one, is never touched** (no focus, input,
close, or memory access; it's only ever skipped during read-only window enumeration), and neither
is the chosen build while it's open as the user's own client (see *Which Discord*).

Code: `core/connor/modules/discord/bridge/` (`service.py`, `client.py`, `uia.py`, `winapi.py`), part of the discord module (docs/modules.md).
Tests: `core/tests/discord_bridge/` (fake accessibility tree, no Discord needed).

## How it works

| Piece | What it does |
|---|---|
| Hidden desktop | `CreateDesktop("ConnorDiscord")` in WinSta0. Windows there are never displayed and never get the user's keyboard/mouse; "active window" there is separate from the user's foreground. |
| Launch | The chosen build's `%LOCALAPPDATA%\<folder>\app-<newest>\<exe> --force-renderer-accessibility` (table below) via `CreateProcess` with `STARTUPINFO.lpDesktop = "WinSta0\ConnorDiscord"`. (`Update.exe --processStart` silently does nothing when started on a non-default desktop, so the newest `app-*` exe is launched directly.) |
| Worker thread | One STA thread calls `SetThreadDesktop` (before any COM/window), owns all UIA objects, serves jobs and polls. |
| Reading | One cached UIA request (`BuildUpdatedCache`, raw view, subtree) per snapshot → plain `Node` tree. ~40–60 ms for the whole window. |
| Navigation | UIA **Invoke** on DM-list links (`"tomfox (direct message), …"`) and on the "Friends" link; quick-switcher fallback (`@name`, picks only "…, User, …" results, Invoke — never Enter). |
| Typing | Make Discord's window the active window *of the hidden desktop* (`SetForegroundWindow` from the worker thread — it can't affect the input desktop), post a `WM_LBUTTONDOWN/UP` inside the compose box (the real cursor doesn't move), then post one `WM_CHAR` per UTF‑16 unit. Slate registers it like real typing. |
| Sending | Posted `WM_KEYDOWN/UP VK_RETURN` to the window. Verified by: compose box empty **and** a new message authored by the account appears in the list with matching text. Otherwise `send()` returns False and clears the draft. |
| Incoming | Poll every `bridge_poll_s` (2.5 s): the unread-DM strip (`"tomfox , 2 unread messages"`) + `unread,` flags in the DM list, and new message ids in the DM that's currently open. Only **watched** friends' DMs are opened (see below). |

Message ids/timestamps come from the DOM ids Discord puts on list items
(`chat-messages-<channel>-<message>`); `ts` is decoded from the message snowflake.

### Which Discord

`settings.modules.discord.bridge_build` is `stable` (the default), `ptb` or `canary`, set by the picker beside **Start it with Connor** in the Discord tab. The picker offers the installed ones, and a note says where to get the rest.

| Build | Install and process | Login |
|---|---|---|
| `stable` | `%LOCALAPPDATA%\Discord\app-*\Discord.exe` | `%APPDATA%\discord` |
| `ptb` | `%LOCALAPPDATA%\DiscordPTB\app-*\DiscordPTB.exe` | `%APPDATA%\discordptb` |
| `canary` | `%LOCALAPPDATA%\DiscordCanary\app-*\DiscordCanary.exe` | `%APPDATA%\discordcanary` |

Everything follows the choice: the exe, the processes it watches and closes, the window it looks for, and its own favorite GIF and group lists, because a build has its own login and maybe another account. Stable's lists keep the file names they always had. Discord picks the login folder itself; the bridge never reads or passes it.

**Your own client.** If the chosen build is running and nothing says it's the bridge's, it's yours: Connor doesn't start, show, close or take it over, however it's asked, and the status reads "Discord PTB is open as your own client: pick another build for the background client". Nothing was sent, and sends say the same. A client is the bridge's when it has the accessibility flag, which only the bridge starts it with, or a window on the hidden desktop, or when the bridge showed it this session. Any other build of yours is left alone by path, as always.

Closing your own client doesn't start the background one by itself, because you may just be reopening it and a hidden copy would swallow that. Tick the box again, or send something.

**Autostart.** Discord can add itself to Windows startup. A build that starts itself at logon looks like your own client, so the background client won't start until you close it. While logged in with **Show window**, turn off that build's *Open Discord* setting under Windows Settings. Connor doesn't change it.

**Switching.** Picking another build closes the old client, then treats the new one like any start: right away with the box ticked, because reading DMs needs it, and otherwise at the next send. Each build needs its own login once.

**Checked live on Stable only.** The selectors below have only been verified on Stable. PTB and Canary have only run against fakes, and they can be ahead of Stable. A rename shows up as "compose box not found" and the like; a `debug_tree` dump is the first thing to look at.

### API (for the persona engine)

```python
bridge = core.services["discord_bridge"]
bridge.on_incoming(cb)          # cb: async (friend: str, msg: dict); msg = {author:"them", name, text, ts, id, attachments}
await bridge.recent_messages(friend, limit=30)  # oldest first; [{author:"me"|"them", name, text, ts, id, attachments}]
await bridge.send(friend, text, reply_to=None) -> bool   # True only when the message is seen in the chat
bridge.last_reply               # after send(): {wanted, opened, verified, why}
bridge.outgoing(friend, text)   # text with that friend's prefix
bridge.known_groups()           # [{id, name, configured}]: group DMs set up in settings or seen in the DM list
await bridge.favorite_gifs(refresh=False)       # [{slug, title, url|None}] from the GIF picker's Favorites (cached 6 h)
await bridge.send_favorite_gif(friend, slug) -> bool   # picks that favorite in the picker (sends it)
bridge.status                    # {mode, running, logged_in, desktop, last_error, pid, version, account,
                                 #  current_channel, unread, watching, last_poll, poll_ms, sends_last_hour}
```

`attachments` is `[{url: str|None, kind: "image"|"gif"|"video"|"file"|"sticker"|"embed", name: str}]`
(`[]` for plain text). A message without text gets its media URL(s) as `text`, else tags like
`"[gif]"` / `"[sticker: Wumpus wave]"`, else `"[attachment]"`. See *Media* below for what's knowable.

**Incoming media → pixels.** For the newest ≤ 3 friend messages since the account's last message that
carry image/GIF/video/sticker attachments without a URL, the worker resolves them before handing them
out (in `recent_messages()` and before `on_incoming` dispatch; ≤ 3 items, ≤ 10 s per batch, cached per
message id — failures too, so polls never retry):
1. **`url`** — click the media (activate + UIA Invoke) to open Discord's media viewer, read the
   "Open in Browser"/"Open original" link's href from UIA Value (else any Discord-CDN link inside), Escape.
2. **`path`** — fallback: PrintWindow of the hidden window (forced repaint + 1 px size nudge, two
   captures must agree — PrintWindow on a non-input desktop can return a stale frame), cropped to the
   element's UIA bounding rectangle (scrolled into view first), saved as
   `data/cache/incoming_media/<msgid>_<i>.png`; near-uniform crops (loading / "Unable to play media")
   are rejected. Crops on disk are reused after a restart.
So an attachment is `{url, kind, name}` plus optionally **`path`** (local PNG). Stickers are crop-only.
Diagnostics: hub `discord_bridge.read {friend, limit?, media?, include_me?}` (read-only; `include_me`
also resolves the account's own media) writes `data/logs/discord_media_debug.txt/.png`.

`friend` is matched against the DM's display name or username (exact, then fuzzy ≥ 0.9; group DMs
never match). `on_incoming` reports the name from `settings.modules.discord.friends` when it matches.
A group DM is addressed by its key instead: see *Group DMs*.

**Sending an image** = `await bridge.send_image(friend, path, caption="") -> bool` (hub
`discord_bridge.send_image {friend, path, caption?}` → `{ok, error}`). Same DM safety, pacing and hourly
cap as `send`. Image ≤ 10 MB, png/jpg/gif/webp/bmp. Steps: open the DM, remove any attachment still
pending in the composer, focus the composer (activate + posted click), attach the file — (1) put it on
the clipboard (CF_DIB + `PNG`; the user's clipboard is snapshotted and **always restored**) and post
Ctrl+V (posted keys don't carry modifier state, so the worker attaches to Discord's input queue and sets
Ctrl down in the shared key state while the keys are processed), else (2) `+` → "Upload a File" → the
native file dialog that opens on the hidden desktop (file name via `WM_SETTEXT`, Open via
`WM_COMMAND IDOK`) — wait for exactly one pending upload ("Remove Attachment" button), type the caption,
Enter, and verify a new own message with an attachment. On any failure pending uploads are removed again
(never sent with a later message) and `data/logs/discord_send_image_debug.txt/.png` are written.

**The background client is the only way Connor sends.** There is no fallback that types into your own
Discord window — it was removed; bridge failures are fixed in the bridge instead. When it can't
send right away:
* setting "background" but starting / restarting / crashed → a send waits (≤ 45 s, starting it if needed);
* setting "off" (the Discord tab's Start it with Connor unticked) → the agent asks **"Start background Discord?"**; yes →
  started for this session only (the checkbox/setting stays as you left it), then sent; no → "Background
  Discord is off - nothing was sent." Persona replies don't ask: with the setting off they fail with that text;
* not logged in → "log in via the Discord tab's Show button, then Hide"; shown on your desktop → "press Hide".
* Every send first waits (≤ 6 s) until the DM's message box is actually there (after leaving the Friends
  page the chat renders a moment after the title changes) and re-opens the DM once if it never appears.
  Friend names match case- and symbol-insensitively (`LULU` → "LuLu ♥").
* `last_send_status`: `confirmed` / `unconfirmed` (left the box but not seen in the chat — reported as sent,
  "don't resend") / `failed` (nothing was sent).

**Replying to a message** = `send(friend, text, reply_to=<message id>)`. Worked out and verified on real Discord Stable 1.0.9267 on the hidden desktop:

1. Type the text and close any popup, as for any send. This comes first because **Escape cancels a pending reply**, even with text in the box, and a text with `:`, `@` or `#` needs Escape.
2. Find the message in the open DM's list. An id that isn't there falls back. A message above the viewport is scrolled in; the first `ScrollIntoView` usually lands short, so it repeats.
3. Posted right click on the message's text. Reply is the menu item with aid `message-reply`. The hover toolbar is no use here, because a posted mouse move doesn't render it.
4. Check the menu is that message's (`message-devmode-copy-id-<id>`, with developer mode on), invoke Reply, and wait for the "Replying to <name>" bar, which must name the message's author.
5. Check the box still holds the text, then Enter.
6. A sent reply carries `message-reply-context-<id>`, and inside it `message-content-<id of the message it replies to>`, so the check is on the exact target. `parse_messages` gives that as `reply_to`.

Anything that goes wrong before Enter clears the bar and sends the text as a normal message, with `last_reply["why"]` saying why and a warning in the log. A sent message that turns out not to be the reply asked for is reported there too; it stays sent, so nothing retries it.

**A stuck reply bar.** Discord keeps a pending reply per channel for as long as the client runs, so a bar left behind would catch the next message. Every send (text, image, favorite GIF) clears one first, with "Cancel reply" and then Escape. If it won't clear, the send stops with "a reply bar is stuck over the message box" and nothing goes out. A failed send clears its own bar.

**Prefix.** `send()` and `send_image()` put the friend's `prefix` (settings, `friends[].prefix`) in front of the text, through `outgoing()`. That is the only place it's added, and a text that already starts with it stays as it is. Bare links and the persona's picture and GIF lines are left alone, as is an image without a caption. Picked favorite GIFs have no text. The 2000 character limit applies to the text with its prefix. See docs/discord-persona.md.

### Group DMs

Every call that takes a friend also takes a group's key, `group:<channel id>` (`../common.py`): `send`, `send_image`, `send_favorite_gif`, `recent_messages`, `read_messages`, `outgoing`. A group is never found by name once it's chosen, because its name can change, two groups can share one, and an unnamed group is only its members' names. Settings key groups by channel ID the same way. Verified on real Discord Stable 1.0.9267 on the hidden desktop:

| What | Group DM | 1:1 DM |
|---|---|---|
| DM list link | `book club (group message), 3 Members`, href `…/channels/@me/<channel id>` | `tomfox (direct message), Idle` |
| Window title | `book club - Discord`, no `@` | `@tomfox - Discord` |
| Message box | `Message book club` | `Message @tomfox` |
| Quick switcher | none: there's no prefix for groups | `@tomfox` |

**Opening.** The link with that channel ID in its href. The DM list is virtualized, so a group that's been quiet can be out of view: the list is walked for at most 20 s, and goes back to the top if the group isn't there. A group with messages moves up the list by itself. Opening never falls back to the quick switcher.

**Which chat is open.** A title can read the same for two chats, so a group is verified by the channel ID in its own messages' aids (`chat-messages-<channel>-<message>`, `open_channel`). `_compose` and the check right before Enter both use that, and an unnamed group's label isn't compared. A 1:1 DM's check also compares that ID, so a group called `@tomfox` can't pass for that DM.

**Authors.** Messages come with the name Discord shows. Two things are left out of what's read:

* System lines ("X added Y to the group"), which have `systemMessage_*` and no author. They used to read as a message from whoever spoke before. They also break the run of a message group, so nobody's name carries across one.
* A message still going out. For about 0.3 s after Enter it has `isSending_*` and an id that then changes, so reading it would store the same message twice.

`m["reply_to_name"]` is whose message a reply answers, from the button with class `username_*` in the reply context.

**What's read.** Reading marks a chat read on all your devices, so a poll opens a group only if it's in `settings.modules.discord.groups`. `bridge_watch_all` is about DMs and leaves groups alone. A group that isn't set up stays unread until you open it in the Discord sub-tab of Chat. For a group, `on_incoming` gets the owner's messages too, with `author: "me"`, so the persona can stand down, and its first argument is the key.

**Known groups.** The DM list's groups are remembered in `data/cache/discord_groups.json`, so they're listed with the client off too. `discord_bridge.groups` returns them, and the event of the same name says the list changed.

**Known limit.** UIA shows a name, never a user ID, so someone in a group with exactly the owner's display name reads as the owner.

**Sending a GIF** = `send(friend, gif_url)`. Discord hides the URL text of a GIF-only message and
shows just the embed, so verification also accepts a new own message whose attachment URL matches
(or, if UIA exposes no URL, any new own media message). URLs up to 2000 chars are fine (single line).

Hub commands: `discord_bridge.status`, `discord_bridge.start {takeover?: bool}`,
`discord_bridge.stop {close_client?: bool}`, `discord_bridge.show`, `discord_bridge.hide`,
`discord_bridge.builds` → `{builds: [{id, label, installed, version, own}], selected, active}` (`own`: open
right now as your own client; only looks),
`discord_bridge.groups` → `{groups: [{id, name, configured}]}`,
`discord_bridge.favorite_gifs {refresh?: bool}` → `[{slug, title, url}]`,
`discord_bridge.send {friend, text, reply_to?}` → `{ok, status, reply, error}`,
`discord_bridge.send_favorite_gif {friend, slug}` and `discord_bridge.send_image {friend, path, caption?}`
→ `{ok, status, error}`, `discord_bridge.screenshot`, `discord_bridge.read {friend, …}` (read-only).
Status changes are also emitted as the `discord_bridge.status` event.

### Media (attachments, embeds, GIFs)

Each snapshot also caches the UIA **Value** (ValuePattern, else LegacyIAccessible value) of links /
images / groups. Chromium puts a **link's href** there (verified live: DM links →
`https://discord.com/channels/@me/<channel>`, nav links → `https://discord.com/store` …), at no
measurable cost (~50 ms / 720 nodes either way). From `message-content-<id>` and
`message-accessories-<id>`:

| Media | What UIA gives | Result |
|---|---|---|
| URL typed in the text (Tenor/Giphy, image/video links) | link text + href | `url` = href, kind by host/extension |
| GIF from the picker (Tenor gifv) | content text is hidden by Discord; embed = `<video>` (no src exposed), "Add to Favorites" button | `kind: "gif"`; `url` only if a link with href is in the embed |
| Image attachment | `button "Image" > image "Image"` (alt = description or "Image"); the `originalLink` anchor is `aria-hidden` | `kind: "image"`, `url` only if the anchor's href is exposed |
| File | `fileNameLink` link: name = filename, href = CDN URL | `kind: "file"`, name = filename |
| Sticker | image named after the sticker | `kind: "sticker"`, no URL |
| Link embed | title link with href | `kind: "embed"` |

Reactions/emoji images are ignored. **Not available via UIA:** `<img>`/`<video>` `src` (media CDN URLs),
image dimensions, spoiler state. Rows marked "only if" depend on Discord's markup: they were written
against the known DOM and tested with the fake tree, but not observed live yet (the hidden client was
parked on Friends, and opening a DM just to look would mark it read).

### Favorite GIFs

Live picker structure (Stable 1.0.9266, Nov 2026, GIF provider **Klipy**): the hidden window is narrow,
so the composer row is only `"Send a gift"`, `"Add Emoji"` (cls `emojiButton__*`), `"Apps"` (no separate
GIF button). `"Add Emoji"` opens the expression picker → tab aid `gif-picker-tab` → panel aid
`gif-picker-tab-panel` (search "Search Klipy") → category tiles `button 'Favorites' cls=result__*`.
Favorites view: header `Back` + "Favorites" + "Search Favorites"; each favorite is
`button '<slug>' cls=result__*` > `button 'Remove from Favorites' cls=favButton__*` + `gif__*` group.
**The slug (button name) is all UIA exposes** — no href/src/description. Discord popouts ignore
clicks while the window isn't active, so the bridge activates the hidden window first (hidden desktop
only), then UIA-Invokes (fallback: posted click in the rect). A wide window's own GIF button
(`"Open GIF picker"`, `"GIF"`, `"Select GIF"`) is used when present.

Opening is a state machine on `gif_view_state()` (verified with PrintWindow screenshots): `loading`
(the panel renders the search box first, tiles ~0.5 s later — the cause of the live error "GIF picker
has no 'Favorites' category") → wait; `categories` → invoke the Favorites tile; `other` (Trending,
a category, search results: Back button + another header) → Back; `favorites` → done. The scan always
positions explicitly (also to 0 %), since the picker can reopen scrolled. Escape inside Favorites only
goes Back to the grid, so closing posts up to 3 Escapes (then toggles the button).

**Resumable:** after every chunk, entries + scroll % go to
`data/cache/discord_favorite_gifs.partial.json`; a failed chunk is retried once, then the read stops,
keeps the partial file (served by `favorite_gifs()` until a full read exists) and is resumed from that
position — also after a core restart — every 30 min when DMs are idle (partials > 2 days are dropped).
Failures save `data/logs/discord_gif_picker_debug.txt` + `.png` (screenshot of the hidden window).

`await bridge.screenshot() -> Path | None` / hub `discord_bridge.screenshot` → `{path, url, title}`:
PrintWindow (`PW_RENDERFULLCONTENT`) of the bridge's Discord window into `data/shots/bridge.png`,
read-only, no input (also `scripts/bridge_screenshot.py`).

`favorite_gifs()` → `[{slug, title, url}]`, `url` is `None` live; `title` = slug with dashes →
spaces, trailing ids/`gif` dropped (`hop-on-vrchat-vrchat` → `"hop on vrchat vrchat"`, single-token ids
kept), `pct` = the item's scroll position. Needs a composer: if no DM is open it opens a 1:1 DM **without
unread messages**, and goes back to Friends afterwards. The live grid holds thousands of favorites
(viewport ≈ 0.1 % of the content; LargeIncrement moves less than a viewport, ~1.5 s/step in the first
version), so it steps by the rendered items' geometry (0.8–3 viewports), re-snapshots only the picker
subtree, and reads in **45 s chunks** (`FAV_CHUNK_S`; picker closed + Friends between chunks, so the
worker keeps polling DMs; reopening costs ~8 s). UIA `SetScrollPercent` on this grid takes ~2 s per call
live; once a call is measured > 1 s the scan tries a posted `WM_MOUSEWHEEL` over the grid (hidden
desktop only, once per worker). Live the wheel doesn't move this grid, so it reverts to
`SetScrollPercent`. `refresh=true` waits for the whole read; a
plain call returns the cache (or `[]`) at once. Cache `data/cache/discord_favorite_gifs.json`
(`{ts, gifs}`) is long-lived: fresh for 7 days; a background re-read runs at most daily and only after
10 min without DM activity (incoming DM, read or send), checked every 5 min
(`status.favorite_gifs = {refreshing, progress_pct, read, seconds}`).
On failure `last_error` explains and the stale cache or `[]` is returned (empty results aren't cached;
a UIA dump goes to `data/logs/discord_gif_picker_debug.txt`).

`send_favorite_gif(friend, slug)` resolves slug/title (exact, else fuzzy ≥ 0.8) against the cache,
opens the friend's DM (same safety as `send`), opens Favorites, jumps to the cached `pct` and finds the
button whose name == slug (without a cache it walks the grid from the top, max ~150 s),
re-checks the DM + compose box, then Invokes it — Discord sends a picked GIF immediately. True only when
a new own message appears (posted-click retry only if the item is still shown and nothing was sent).
Same 4 s gap and hourly cap as `send`; counts in `sends_last_hour`.

## Setup / logging in

1. Install a Discord you don't use yourself and pick it in the Discord tab (*Which Discord*).
2. `discord_bridge.show` — closes the hidden client and relaunches it **on your normal desktop**.
   Log in there (QR code or password — Connor never handles credentials). Check `status.logged_in`.
   Each build has its own login, so this is once per build.
3. `discord_bridge.hide` — relaunches it on the hidden desktop. Sessions persist in that build's
   `%APPDATA%` folder.

While shown (`mode: "visible"`) the bridge is **read-only**: it never types or clicks into a window
on your desktop and `send()` returns False.

Autostart: set `settings.modules.discord.bridge = "background"`. Otherwise use `discord_bridge.start`.
`start` with `takeover=true` (default) closes a client of the chosen build that's the bridge's but can't be
attached to (restarted without the flag, or left on your desktop), since a build is single-instance:
**only that build's processes**, never another build's, and never your own client (*Which Discord*).

## Behaviour you should know

* **Reading marks as read.** Opening a DM in the background client acknowledges its messages for your whole
  account, so your other clients and phone will show them as read. To limit this the bridge only opens unread DMs of friends
  listed in `settings.modules.discord.friends` (or all with `bridge_watch_all`), and parks on the Friends page
  after `bridge_park_after_s` (120 s) of inactivity so later messages stay unread.
* **Typing indicator.** Typing is real typing — the friend sees "Sammy is typing…".
* **Single line.** Newlines are turned into spaces (posted Enter would send early). Messages starting
  with `/` are refused (slash commands). If the text contains `:`, `@` or `#`, Escape is posted before
  Enter to close Discord's autocomplete popup.
* **Pacing.** ~14 chars/s with jitter (max ~20 s per message), ≥ 4 s between sends,
  optional hard cap `bridge_max_sends_per_hour` (default 0 = unlimited; when hit, `send()` returns
  False with `last_error` "bridge hourly send limit reached …"). The persona engine adds its own
  delays/limits. (The old default of 30 counted every message of a multi-message reply and silently
  blocked approved drafts; a saved 30 is reset to 0 once on load.)
* **Only visible messages** are returned (what Discord has rendered, typically the last ~50).
* **Duplicate notifications.** Two logged-in clients can both notify. Muting the background client's
  notifications (Settings → Notifications) is the user's choice; the bridge doesn't need them.
* **Discord restarts/updates** are handled: the window is rediscovered each operation and the client is
  relaunched on the hidden desktop if it disappears (max 3 times / 10 min).
* **English UI assumed** for a few labels (`"(direct message)"`, `"unread messages"`, `"Friends"`,
  `"Message @…"`, quick switcher `"User"`). DOM ids and class-name prefixes are used where possible.

## Settings (`settings.modules.discord`)

Existing: `bridge` (`"background"` = autostart), `bridge_build` (`"stable"`, `"ptb"` or `"canary"`: *Which Discord*), `friends` (watch list; `prefix` on an entry goes at the start of the text Connor sends that DM), `groups` (watched group DMs, `[{id, name, mode, prefix, profile, notes}]`, by channel ID; `id` also takes the link, and `mode` is in docs/discord-persona.md).
Optional (read with defaults if absent): `bridge_poll_s` 2.5, `bridge_watch_all` false,
`bridge_typing_cps` 14.0, `bridge_park_after_s` 120, `bridge_keep_running` false (leave the client
running hidden when Connor exits), `bridge_extra_flags` [] (e.g. `--disable-renderer-backgrounding`
if updates ever stall — not needed in testing), `bridge_max_sends_per_hour` 0 (= unlimited).

## Terms-of-service / risk statement

Automating a user account ("self-botting") is against Discord's Terms of Service. The user has
accepted that risk. To keep the fingerprint minimal the bridge uses **no** token extraction, client
modification/injection, CDP/remote debugging or direct Discord HTTP/gateway traffic. It only uses the
standard Chromium accessibility flag, Windows UI Automation, posted window messages and OS desktop
plumbing — i.e. it behaves like assistive technology driving the normal client, at human pace and low
volume. Detection is still possible (e.g. the command-line flag or typing cadence), with consequences
up to account termination.

## Troubleshooting

| Symptom | Check |
|---|---|
| `logged_in: false` | `discord_bridge.show`, log in, `discord_bridge.hide`. |
| `last_error: "Discord window not found…"` | The client is still starting/updating (wait ~10 s) or crashed; `discord_bridge.start`. |
| "… is open as your own client: pick another build" | That build is running and isn't the bridge's. Pick another, or close it and start again. If it starts itself at logon, see *Which Discord*, Autostart. |
| "… is not installed: get it from discord.com" | The saved build isn't installed any more. Install it or pick another. |
| `mode: "error"`, "already running outside the bridge" | You started with `takeover=false` while the bridge's own client can't be attached to. |
| Tree empty / nothing found | The client was started without `--force-renderer-accessibility` (e.g. by its updater). `discord_bridge.start` restarts it with the flag. |
| `send` → "couldn't focus the compose box" | Discord shows a modal (update notice, popup) on the hidden desktop: `discord_bridge.show` to look. |
| `send` → "Enter didn't send; draft cleared" | Slow mode, blocked/not friends, or an autocomplete popup swallowed Enter. |
| "couldn't clear an existing draft" | Text stayed in the message box after select all + Delete and Backspaces, each given time to land. Nothing was sent. A send never goes out with text it couldn't clear, because Enter would send that text too. |
| "couldn't focus the message box to clear an existing draft" | The box wouldn't take focus, usually a popup over it. Open the client with Show to look. |
| Messages not detected | Friend not in `settings.modules.discord.friends` (or the name differs from Discord's display name/username). |
| `send` → "a reply bar is stuck over the message box" | A pending reply wouldn't cancel, so nothing was sent. Open the client with Show to look. |
| A reply went out as a normal message | `reply_fallback` in the Discord tab's Recent activity gives the reason, for example the message is no longer in the chat. Scripted check of the real thing: `scripts/discord_reply_check.py`, Persona off, test account only. |
| `send` → "bridge hourly send limit reached" | `bridge_max_sends_per_hour` is set > 0; set 0 for unlimited. |
| `favorite_gifs` → `[]` | See `last_error` and `data/logs/discord_gif_picker_debug.txt`: no read 1:1 DM to host the picker, picker/Favorites not found, or no favorites. |
