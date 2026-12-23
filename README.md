# Connor

Connor is a personal voice assistant for Windows that works on your desktop and inside SteamVR. Its reasoning runs on Claude by default, or on another provider you pick: DeepSeek, OpenRouter, OpenCode, Kimi, MiniMax, or a local Ollama or LM Studio server.

## Screenshots

All taken in demo mode with made-up data.

| | |
|---|---|
| ![Chat, with a confirmation card waiting for yes or no](docs/images/chat-confirm.png)<br>Chat, with a confirmation card waiting for yes or no | ![The VR wrist panel with a confirmation open over a timer alert, the chat and live subtitles](docs/images/vr-panel.png)<br>The VR wrist panel with a confirmation open over a timer alert, the chat and live subtitles |
| ![A weather card with the spoken question and reply captions under it, as shown in front of you in VR](docs/images/vr-card-and-caption.png)<br>A weather card with the spoken question and reply captions under it, as shown in front of you in VR | ![The VR tab: headset, controllers, panel placement and pop-ups](docs/images/vr-settings.png)<br>The VR tab: headset, controllers, panel placement and pop-ups |
| ![Voices, where Connor can speak in another character's style](docs/images/voices.png)<br>Voices, where Connor can speak in another character's style | ![Teach it from messages, which builds a voice from a message log you import](docs/images/teach-from-messages.png)<br>Teach it from messages, which builds a voice from a message log you import |
| ![The Modules tab, with Song ID and Live translation open](docs/images/modules.png)<br>The Modules tab, with Song ID and Live translation open | ![Timers, stopwatches and the Remember things on its own setting in the Memory tab](docs/images/memory.png)<br>Timers, stopwatches and the Remember things on its own setting in the Memory tab |

```
┌──────────── Electron app (app/) ───────────┐        ┌──────────── Python core (core/connor) ────────────┐
│ Desktop window (retro dark-green UI)       │◄─WS──► │ agent/   LLM streaming + tool loop + memory        │
│ Offscreen VR panel renderer (HTML→BGRA) ───┼──────► │ voice/   Whisper, Parakeet | Azure STT, Azure |    │
│ Desktop overlay, card PNGs (offscreen)     │        │          ElevenLabs TTS, global hotkeys            │
│ Tray icon                                  │        │ vr/      SteamVR overlay, input, hand-frame capture │
└────────────────────────────────────────────┘        │ tools/   info, QOL and PC-control tools             │
                                                      │ modules/ optional features, on/off at runtime       │
                                                      └─────────────────────────────────────────────────────┘
```

## Modules

The core (chat, voice, VR, memory, timers and stopwatches, PC control, built-in tools) is always on. Optional features are **modules**, turned on and off in the **Modules** tab without restarting. Turning one off removes its tools, prompt text, cards, tabs and background work right away; its settings are kept.

| module | what it does | default |
|---|---|---|
| Markets | crypto, stock and currency prices with price cards | on |
| VRChat | Connor's replies (and optionally live translations) in the VRChat chatbox over OSC. Your own speech can go there too, on a separate hotkey or VR button, without calling Connor, and translated if you like (`Hello there [EN->JP]`) | off |
| Song ID | "what song is this?" via Shazam, from system audio or the mic. Needs a RapidAPI Shazam key, and the paid plan once you pass the free allowance | off |
| Live translation | live interpreter with subtitles on the desktop, the VR panel and a VR subtitle bar. Four engines: Azure Speech, Whisper + Gemma 4 or Whisper + TranslateGemma on this PC, or Whisper + your fast model. The default engine, Azure Speech, needs the Azure key | off |
| Discord | background Discord client for sending, plus the persona (a Discord sub-tab in Chat with your DMs and groups, a Discord tab for answering on or off, Pause, the people Connor answers and the voice that answers; voices are in the core Voices tab) | on |
| Coding agent | hand programming tasks to a coding agent (any Agent Client Protocol agent) in your project folders: starting a task asks you unless Permissions is Allow all, and the Permissions setting (ask for all, allow reads, or allow all, the default for a new install) decides how its permission requests are answered; a live card shows its plan, tool calls and changed files | off |
| Hermes | hand jobs Connor's own tools don't cover to the Hermes agent on this PC, and let Hermes reach Connor through a small helper it starts. Hermes must already be running; Connor never starts it. It uses Hermes's default profile (the Hermes profile setting in the Advanced tab names another one; an existing install keeps the profile it saved). Permissions are separate from the coding agent's. Terminal and code stay off unless you turn them on, and so does Hermes's browser, which runs code on the PC and needs that setting on. Hermes uses its own model setting until you pick another in the module's section or ask Connor to change it; the choice then stays until you change it | off |
| MCP servers | connect MCP servers you choose - by URL, or as a program Connor starts and owns (stdio) - and use their tools; each server's own **Confirm** setting decides whether its calls ask first (Don't ask for a new server; pick Ask for one that can spend money or delete things). Integrations add curated tools for known servers, e.g. **foobar2000** music (play, queue and control music through its foo_ai server) | off |

Each module's section shows a status lamp, its settings, the keys it needs and its tools. Fine tuning (timing, plumbing and limits with good defaults) is in the **Advanced** tab, grouped, with a Find box and a Default button on each row; permissions, confirmations and privacy settings are never there. Its **Bindings** section holds the keyboard shortcuts, the VRChat chatbox hotkey and SteamVR's controller binding help. Connor's own voice is the Connor voice in the **Voices** tab. On the first start after an upgrade, old settings are moved once, after a backup is written to `data\settings.backup-<timestamp>.json`; features you used stay on (the former Music module becomes a `foobar2000` entry in MCP servers). Settings nobody changed (the Whisper compute type, Parakeet threads, the VRChat chatbox's own limits, Hermes's session and result sizes and the like) are fixed values now, and pairs that said one thing are one control: the Smart-model routing, Web, Caption, the card time, the ElevenLabs quota saver and the browser's language (the Azure locale). A saved choice moves to the one control, and when a dropped value differed from the fixed one `data\logs\connor.log` says which; the backup keeps the old file. Writing a module: `docs/modules.md`.

**User modules** are hot-swappable packages in `modules\<id>\` (a folder with `module.json`, Python code and an optional `ui.js`). **Install module…** in the Modules tab takes a folder or a .zip: Connor checks it, shows what it is, the keys and Python packages it needs, asks you, and turns it on - no restart. User modules have **Reload** and **Remove** (removed folders go to `data\modules_trash\`). **Create with coding agent…** has the coding agent write a new module in `modules-dev\` (guided by its generated `AGENTS.md`); Connor checks the result and asks before installing it. Check any module folder with `core\.venv\Scripts\python scripts\check_module.py <folder>`. A module runs with the same permissions as Connor - install only modules you trust. Writing one: `docs/modules.md` section 17.

MCP servers you install from the section (**Install a package**, npm or Python) go into `tools\mcp\<name>\` (Python packages: `tools\mcp\py-<name>\`, installed with Connor's own uv) with their own caches: nothing is installed globally and no other app - other MCP clients included - sees them. stdio servers run hidden inside a job object, so nothing they start outlives Connor.

## Setup

### Install with Setup (the easy way)

1. Download `Connor-Setup-<version>.exe` from the Releases page.
2. Run it. Windows SmartScreen may say "Windows protected your PC", because Setup isn't signed. Click **More info**, then **Run anyway**.
3. Follow Setup. It installs for you only, with no administrator rights, into `%LOCALAPPDATA%\Programs\Connor` (you can pick another folder, but a new or empty one: Setup refuses a folder that holds other files, so uninstalling can never remove them), and adds a Start menu shortcut (a desktop one if you tick it).
4. The first install downloads Python 3.11 and Connor's Python packages, about 2.7 GB. It needs an internet connection, takes a few minutes, and wants about 6 GB free on the drive while it runs (about 3 GB stays). You don't need Python on your PC: Setup brings Electron and uses its own private Python, and nothing is installed globally. Node.js is needed only if you install npm-based MCP servers (**Install a package**, npm): install it from nodejs.org first, or Connor says npm wasn't found.
5. Start Connor from the Start menu, then add your keys (see "Add your keys" below).

If the download fails, Setup says what failed. Run Setup again: it carries on and keeps what is already installed. What it did is written to `install.log` in the install folder.

To update, run a newer Setup. It installs over the old one and keeps your settings, voices, memory, models and Python packages (it only brings the packages up to date). To uninstall, use Windows Settings, Apps. It asks "Also delete your settings, voices, memory and models?" and the default is No: your data stays in the install folder, and a later install finds it again.

The zip below is the other way. It needs Python and Node.js, and it's what to use if you'd rather not run an installer.

### Install from the zip (needs Python and Node.js)

Unzip `Connor-<version>.zip` somewhere you own, then:

- **Windows 10 or 11.**
- **Python 3.11** from python.org, with "Add python.exe to PATH" ticked. Connor is tested on 3.11. `scripts\setup.cmd` stops on anything older and warns on anything newer, which usually works but is untested.
- **Node.js 22.12 or newer** from nodejs.org. Electron needs it.
- **Optional:** an NVIDIA GPU for the faster local speech engines, SteamVR for VR, a Discord you don't use yourself (Stable, PTB or Canary) for the background Discord client, and Hermes or OpenCode for those modules.
- About 4 GB free for setup, more for the optional local models.

`scripts\setup.cmd` checks for Python and Node.js and says what's missing. Its window stays open at the end, so a double-click shows whether it worked.

1. Run `scripts\setup.cmd`. It installs everything into `core\.venv` and `app\node_modules`, and downloads Electron into `app\node_modules`; nothing is installed globally.
2. Run `scripts\start-connor.cmd`, then add your keys (next).

### Add your keys

In the **Keys** tab, enter:
   - a key for **one model provider** (see below). Any one is enough; Anthropic is not required. Connor starts set to Anthropic, so with another provider, choose it for Fast and Smart in the **General** tab
   - **Azure Speech key and region** (optional: text-to-speech, Azure speech-to-text, the live interpreter's Azure engine). With no Azure or ElevenLabs key Connor still speaks, with a free voice on this PC (see "Speech output voices")
   - **ElevenLabs key** (optional; the free tier works, with limits)
   - **Brave Search key** (optional; for image search)

   Keys are stored in Windows Credential Manager under the service name "Connor". They are never written to disk in plain text.

### Model providers

The **Keys** tab has one section per provider: its key, its address where that can change, a **Test** button and the last result. **Test** is a free check and sends nothing to a model. **Test with a tiny request** calls a test tool once and costs a fraction of a cent; it asks first. Which provider each model uses is set in the **General** tab (Fast and Smart) and in the **Advanced** tab, under Discord persona (the reply model): a provider, then a model from its list, or a custom model ID. **Refresh** fetches the list again, for free. A turn only moves from the fast model to the smart one when both use the same provider. In the **key** column, "required" means a key is needed to use that provider; you need a key for just one provider, not for all of them. When you choose a provider for Fast in **General** and Smart's provider has no key, Smart switches to it too, with the same model.

| provider | key | what Connor can't use there |
|---|---|---|
| Anthropic | a key | |
| DeepSeek | required | the provider's own tool search (Connor uses its own), fetching web pages; images on `deepseek-v4-pro` |
| OpenRouter | a key, or **Sign in with OpenRouter** | depends on the model: the picker says when the model's list entry rules out images or tools |
| OpenCode Go | required | web search, fetching web pages; the provider's own tool search (Connor uses its own), except for models the list marks as having it |
| OpenCode Zen | required | the same as Go |
| Kimi (Moonshot) | required | web search, fetching web pages, the provider's own tool search (Connor uses its own). This API serves the K3 models only |
| MiniMax | required | web search, fetching web pages, the provider's own tool search (Connor uses its own). This API serves two models, and has no free check |
| Ollama | none locally; a key for its cloud | web search, fetching web pages, the provider's own tool search (Connor uses its own) |
| LM Studio | none | web search, fetching web pages, the provider's own tool search (Connor uses its own) |

Where the provider has no tool search of its own, Connor runs one: each message carries the everyday tools plus a search tool, and the rest load when the model searches for them. That costs one extra round trip when a tool has to be found, and far fewer tokens per message (about 6.9k instead of 38k with a large tool catalog). Without web search, web search is off for that provider, whatever the General tab's switch says, and the General tab says so.

**OpenCode Go** is a monthly plan that OpenCode designed for coding agents, and it watches for traffic that doesn't look like that. A voice assistant isn't its typical use, so use it knowing that. **OpenCode Zen** is pay as you go, and is what OpenCode points scripts and integrations to; its free models only work inside OpenCode. Both take a key from the OpenCode console. There's no sign-in for them, and Connor never reads OpenCode's own credential files.

**Sign in with OpenRouter** opens your browser, and OpenRouter creates a key for Connor, stored in Credential Manager like any other. You can see and revoke it on OpenRouter's Keys page.

The General tab's usage box names each provider. OpenRouter and OpenCode rows show what they reported a call really cost. Anthropic and DeepSeek are estimates at list prices. Other providers aren't priced.

## Using it

| | |
|---|---|
| Talk (keyboard) | **Ctrl+Shift+Space**. Change it in the Advanced tab, under Bindings. |
| Talk modes | Set in Voice → Listening mode. **Hold** is push-to-talk. **Toggle**: press to start, press to stop. **Continuous**: press once; Connor listens until you stop talking, answers, and stops listening. You can talk over its reply. Press again before you speak to cancel. **Voice activated**: the mic stays open and Connor only hears what follows the wake word; the key activates it without the wake word. It needs Whisper, either Parakeet or Browser speech. **Detection method** picks what hears the wake word: Transcription, the default, or microWakeWord (see below). |
| Thinking sound | A soft blip plays if Connor takes longer than about 0.9 s to start answering. You can turn it off in the Voice tab. |
| Talk (VR) | Use the SteamVR action **Talk**. You can rebind it in SteamVR (see `docs/vr-bindings.md`). |
| Stop speaking | Press Ctrl+Shift+Backspace or the VR **Stop speaking** action, or start talking again. |
| Hand-frame photo | Make an "L" with each hand to frame something, then pull the trigger or hold still. Connor then waits: ask about the photo by voice within 2 minutes and it goes with your question. If you say nothing, nothing happens, unless you turn on `vr.capture_auto_ask`. |
| Desktop screenshot | Press Ctrl+Shift+F12, or say "look at my screen". |
| Delete captures | The **VR** tab's **Recent captures** lists the photos and screenshots Connor has kept (`data/captures/`). Right-click one, or use its **Delete** button (it shows when you hover over it or tab to it), to erase that picture from the disk. **Delete all captures** erases every one after a confirmation that says how many there are and how much disk they take. There is no undo. A photo still waiting for your question is cancelled. A chat message or card that showed a deleted picture says "Image deleted", and Connor tells you "that capture was deleted" if it is asked to look at one. Only files inside `data/captures/` are ever deleted. |
| Desktop overlay | Answer cards drop down from the top of your screen, the same cards that pop up in VR. Off until you turn it on in the **Overlay** tab, which also sets the position, monitor, size, time, opacity and card kinds, and has a **Test** button. See below. |
| Live transcription | While you talk to Connor, what it heard shows as a small caption with its reply in a card under that, in the headset while you are in VR and on the desktop otherwise. On by default; **Caption** in the **Overlay** tab is Off, What I said, or What I said and the reply. See below. |
| Timers and stopwatches | Say "set a timer for 10 minutes" or "start a stopwatch"; give them names to run several. Stopwatches also pause, resume, take laps, reset and read out their time, and carry on across a restart. A card counts on the chat, the desktop overlay and the VR panel, and says when it was cancelled, finished or reset. To save the headset work, the VR panel's clock reads in minutes rather than seconds (`12 min`); ask for the exact time and Connor says it. The **Memory** tab lists both. |
| Card pictures | Point at a card in the chat for **Copy image** and **Save PNG**, or ask Connor ("copy that card", "send the weather card to a friend"). |
| Right-click | In the main window: **Copy** on selected text; **Cut**, **Copy**, **Paste** and **Select all** in a text box, each enabled only when it can do something; **Copy link** on a link; **Copy image** on a picture. Password fields, like those in the **Keys** tab, offer **Paste** only. Ctrl+C, Ctrl+V and Ctrl+X work as usual. A message in the chat has its own menu, see Chats. |
| Memory | Connor keeps what will matter later (your preferences and dislikes, the people and pets in your life, projects and plans, what you correct) and has it in mind in every chat; the **Memory** tab lists it, says for each fact whether you asked or Connor saved it, and **Forget** deletes one. By default Connor saves such facts **on its own**, without being asked, and when a chat has been quiet for 3 minutes (or after about 12 messages) the Fast model reads it once more for anything missed. Each fact it keeps shows a toast, "Remembered: …", with **Undo**. The switch **Remember things on its own** is in the Memory tab, with the cost: a small fraction of a cent a review at the Fast model's list price (the tab shows the figure for your model and your saved facts), three facts at most. It reads only your own chats with Connor, never Discord messages, and never anything that looks like a password or key. Off: Connor keeps only what you ask it to, and nothing is reviewed. |
| Chats | The **Chat** tab holds one chat at a time. **New chat** keeps the one you have in **Archived** and starts a fresh one; Connor remembers nothing of the old one. **Archived** lists the kept chats: **Open** reads one (nothing in it can change), **Continue this chat** makes it the chat again (the one you had is kept first, and Connor is given the last of its exchanges to carry on from, which costs what any chat's history costs on your next message), **Delete** erases it for good after a question. **Delete this chat** erases the current chat the same way and keeps nothing. Right-click a message for **Delete**: one of yours offers **Delete with Connor's reply** (the first choice) and **Delete this message only**. There is no question for one message; an **Undo** bar stays for about 8 seconds. A deleted message is gone from Connor's database, from what Connor is sent (its whole exchange leaves, whichever half you delete), and from the VR panel and the caption if they are showing it. Memory (what Connor remembers about you, notes and to-dos) is never touched by any of this. The **Memory** tab's **New chat** is the same button. |
| Confirmations | Before Connor acts for you it asks: answer with the buttons, by saying yes or no, or on the VR panel. The **General** tab's **Confirmations** box sets it for PC commands and Discord sends; an MCP server's Confirm and the Permissions of Hermes and the coding agent set it for theirs. See below. |

### Confirmations

- The **General** tab's **Confirmations** box has two rows, **PC commands** (running PowerShell, and closing apps and windows) and **Discord sends** (messages and images Connor sends for you, and starting background Discord when a send needs it). Each is **Off** (PowerShell off, or no Discord sends), **Ask** (nothing happens until you say yes), **Go ahead unless I say no** (it goes ahead by itself after the seconds you set, 2-120, unless you stop it with Cancel, by saying no or stop, or on the VR panel) or **Don't ask**.
- **Don't ask means Connor does it straight away**: no question, no countdown and nothing to cancel. A misheard request, or an instruction hidden in a web page or a message, goes through. It costs you that safety net, so pick it for what you're happy to have happen. Each one is still written to the log, by kind and without what it was.
- A new install starts with **PC commands on Ask** and **Discord sends on Don't ask**. An existing install keeps what it chose: a group that was on Ask stays Ask, Go ahead keeps its seconds, and where two old groups became one row, the stricter of the two wins (Ask over Go ahead over Don't ask). PowerShell and Discord sends that were switched off show as Off.
- **Go ahead after** is the one wait for every row on Go ahead, 5 s by default. **Ask waits** is the one wait for every question, 90 s by default; then it gives up and nothing happens. Hermes, the coding agent and Discord drafts use it too: they no longer have a wait of their own.
- **MCP servers:** each server's own **Confirm** setting (Modules tab: ask for every call, ask unless read-only, or Don't ask) is the only control. A new server starts on Don't ask, and the Add a server form says to pick Ask for a server that can spend money or delete things. foobar2000's playlist questions follow its server's Confirm.
- **Hermes and the coding agent:** each one's **Permissions** setting is the only control for what the agent asks to do, and a new install starts on Allow everything automatically. Starting a coding task and Hermes asking Connor to set a reminder or use a tool that changes something follow the same select (Allow everything automatically = no question); deleting a coding task's session always asks.
- Shutting down or restarting the PC, killing processes, installing or removing modules and MCP packages, and a Discord reply held back because it raises someone's safety always ask, whatever is set here (Don't ask included): they are too hard to undo to go ahead on a timer or without asking.
- When something will go ahead by itself, Connor says what it is about to do and how to stop it, rather than asking a question. The log records each one that went ahead on its own or wasn't asked, by kind, without what it was.

### Transcription caption

- `Listening` shows until there are words. Azure and browser speech show them as you talk, and so does Parakeet GPU with **Live text** on; Whisper and Parakeet show the result when you finish. It stays with the reply, or about 3 s if the reply shows no card (**Advanced** tab, Overlay). If nothing was heard it just closes. Long speech keeps the newest two lines.
- Connor's reply shows in a card under it when it answers something you said, spoken or not, and when it reads out a result by itself, such as a late Hermes result. What you type never shows there. Text arrives faster than it's spoken and you only hear it once, so a long reply is never cut: it goes in pages that fit the card, and the card shows the page Connor is saying now, turning as the speech reaches the next one (a small `2 / 4` shows when there are several). With speech off, or if the voice fails, the pages turn by reading speed instead, about 15 characters a second and at least 3 s each. It stays while Connor speaks and about 3 s after on the last page (the same Advanced setting). Talking again clears both at once, and an interrupted or failed turn closes them. One choice, **Caption** in the Overlay tab, covers the desktop and the headset: Off, What I said, or What I said and the reply.
- It only shows what Connor is allowed to hear. With voice activation nothing shows before the wake word, not even that someone is talking. Speech you send to the VRChat chatbox never shows. Connor never reads it aloud.
- It chooses desktop or headset by the same rule as cards, and it sits beside them: no card ends it, and it never covers a card. On the desktop it hangs under the card, uses the overlay's position, monitor, size and opacity, works with the card overlay off, and is hidden with nothing running when idle.
- In the headset it hangs above your eye line, locked to your view, under Connor's other overlays, and the reply hangs under it, clear of answer cards, notices and subtitles. A wrist panel you are looking at already shows the same text, so it waits, like a card, and when you look away the newest text floats up if it hasn't closed; a card floats for what's left of its time, and never if that has run out. With the wrist fade off they float as usual. Each update is one image, 225 KB, or 737 KB while a reply shows, at most about 4 a second, and nothing runs per frame while it's hidden or showing; while something waits for you to look away, one check a frame and no upload. A long reply is one more image for each page turn, never one per frame.
- **Where the subtitles and the answer cards float** is yours: the **Subtitles and cards** box on the VR tab has a Height, Distance and Size slider for each, a small drawing of the view from the headset (the dashed line is eye level; closer looks bigger) that follows the sliders, and a Reset for each. Height is centimetres above or below eye level, of the subtitles' top edge and of a card's middle; Distance is centimetres in front (40 to 200); Size is a percent of the usual width (50 to 200). They start where they have always been, and whatever is on show in the headset moves as you drag, with no restart. Nothing is drawn per frame for it.

### Desktop overlay

- It never takes a click or the keyboard: the window is click-through over its whole area, can't be focused, and has no taskbar or Alt-Tab entry.
- It stays above other windows, including borderless games. **Games in exclusive fullscreen can't be drawn over**; set them to borderless to see cards there.
- It is hidden with nothing running while no card shows, so it costs games nothing. One card shows at a time: a newer card follows the current one and a short queue waits.
- While you are in VR it sends nothing and whatever was showing goes away; VR pop-ups work as usual. SteamVR running with the headset off counts as desktop: SteamVR's headset activity level has to stay idle or in standby for 30 s. How long a card stays is one setting for the headset and the desktop, **Visible for**, on the VR and Overlay tabs.

### Card pictures

A card becomes a PNG only when you ask: nothing is drawn when a card appears. Connor draws it with the real card renderer in a hidden window, at twice the normal resolution. Files in `data\cache\card_images\` last an hour. The Connor window must be running.

Actions that need your approval show Yes/No in the desktop window and the VR panel, and Connor reads them aloud. You can answer by voice. These actions are:

- sending Discord messages
- calling tools of MCP servers you added (unless you relax it per server)
- PowerShell commands (deleting files goes through these; there is no separate delete action)
- closing apps
- power actions (sleep, shutdown, restart, sign out)
- killing processes

### Colors

The **Colors** box in the General tab holds a preset (Connor's green, amber, blue, red, purple or grey, all dark) and your own colors on top of it: accent, window and panel background, text boxes and chat, text, dim text, title bar, status bar, buttons, lamps, warnings and errors. Each has a color picker, a hex field and a Default button, and **Reset all** goes back to the green. A small preview shows a card and a button.

Colors apply at once, with no restart: the Connor window, the desktop overlay, the VR panel, VR pop-ups, toasts, the caption and subtitles, and card pictures. What is already showing in the headset keeps its colors until it is next drawn. If a text color gets hard to read against what it sits on, the box says so and shows the contrast ratio, but the choice stays yours.

### Speech recognition engines

Choose one in Voice → Speech recognition:

- **Whisper**: runs locally on the GPU.
- **Azure Speech**: cloud recognition with live partials. Needs a key.
- **Browser speech**: the Web Speech API in a hidden Chrome for Testing. It is free, has live partials and needs no key, but the audio is processed by the browser vendor's cloud service (Google).
- **Parakeet**: runs locally on the CPU, with no GPU memory. **English only.** A good choice in VR or a game, and for voice activation. Whisper stays the default: it is faster on a quiet GPU, hears Japanese and other languages, and handles custom names and very loud rooms better.
- **Parakeet GPU**: the same model on the GPU, in a separate process. **English only.** About 10 ms for a short request and almost no CPU, for when a game has the CPU busy. It uses up to 1.7 GB of GPU memory and reserves 7 to 9 GB of system memory while loaded, and gives both back after 10 idle minutes or when another engine is selected. Weaker in crowded noise, and it has no custom word list. **Live text** in the Voice tab, off by default, shows words as you talk by decoding the newest 12 s about once a second. It uses extra GPU while you talk, its cost next to VR isn't measured, and words may change as you go. What Connor acts on is still the full text when you finish. With voice activation it shows only speech known to follow the wake: with Transcription detection that's a request after a pause, not one said in one breath with the wake word.

Parakeet GPU is optional and installs on its own: use **Install** in the Voice tab, or run `scripts\install-parakeet-gpu.ps1`. It is a download of about 3 GB, built here into about 1.3 GB in `tools\nemo-speech\` and `models\parakeet-gpu\`; sizes and SHA-256 are verified. If it can't run, Parakeet on the CPU takes over if it is installed, otherwise Whisper, and a notice says so. Requires an NVIDIA GPU.

Parakeet is not part of the setup either. Use **Install model** in the Voice tab, or run `scripts\install-parakeet.ps1`. It is a download of about 500 MB that takes about 630 MB in `models\parakeet\`; the size and SHA-256 are verified. Until it is installed, or if the language is not English, Whisper is used and a notice says so. It needs no restart after the install. Custom words only correct spelling after recognition on Parakeet; they do not bias it. Live translation and the VRChat chatbox use it for English and Whisper for anything else, and Whisper then stays on the GPU while they run.

The browser is not part of the setup. Use **Install browser** in the Voice tab, or run `scripts\install-webspeech-browser.ps1`. It is a download of about 200 MB that takes about 460 MB in `tools\chrome-for-testing\`; the size and MD5 are verified, and it does not touch any installed Chrome.

Connor still records your selected microphone itself and sends only speech to the browser, so all talk modes work. Until the browser is installed, or if it fails, Whisper is used. Details are in `docs/protocol.md` → "Browser speech engine".

### Speech output voices

Choose one in Voice → Speech output (**Provider**). **Speaking with** under it says who really speaks, and why when that isn't your choice.

- **Azure** and **ElevenLabs**: cloud voices that need a key (ElevenLabs bills by the character).
- **Kokoro**: a natural-sounding voice that runs on this PC, free, with no account and nothing sent anywhere. It is optional and installs on its own: **Install Kokoro** in the Voice tab, or `core\.venv\Scripts\python -m connor.voice.kokoro_install`. It downloads about 370 MB and takes about 450 MB in `models\kokoro\` and `core\.venv`, and wants 800 MB free while it installs. It runs on the CPU only (no GPU), holds about 1.3 GB of memory while it speaks, and lets that go after 10 minutes of silence. A voice picker and **Try** appear once it is installed (the default is Heart); the Rate slider sets its speed. The two model files are checked against pinned SHA-256 values, and a file that doesn't match is deleted, never used. If it can't start, the Windows voices speak. **Remove** deletes the files and the packages the install added.
- **Pocket**: character voices on this PC, free, with no account and nothing sent anywhere. Pocket TTS by Kyutai runs on the CPU; it is optional and installs on its own (**Install Pocket** in the Voice tab). It downloads about 430 MB, takes about 1.2 GB on disk, uses no GPU, and holds about 1 GB of memory while it speaks. It speaks the built-in Alba voice, and any Pocket voice package you import (`.connorvoice`, made by the voice trainer). The first reply after a start, or after 10 minutes of silence, is spoken by the next voice while Pocket loads.
- **GPT-SoVITS**: character voices that sound like the person they were trained on, on this PC, free, with no account. It is optional and installs on its own (**Install GPT-SoVITS** in the Voice tab, or point Connor at an existing install). It downloads 8.2 GB, takes 14.1 GB on disk, and wants 23 GB free while it installs. It needs an NVIDIA card and about 1.9 GB of video memory while it speaks; the **In VR** box in the Voice tab says whether it may speak while SteamVR is connected (when off, Pocket speaks instead, so the video memory stays with VR). It speaks only a voice package you import.
- **Windows voices**: the voices that come with Windows (SAPI 5, such as David and Zira). Always there, no key and no download, plainer than Kokoro.

**It always has a voice.** If the one you chose has no key, isn't installed or fails, the next speaks: Azure or ElevenLabs, then Kokoro if it is installed, then the Windows voices. A character voice goes down its own order: GPT-SoVITS, then Pocket, then Kokoro, then the Windows voices. A free choice never falls back to a paid one: Kokoro goes to the Windows voices, not to Azure, and a character voice never goes to a paid voice either. A reply stays with the voice that took over. A notice says when one takes over, and an error plays the error sound; nothing is read out as an error. A new install with no key therefore speaks with Kokoro once it is installed, and with the Windows voices until then, and when Kokoro finishes installing with nothing else able to speak, it becomes the choice. A working Azure or ElevenLabs choice is never changed.

Licences, also shown before you install: Pocket TTS by Kyutai, code MIT, model CC-BY-4.0; GPT-SoVITS MIT (RVC-Boss). The Kokoro-82M voice model is Apache-2.0 and kokoro-onnx, which runs it, is MIT. Installing also downloads phonemizer and espeak-ng (both GPL-3.0) from PyPI into Connor's own `core\.venv`. Connor doesn't ship or bundle any of it; your PC fetches it from PyPI and GitHub. Details are in `docs/protocol.md` → "Speech output voices".

### Wake word detection

Voice activation has two detection methods, in Voice → Listening mode:

- **Transcription**, the default: the speech engine hears everything and looks for the wake word. It follows any name and had no false wakes in testing.
- **microWakeWord**: a 62 KB model hears the wake word by itself, with no transcription check. Nothing is transcribed until it fires, it reacts about 0.7 s sooner, and it uses about 1 % of a core. Your request then goes to your speech engine as usual.

The trade-off, from `data/research/wakeword.md`: around talking, expect about 5 false wakes an hour at the default cutoff of 0.9, and whatever is said next then goes to Connor as a request. It catches about 6 in 10 of a bare "Connor" and 19 in 20 of "Hey Connor". Moving the cutoff in the Advanced tab trades one against the other. The name at the end of a sentence isn't caught, and these figures come from mostly synthetic voices, not yours.

The model knows only "Connor" and "Hey Connor". With any other wake word or assistant name, Connor says so and uses Transcription. It's also how Voice activated runs with Azure as the speech engine: the model listens on this PC and Azure hears only the request. With no second check, a false wake sends whatever is said next to Azure too. The model was trained on data licensed for non-commercial use, so treat it as personal-use.

Whisper loads `int8_float16` on the GPU, which uses about half the GPU memory of `float16` at the same speed, and `int8` on the CPU (the CPU can't load the first). The compute type is no longer a setting. The model and the device (CUDA or CPU) are in the Advanced tab; if CUDA can't load, Whisper falls back to the CPU and says so.

### Live translation engines

Choose one in Modules → Live translation → Translation engine. The VRChat chatbox has the same choice. Azure stays the default for live translation.

| Engine | Where it runs | GPU memory, on top of Whisper | Disk | Good to know |
|---|---|---|---|---|
| **Azure Speech** | Cloud | none | none | Hears and translates in one service, and shows translated words while someone is still talking. Needs the Azure key. |
| **Whisper + Gemma 4** | This PC | 1.6 GB | 3.1 GB | Nothing leaves the PC. Better on casual chat and slang. The recommended local engine. |
| **Whisper + TranslateGemma** | This PC | 2.6 GB | 2.4 GB | Nothing leaves the PC. More formal, and misreads some short casual lines. |
| **Whisper + your fast model** | Whisper here, the translation by the Fast model from General | none | none | Best with slang, about a second per line. Billed by the line on a paid provider; a local server is free but slower. |

The local engines show the original words while someone talks, and the translation when the line ends. With From set to Auto-detect they choose between the languages you list and the target language; each extra language leaves more room for mistakes on noisy audio.

The local models are not part of the setup, and Connor runs fine without them. Each has its own **Install** in the Translation engine box, or run `core\.venv\Scripts\python -m connor.translate.install gemma` (or `translategemma`) from `core\`. They go into `tools\translate\`, with the download size and SHA-256 hashes checked. Gemma 4 is unsloth's Q4_K_M GGUF of Google's Gemma 4 E2B. TranslateGemma is mradermacher's Q4_K_M GGUF of Google's TranslateGemma 4B, and using it is subject to the [Gemma Terms of Use](https://ai.google.dev/gemma/terms). A translator's process holds GPU memory only while translation runs, ends when it stops, and also ends after 5 quiet minutes; the next line then waits for it to load. Only one local model runs at a time, and switching frees the other's GPU memory. The process can't outlive Connor.

The saved engine `local` becomes `gemma` once, on the first start after the upgrade. Azure and Whisper + your fast model stay as they are.

## Discord persona and background client

These belong to the Discord module (Modules tab).

- **Discord tab** (it was Discord Setup): at the top, **Answer my Discord messages** (the one switch), the Pause buttons (15 min, 1 h, until resumed) and the background client; then **People Connor answers**, the voice that answers on Discord, what is held for you and what was done.
  1. Import your message logs: JSON, TXT, or Discord's data package.
  2. Teach your voice how you text, in the Voices tab (select You). Any other voice can be taught from someone else's messages the same way (Teach it from messages, on that voice).
  3. Add friends.

  Connor answers a friend as you, unless you untick Answers on their row. Chat's Discord sub-tab has a **Pause replies** button too. The tuning (reply model, effort, delay) is in the Advanced tab.
- **Voices tab (core, works with the module off):** pick who Connor sounds like, and make the voices. Which voice answers on Discord is chosen in the Discord tab (**On Discord, Connor answers as**): yours, Connor's own, or any voice you add. Write how a voice talks in one text box, paste a long description with New from text, or import a character card with New from file, and Connor makes a short version of it by itself a few seconds after you stop typing, which stays cheap in the prompt cache (one call to the Fast model, priced by the size of the text, and the Voices tab shows the figure for each voice; a short text needs no call; you can turn it off in Advanced). Each voice shows who uses it and its state, and can have its own spoken voice. On You, Teach it how I text imports your messages and builds your texting profile. On any other voice but Connor, Teach it from messages imports someone else's messages into that voice and builds its text from them: one call to your Smart model, which sends those messages to its provider, so it asks first and states the cost. Next to Build, Effort chooses how much work a build puts in, remembered per voice: Quick (one cheap call to your Fast model with a third of the messages), Normal (the build as it has always been) or Thorough (your Smart model reads up to four times as many messages in four parts and writes the text from its notes: several times Normal's cost, which the box states before it starts, and Cancel stops it between parts). A friend or a group can have their own voice in the Discord tab. How much of a voice goes to a friend or a group (Automatic, the short version, or the full text with example lines) is set per voice in the Advanced tab, with a note saying what that really sends; Connor and Discord keep their own Send, example counts and note there too. A voice changes wording only: confirmations, honesty about being an AI and every other rule stay. A character can say its own name on Connor, while the wake word and labels stay Connor's. Nothing changes until you pick something else. Connor ships no characters. See `docs/discord-persona.md`, "Profiles".
- **Auto-replies:** a per-friend toggle. Friends with auto-reply on always get a reply sent automatically; a friend listed with it off is not answered. Nothing is escalated to you except the safety hand-off below (Safe mode): on plans and money the reply stays non-committal, on serious topics it stays short and kind, and if a friend sincerely asks whether this is a bot, it says Connor is answering. There are no quiet hours and no hourly limit on replies; only a failed send turns a reply into a draft, and a pause stops replies altogether. Jokes are read as jokes, and in Safe mode help is mentioned at most once.
- **Persona safety** (Advanced tab, "Discord persona"): two modes. **Safe mode**, the default, keeps the safety hand-off: the one exception to "always gets a reply". A reply about someone's safety (self-harm, being in danger, a crisis line or emergency services) is never sent in your name, in a DM or a group: you get a draft and an urgent alert, and for 30 minutes nothing more on that topic goes out to them. Ordinary replies carry on. **Unfiltered** treats dark humour and death jokes as normal banter, never brings up crisis lines, emergency numbers, safety check-ins or mental-health advice, and never goes back to an earlier topic once the chat has moved on: no hand-off, no holds, no keyword guard. Unfiltered was added at the owner's request. Switching either way clears any holds. See `docs/discord-persona.md`, "Persona safety".
- **Clear context:** if the persona keeps coming back to something from earlier, press **Clear context** in that chat in the Discord sub-tab (twice), or ask Connor to "clear the context with" a friend. From then on it reads nothing older in that chat; the history itself stays.
- **Cards to friends:** the persona can send a picture of a recent card when a friend asks for that information, under the same draft and auto-reply rules as any reply. It may pick weather, translations, fact checks, sources and images, plus any module's card unless the module marks it private (coding tasks, Discord drafts and live translation are), and the picture is drawn when it is sent. Asking Connor yourself (`discord_send_image`, source `card`) works for any card and asks you first, as for any image.
- **Background client:** tick **Start it with Connor** under the background client in the Discord tab (`modules.discord.bridge = "background"`). Connor then runs **the Discord you pick next to it on a hidden desktop** and reads and sends through it, so your own Discord window and your game keep focus. Pick one you don't use yourself: **Stable** (the default), **PTB** or **Canary**, from the ones installed; the others are at discord.com. If the one you picked is already open as your own client, Connor leaves it alone and tells you to pick another. Each has its own login, so log in once to the one you picked with **Show window** (`discord_bridge.show`). This is the only way Connor sends on Discord — it never types into your own Discord window; if the background client is off, Connor asks before starting it.
- **More detail:** see `docs/discord-persona.md`, `docs/discord-bridge.md` and `docs/discord-bridge-internals.md`.
- **Discord's terms:** automating a user account is against them. The bridge keeps the footprint minimal (no token, no client modification, no direct calls to Discord's servers), but the risk is not zero.

## SteamVR safety

- Connor never starts SteamVR. It connects only after SteamVR is already running.
- "Launch with SteamVR" is opt-in, in the VR tab.
- `tools/steamvr-sandbox/` contains a headless, isolated SteamVR test setup that uses its own config folder. Read its README before running it.

## Layout

```
app/        Electron: main/ (process + VR frame bridge), renderer/ (desktop UI), vrpanel/,
            overlay/ (desktop overlay page, offscreen card page)
core/       Python package `connor` + tests (core\.venv is the private venv);
            optional features in core/connor/modules/<id>/ (UI in app/renderer/modules/<id>.js)
modules/    installed user modules, one folder per module
modules-dev/ workspace for writing modules: generated AGENTS.md, template/ (git-ignored)
vr/         SteamVR action manifest, default bindings, .vrmanifest
docs/       protocol.md (wire contract), modules.md (writing modules), ui-design-system.md,
            discord-persona.md, discord-bridge.md, discord-bridge-internals.md, vr-bindings.md
scripts/    setup.cmd, start-connor.cmd, core-dev.cmd, devclient.py, connor_mcp.py (what Hermes starts to reach Connor)
tools/      steamvr-sandbox (headless test environment); mcp/ = Connor-private MCP server installs (git-ignored)
models/     downloaded speech models (git-ignored)
data/       settings, sqlite, captures, logs (git-ignored)
```

## Development

- Changing the code? Read [AGENTS.md](https://github.com/Frosty704/Connor/blob/main/AGENTS.md) first: the checks to run and the rules to follow.
- Run only the core with `scripts\core-dev.cmd`, then attach the UI with `app\node_modules\.bin\electron.cmd app --attach`.
- Send commands to a running core with `core\.venv\Scripts\python scripts\devclient.py status.get`.
- Build the release (`core\.venv\Scripts\python -I -X utf8 scripts\dev\release.py`, after a commit and a version bump): it writes `dist\Connor-<version>.zip` and `dist\Connor-Setup-<version>.exe`. The installer needs Inno Setup 6.6 or newer (`winget install JRSoftware.InnoSetup -e --silent`) and its sources are in `installer\` (not in the zip). `--installer-test --out <folder>` builds a stub installer with its own AppId and one small package, for trying Setup without touching a real install.
- Run the tests from `core\` with `.venv\Scripts\python -m pytest`. Add `-m live` for tests that call real network services. The tests are in a git checkout of the project, not in the release zip.

## License

Connor is under the [MIT License](LICENSE). Three things in this repo have their own terms:

- The Silkscreen font in `app/assets/fonts/`: SIL Open Font License 1.1 (`Silkscreen-OFL.txt` beside it).
- `core/connor/voice/parakeet_gguf.py`, adapted from NVIDIA's NeMo-Speech.cpp: Apache License 2.0 (its license and notice are in `licenses/`).
- The wake word model, `core/connor/voice/wakeword/connor_snap1.tflite`: trained on data licensed for non-commercial use, so personal use only. It isn't covered by the MIT License.

Voices, speech models and packages that Connor downloads later come with their own licenses.
