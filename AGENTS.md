# Working on Connor

Connor is a personal voice assistant for Windows that works on the desktop and inside SteamVR. A Python core does the reasoning, voice, VR and tools, and an Electron app draws the UI and talks to it over a localhost WebSocket.

The code is the authority. When a doc disagrees with it, fix the doc.

## Parts

- `core\`: Python 3.11 package `connor` and its tests. Optional features are in `core\connor\modules\`.
- `app\`: Electron app; the desktop UI is `app\renderer\`.
- `vr\`: SteamVR action manifest and controller bindings.
- `scripts\`: setup, launchers and probes; developer tools are in `scripts\dev\`, each explained at the top of its file.
- `installer\`: the Windows installer's sources.
- `docs\`:
  - [protocol.md](docs/protocol.md): the contract between app and core, and between services
  - [modules.md](docs/modules.md): writing a module
  - [ui-design-system.md](docs/ui-design-system.md): UI style for the window and VR panel
  - [vr-bindings.md](docs/vr-bindings.md): VR controls and bindings
  - [discord-persona.md](docs/discord-persona.md): answering Discord DMs in your style
  - [discord-bridge.md](docs/discord-bridge.md): the background Discord client
  - [discord-bridge-internals.md](docs/discord-bridge-internals.md): how that client is built

More in the README's [Layout](README.md#layout).

## Run it from a clone

You need Windows 10 or 11, Python 3.11 and Node.js 22.12 or newer.

1. `scripts\setup.cmd` installs into `core\.venv` and `app\node_modules`.
2. `scripts\start-connor.cmd` starts Connor. Add a model provider key in its Keys tab.
3. To run the core in a console instead: `scripts\core-dev.cmd`, then `app\node_modules\.bin\electron.cmd app --attach`.

**Demo mode** shows the UI with sample data and needs no keys or core: `scripts\start-connor.cmd --demo`.

## Before a change is done

From the repo root:

| Check | Command |
|---|---|
| Tests, at low priority (all of them take about 12 to 17 minutes) | `core\.venv\Scripts\python -I scripts\dev\test.py` |
| Some test files | `core\.venv\Scripts\python -I scripts\dev\test.py tests\test_version.py` |
| UI control checks, in demo mode, offscreen | `core\.venv\Scripts\python -I scripts\dev\demo.py check` |
| `append()` mistakes in the app | `core\.venv\Scripts\python -I -X utf8 scripts\dev\append_check.py` |

- `test.py` and `demo.py` **exit 0 even when something fails**. For tests, read the `exit` line and failures; for the demo, the passed and failed counts.
- To run pytest directly, from `core\`: `.venv\Scripts\python -m pytest -m "not live"`.
- **Live tests** (`-m live`) make real network calls with your keys and can cost money. If you override pytest's `addopts`, keep `-m "not live"`.
- `demo.py shot general` saves a screenshot of one tab to `data\research\shots\`. Look at it after UI changes.
- Check that a new test can fail: break the code on purpose and see it go red.

**Not for contributors:** `publish.py` and `wiki_lint.py` need the maintainer's own files, and `release.py` is for cutting releases. `status.py`, `restart.py`, `toolsearch_report.py` and `persona_bench\` read a real install's `data\` (`restart.py` also restarts it). `live_toolsearch_check.py` spends real money unless given `--dry`. `gsv_check.py` and `check_voice_pickles.py` need separately installed or trained voices.

## Rules

- **Never start SteamVR**; Connor only attaches. Starting it takes over the headset and GPU. This includes `tools\steamvr-sandbox\`, which needs the user's permission.
- **Core never imports a module package** (`connor.modules.<id>`), so any module can be turned off or removed. See `docs\modules.md`.
- **Permission and privacy settings stay in plain view, never in Advanced**, so people can see what Connor may do. The one existing exception is Persona safety.
- **Paid features state their cost in the UI**, so nobody spends money unknowingly.
- **Speech never reads out filenames, IDs or error codes.** They're noise aloud: show them as text, with a sound for errors.
- **No personal data** (names, IDs, keys, message text) in code, comments, tests, demo data, docs or commit messages. The repo is public; use made-up examples.
- **Tests use stub model clients.** A real one costs money, and passing `None` can fall through to it.
- **Installs stay inside the Connor folder** (`core\.venv`, `app\node_modules`, `tools\`, `models\`), so nothing global changes.
- **UI follows** [docs/ui-design-system.md](docs/ui-design-system.md), so new screens match.
- **The version lives in four places:** `core\connor\__init__.py`, `app\package.json`, `app\package-lock.json` (2 lines) and `app\renderer\demo.js` (the demo's `hello` messages). `core\tests\test_version.py` checks only the first three.
- **Contributions are under the [MIT License](LICENSE).** Code or assets copied from elsewhere need a compatible license, their notice kept, and a line in the README's [License](README.md#license) section.

## Windows and shell traps

- Call `npm.cmd`, not `npm`: PowerShell may block the `.ps1` shim.
- PowerShell mangles inline Python with quotes or braces. Write a script file.
- Line endings vary between files (LF, CRLF, mixed). Edit in place; don't rewrite whole files from a script.
- Native `Element.append()` prints a bare `null` or array as text. The app's `h()` helper accepts them.
- To syntax-check a renderer file, copy it to a `.mjs` file and run `node --check` on it.

If `AGENTS.local.md` exists, read it too: it's your own notes for your own PC, and git ignores it.
