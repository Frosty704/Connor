# Connor UI design system

Handoff for recreating or extending the Connor UI: the Electron desktop window (`app/renderer/`) and the
offscreen VR panel (`app/vrpanel/`). Both load the same `app/renderer/theme.css`. Everything here
comes from the current code. If this doc and the CSS disagree, the CSS is correct, so update this doc.

> The user's brief: *"older 2000's retro themed, basic CSS/HTML style, but still modern. Dark mode and
> green. Stray away from the generic AI neon look."*

---

## 1. Design intent

**Inspirations and what we took from each**

| Source | What we borrowed |
|---|---|
| Windows 2000 / XP-classic property sheets | 2-px bevels drawn with inset box-shadows, a tab strip on a raised panel, `fieldset`/`legend` group boxes with an etched line, push buttons whose label moves 1 px when pressed, a dotted focus rectangle, sunken input wells, a listview with raised sticky headers, a status bar of sunken cells, a size grip, Marlett caption glyphs, and "?" / "!" message-box icons. |
| Winamp-era skins | The dark skin, pixel-font titles (Silkscreen), round LED lamps, segmented meters (blocks with gaps), and the 2×2 checkerboard dither for latched toggles and scrollbar tracks. |
| Early-2000s forums | The chat transcript is laid out as a forum thread: an author column (pixel-font name, time, source), a post body, alternating row tints and "Earlier" / "Now" divider rows. |
| 80×15 "antipixel" / 88×31 badges | Two-tone `.badge` (`<b>`label`</b><i>`value`</i>`) in the title bar, toolbars and tool lines. |
| CRT phosphor | The app icon is a 16×16 sprite of a little terminal with a green "C". The accent green is "phosphor", not neon. |

**Avoided on purpose:** neon glow (`text-shadow`/`box-shadow` blur), glassmorphism and `backdrop-filter`,
big gradients, pill or rounded buttons, soft drop shadows, emoji used as icons (weather emoji from the core
is only a *hint* that picks a pixel icon), smooth animation, and purple/cyan "AI" palettes.
The header comment in `theme.css` says it: *no glow, no glass, no big gradients, no pills. Bevels everywhere.*
Green is the default; the owner can choose other colors for themselves (section 2, Color customization). Everything else here holds whatever the colors are.

**Allowed exceptions** (keep them this small):
- Horizontal caption gradients on the title bar, `.dialog > .caption` and the VR `.vhead`. These copy the Win2k
  active-caption look.
- `border-radius` in only four places: tabs (`3px 3px 0 0`), the overlay island and its transcription caption (the same tab upside down, `0 0 3px 3px`), lamps (50%) and radio buttons (50%). Nowhere else.
- Two animations: the blinking text caret in desktop chat (`steps(1)`, so it is a hard on/off), and the overlay island's drop and retract, which the caption shares (transform and opacity only, the owner's request). The VR panel has **no** animation.

---

## 2. Color palette (`theme.css :root`)

| Variable | Hex | Role |
|---|---|---|
| `--bg0` | `#121612` | Deepest background (html/body). Also the Electron `backgroundColor` of both windows, so there is no white flash. |
| `--bg1` | `#1a1f1a` | Window body; disabled-input background. |
| `--panel` | `#20271f` | Property-sheet panel, buttons, tabs, dialogs, cards. **The main surface.** |
| `--panel2` | `#1c221b` | Secondary panel (`.note`, `.partial`, chips, VR toasts). |
| `--field` | `#0d110d` | Sunken wells: inputs, transcript, tables, log, meters. |
| `--text` | `#b9d6ad` | Body text. |
| `--text-hi` | `#d8ecce` | Emphasis: input text, active tab, titles, the user's chat text. |
| `--text-dim` | `#7d9872` | Secondary text: hints, timestamps, labels in kv tables. |
| `--accent` | `#8fc97a` | Phosphor green: legends, h1-h3, links, lit lamps, the bot name, meter fill, glyphs in SVG arrows/checks. |
| `--border` | `#5e8f4e` | Badge left half, list bullets, the empty-transcript pixel title. |
| `--sel` | `#2f5a2a` | Selection: `::selection`, selected table row, current voice. |
| `--hi` | `#3d4d3a` | Bevel outer light (top-left of raised). |
| `--hi2` | `#2b3628` | Bevel inner light; etched-line light. |
| `--lo` | `#070a07` | Bevel outer dark (bottom-right of raised), 1-px outlines, dividers. |
| `--lo2` | `#0f140f` | Bevel inner dark. |
| `--red` | `#c86a5c` | Error lamp/meter, price down, sparkline down. |
| `--red-bg` | `#3a1c18` | Error note/infobar/post background (text `#ebb3a8`). |
| `--amber` | `#c9ad5e` | Warn lamp/meter, tab alert marker, timer DONE, "recording" hotkey. |
| `--amber-bg` | `#352d16` | Warn note/infobar/toast (text `#e3cf96`). |
| `--ok-bg` | `#1f3a1b` | OK state background (also used by `.sb.handsfree`). |

**More variables in the same `:root`** (reuse them, don't invent new colors; a new color is a variable plus a row in `TOKENS` in `theme.js`):
- Surfaces that equal `--panel` today but can differ: `--window`, `--statusbar-bg`, `--btn-bg`.
- Lamp/msgicon bevels: on `--lamp-on`/`--lamp-on-hi`/`--lamp-on-lo` (`#8fc97a`, `#c6e8b6`, `#4d7a40`), message icon `--accent-hi`/`--accent-lo`, warn `--amber-hi`/`--amber-lo` (`#ecd897`, `#806a2a`), err `--red-hi`/`--red-lo` (`#eba79b`, `#7a3328`). The unlit lamp is `--lamp-off` (`#1f281d`).
- Caption gradients: title bar `--title-a → --title-b 45% → --title-c` (`#26501f`, `#13280f`, `#050805`); dialog `--caption-a → --caption-b` (`#24481f`, `#070a07`); inactive window `--title-off-a → --title-off-b` (`#2c352b`, `#161b16`).
- Card/toast caption `--card-cap` (`#23361f`); warn and error toast captions `--warn-cap`, `--err-cap` (`#4c4020`, `#55241e`); finished and resolved captions `--cap-done`, `--cap-resolved` (`#262c25`, `#2a312a`).
- Row tints: zebra `--row-alt` (`#151a15`), hover `--row-hover` (`#1b241a`), grid line `--row-line` (`#141914`), divider `--row-band` (`#111611`), post author column `--post-author` (`#161c16`), user post `--post-user` (`#121712`), bot post `--post-bot` (`#151b15`).
- Danger button text `--danger-text` (`#e0a399`); visited link `--link-visited` (`#a2bf8f`); placeholder `--placeholder` (`#4f6448`).
- Dither pairs: toggle on `--btn-bg`/`--toggle-dither`, latched talk `--talk-a`/`--talk-b` (`#1d2e19`, `#182516`), scrollbar track `--panel`/`--bg0`.
- Verdict stamps: `--v-true-bg`, `--v-false-bg`, `--v-mixed-bg`, `--v-none-bg` (`#3f6f33`, `#7d3a31`, `#7a6a30`, `#3b4438`), each with its `-text`.
- Pixel arrows and the checkmark: `--svg-up`, `--svg-down`, `--svg-left`, `--svg-right`, `--svg-select`, `--svg-check`, whole `url(...)` values, because `var()` can't reach inside a data: image.

**Literals that stay, each for a reason:**
- Pixel weather palette in `cards.js`: `Y #c9ad5e`, `W #8a9f82`, `B #7fa9a0`, `S #d8ecce`, `M #b9c79a`. A sun is yellow in any theme.
- `.card .qr` is white: a QR code must scan.
- The dim scrims of the lightbox and the VR confirm (`rgba(4,6,4,.82)`, `.78`), and the white and black of a verdict stamp's bevel.
- The app and tray icons (PNG), `backgroundColor: '#121612'` of the windows (dark enough in front of any theme; main has no theme yet when they open), and the dev backdrop in `overlay.css`.
- In VR: the polaroid's paper, the flash, the viewfinder brackets' white and their tint from `runtime.py`, and the dashboard's `app_icon`, drawn once at registration.

A test (`core/tests/test_theme.py`) fails on a new hex literal in the CSS files, `cards.js` or `chat.js`.

### Color customization (`theme.js`, `settings.ui.theme`)

The rule "retro 2000s, dark, green" is the **default** look. Colors are the owner's explicit exception for what they choose themselves, and nothing else may depart from the default. The rest of the brief still holds for every preset: **no neon, no glassmorphism, no emoji icons, no placeholder example text**, and all of them dark and readable. New presets follow it, and a test checks each is dark, unsaturated enough and over the contrast floors.

- **Settings:** `ui.theme = {preset, overrides}` (`connor/config.py`, `connor/theme.py`). Presets: `connor` (default), `amber`, `blue`, `red`, `purple`, `grey`. Overrides are `element → "#rrggbb"`. The model normalizes hex and drops what's bad, because one refused value in a core section sends the whole file to `.bad.json`. `theme.js` does the same again, so a bad value reaches neither CSS nor PIL.
- **Elements**, in the owner's words: Accent, Window background, Panel background, Text boxes and chat, Text, Dim text, Title bar, Status bar, Buttons, Lamps, Warnings, Errors. Window follows the panel, Status bar follows the window, Buttons follow the panel and Lamps follow the accent, until each is set.
- **Tokens:** every color variable names the element it belongs with (`TOKENS`). `shift(color, seed, to)` moves it the way the element moved, in hue, saturation and lightness. While the element is Connor's own, it returns the color untouched, so the default can't drift by a rounding. An element's own variable gets exactly the chosen color.
- **One table, three languages:** `theme.css :root` holds the default values, `theme.js` the tokens and presets (a JSON block), `connor/theme.py` the presets and PIL colors. `test_theme.py` compares all of them and runs `theme.js` under node against the Python math.
- **The default sets nothing:** on Connor's colors `applyTheme` clears the page's inline variables, so the CSS files are the look, as they always were.

**What each surface does on a change.** `applyTheme` compares first, so a settings event about something else costs nothing anywhere.

| Surface | How it hears | On a change | Cost |
|---|---|---|---|
| Desktop window | its own `settings` | sets the variables | one style recalculation |
| VR panel | its own `settings` | sets the variables, with its own brighter `--text` and `--text-dim` | one repaint, so **one 5.2 MB frame** per saved change; nothing per frame after that |
| Desktop overlay | Electron main, `{type:"theme"}` over IPC | sets the variables if the page is loaded, else on load | no window is made or shown for it |
| Card PNGs | main passes it with the next card | nothing until a card is drawn; the core's PNG cache keys on the colors | none until asked |
| VR toasts, pop-up cards, caption, subtitles (PIL) | `theme.activate` from `settings.on_change` | swaps module globals once and **draws nothing**; the next image drawn has the colors | no frame, no upload; what is showing keeps its colors until it's next drawn |

Dragging in the color picker previews in the desktop window only; letting go saves. So a drag never streams panel frames into the headset. PIL's level colors were always brighter than the CSS ones (`#e0c060` beside `--amber`), and they follow the chosen color rather than copy it.

Before settings arrive, which can be seconds while the core starts, the desktop window and the panel apply the colors of last time from `localStorage` (`connor.theme`), so a chosen theme doesn't open green.

**The Colors box** is a full-width `fieldset[data-sec=colors]` in the **General** tab, below the two columns (`tabs/colors_box.js`). General because this is a plain-view choice of how Connor looks, with a preview and a row per element; Advanced draws single tuning knobs from the schema, and a person doesn't look there for this. `.colortop` holds `Preset:` (`select[data-preset]`), **Reset all** (two clicks) and `.colorpreview`, a real `.card`, buttons and lamps. `.colorgrid` is two columns of `.colorrow[data-el=<element>]`: label · `input[type=color]` · `.colorhex` · Default, disabled until there's an override. Another preset keeps your own colors. Below, `.note.warn.colorwarn` lists text colors under a contrast floor in plain words with the ratio (4.5:1 for text, 3:1 for warning and error colors, which are mostly icons and lamps). It warns and never blocks.

**Contrast (WCAG ratio):** text on panel 9.7, text-hi on field 15.2, accent on panel 7.9, text-dim on panel 4.8
(AA for body text, so never go dimmer for real content), amber on panel 7.0, **red on panel 4.1** (fine for
large/bold or icons, but use `#ebb3a8` on `--red-bg` for error *text*), warn text on amber-bg 8.9, error text on
red-bg 8.5, text-hi on `--sel` 6.4. The placeholder `#4f6448` on field is only 2.9, so it is deliberately faint and
nothing important may live in a placeholder. VR raises `--text` to `#c8e2bc` (11.0) and `--text-dim` to `#8eaa83` (6.0) because the panel is viewed through headset optics.

---

## 3. Typography

| Token | Stack | Use |
|---|---|---|
| `--ui-font` | `Tahoma, Verdana, "Segoe UI", sans-serif` | All chrome: buttons, forms, tabs, status bar. |
| `--read-font` | `Verdana, Tahoma, sans-serif` | Reading text: chat posts, cards, the composer, the VR body. |
| `--mono` | `"Lucida Console", Consolas, "Courier New", monospace` | Numbers (`td.num`, slider values), clock, log, tool lines, confirm detail, paths, hotkeys, OCR. |
| `--pixel` | `"Silkscreen", "Lucida Console", monospace` | Headings, the app name, badges, card kind labels, status-bar lamp labels, post author names, big VR buttons. **Always uppercase** (`text-transform: uppercase` or `.pixel`). |

- **Silkscreen** (Regular 400 + Bold 700) is in `app/assets/fonts/Silkscreen-{Regular,Bold}.ttf` and licensed under
  SIL OFL 1.1 (`app/assets/fonts/Silkscreen-OFL.txt`, © 2001 The Silkscreen Project Authors). It is declared
  with `@font-face` at the top of `theme.css` using `url("../assets/fonts/...")`. The path is relative to theme.css, so it works from both
  `renderer/` and `vrpanel/`. The CSP allows `font-src 'self' file: data:`. Keep the OFL file next to the TTFs.
- Silkscreen is a bitmap-style font, so use it only at **multiples of 8 px** (8, 16, 24, 32, 48) so it stays crisp. Use `font-weight: 400`
  (h1-h3 reset bold to 400). The `letter-spacing` is 0 normally, 1 px for the title-bar name and 2 px for the VR name.
- `-webkit-font-smoothing: none` is set on body for the crisp 2000s rendering.
- **Sizes**

  | | Desktop | VR panel |
  |---|---|---|
  | `--fs` (UI) | 11px / 1.35 | 22px / 1.4 |
  | `--card-fs` | 12px / 1.45 | 22px |
  | `--pix-fs` | 8px | 16px |
  | Chat / composer text | 12px / 1.5 | answer 26px / 1.42, utterance 24px |
  | Hints, timestamps | 10px | 18-20px |
  | Pixel titles | 16px (title bar, talk button) | 32px name/footer, 48px confirm Yes/No |

- Card internals are sized in **em** so the VR panel can scale them all by changing `--card-fs`.
- There are no small-caps. "Label" text uses the pixel font in uppercase (`.pixel`, `.kind`, `.who`, `.dwho`, `.badge`).
  Form labels end with a colon (`Your name:`), which is the Win2k convention.

---

## 4. Components (exact recipes)

### Bevels (the core technique)
Every 3D edge is an **inset `box-shadow` stack** with `border: 0`. There are no real borders, so sizes don't shift.
```css
--raised:  inset -1px -1px var(--lo),  inset 1px 1px var(--hi),  inset -2px -2px var(--lo2), inset 2px 2px var(--hi2);
--pressed: inset 1px 1px var(--lo),   inset -1px -1px var(--hi), inset 2px 2px var(--lo2),  inset -2px -2px var(--hi2);
--sunken:  inset 1px 1px var(--lo2),  inset -1px -1px var(--hi), inset 2px 2px var(--lo),   inset -2px -2px var(--hi2);
--shallow: inset 1px 1px var(--lo),   inset -1px -1px var(--hi);          /* 1-px well: status cells, notes, meters */
--etched:  1px 1px 0 var(--hi2), inset 1px 1px 0 var(--hi2);              /* + border:1px solid var(--lo) = groupbox */
```
A floating window (dialog, card, toast) gets a 1-px outline plus raised: `box-shadow: 0 0 0 1px var(--lo), var(--raised)`.
The VR panel redefines all four tokens at 2 px / 4 px (`panel.css :root`) and uses `0 0 0 2px var(--lo)` outlines.
`hr.etched` is the separator line (top `--lo`, bottom `--hi2`).

### Push buttons
`button, .btn`: `--panel` background, `--raised`, padding `4px 12px 5px`, min 75×23, `cursor: default`, no-select, nowrap.
- **Pressed:** `--pressed` and padding `5px 11px 4px 13px`, so the label moves 1 px down and right. Copy this on every variant
  (`.small`: `2px 8px 3px` → `3px 7px 2px 9px`; `.talk`/`.vbtn` use the same shift).
- Focus is `outline: 1px dotted var(--text); outline-offset: -5px` (only on `:focus-visible`).
- Disabled uses `--text-dim` plus an engraved `text-shadow: 1px 1px 0 var(--lo)`.
- `.default` adds a 1-px dark outer ring (Win2k default button). `.danger` only changes the text to `#e0a399`. `.small` is for table rows and cards.
- `button.toggle.on` and latched talk use `--pressed` plus the 2×2 checkerboard (`repeating-conic-gradient(a 0 25%, b 0 50%)`, `background-size: 2px 2px`).
  This is the Win2k "latched" dither.
- `.capbtn`: 18×16 caption buttons using the **Marlett** font: `0` minimize, `1` maximize, `2` restore, `r` close
  (and `o` is the size grip). Their pressed shift is `padding: 1px 0 0 1px`.

### Win2k tabs (`app.css`)
`.tabs` is a flex strip with z-index 2. Each `.tab` is a button with radius `3px 3px 0 0` and a bevel with **no bottom edge**
(`inset 1px 1px hi, inset -1px 0 lo, inset 2px 2px hi2, inset -2px 0 lo2`) and `margin-top: 2px`. The `.tab.active` tab grows:
`margin: 0 -2px -2px; padding: 4px 14px 7px; z-index: 3`, so it overlaps its neighbors and covers the top bevel of `.tabpanel` (raised).
Tabs do **not** get the pressed shift. `.tab .alert` is a 7-px amber bevel square added by `setTabAlert(id, true)`; it clears when the tab opens.
`.tab .unread` is the same amber as a sub-tab's count, set by `setTabCount(id, n)`: what is unread behind the tab. The Chat tab shows what is unread in the Discord sub-tab, so a DM isn't missed from another tab. It stays until read, and the alert square hides beside it.
Ctrl+Tab / Ctrl+Shift+Tab cycle the tabs, in the order the strip shows them.

**Order:** Chat, Memory | Voice, VR, Overlay | Voices, Discord | modules' tabs | Modules, General, Keys, Advanced, Log. Things you use, then Connor's senses and displays, then who it sounds like, then setup.

**Narrow windows.** Below 1020 px the tab padding drops from 12 to 9 px, so all 12 fit at the 860-px minimum (none of them is clipped, with Chat's unread count showing). Past that the strip scrolls instead of clipping: `.tabbar` holds `#tabs` (`overflow: hidden`, its 2-px bottom padding keeps the active tab's overlap of the panel out of the clip) and `.tabspin`, a pair of Marlett `3` / `4` caption buttons like a Win2k tab control's up-down. They show only while the tabs don't fit, the wheel scrolls too, and `switchTab` keeps the active tab in view. User modules can add tabs, so never assume the strip fits.

### DM list (Discord sub-tab of Chat, `.dm*` in app.css)
The sub-tab sits beside All and General, while the discord module runs. Friends have no sub-tabs: DMs and groups live here only, and All leaves them out. Its button is a `.ctab` with an `.unread` count. While it's open, `.page.pane-open` hides what belongs to Connor: the composer, `.partial`, `.attachments` and `.conv-only` (New chat, Archived, Delete this chat, the Archived list and the Undo bar). Mute voice stays. It isn't restored at the next start, because opening it can read a group, which marks it read on all your devices; that takes a click.

`.dmlayout` is a row: `.dmside`, a fixed 150-px sunken well, then `.convviews`, which takes the rest. The conversations are ordinary chat views (see Chat posts), so posts, cards, paging and scrolling are the Chat tab's own.
```
.dmside
├─ .dmtitle   pixel 8px "Direct messages"
├─ .dmnone    plain "No friends yet." while the list is empty
└─ .dmlist    scrolls; most recent first
   └─ button.dmrow  .at · .lbl · .unread; .active / .has-unread
```
It reads as a listview, not as tabs: no radius, no pressed shift, a 1-px `#141914` line under each row, hover `#1b241a`. `.active` is `--sel` with a 3-px accent bar on the left, `.has-unread` is bold `--text-hi` plus the amber count. Long names wrap (`.lbl`), they don't ellipsize.

The conversation column is `.dmmain`: the transcript, a `.note.dmnote` (why a message wasn't sent, kept until the text changes), `.dmto` and a `.composer` with a two-column grid.
`.dmto` names the recipient (`To @friend:`), and a `.hint` appears while the text holds a line break: Discord gets one line, so the hint says the breaks go out as spaces.
The box has no placeholder. Enter sends and Shift+Enter makes a new line, as in Chat. Its text is kept per DM. While a message goes out the box is read-only and Send is disabled; on failure the text stays in the box.
A sent post carries a badge for how it left: `auto` (green), `draft` (olive), `typed` (grey).

### Group boxes and forms
`fieldset` is `border: 1px solid var(--lo)` + `--etched`, with padding `8px 10px 10px` and margin-bottom 10px. `legend` is accent and bold.
`.form` is a 2-column grid `max-content 1fr` with gap `6px 10px`: a `label` then its control. Use `.full` to span both columns. For a top-aligned
label next to a textarea, use `style={alignSelf:'start', paddingTop:'4px'}`. `.hint` is dim 10px. `.note` is a shallow panel2 box,
with `.note.warn` and `.note.err` variants. `.unavailable` is dim italic and is used when the core is offline.
`.row` / `.col` are flex with a 6px gap. `.grow` sets flex:1 and min-width:0.

`details.fold` is a box that stays closed until opened: an etched box with a `▸`/`▾` and an accent bold summary (the Voice browser). `details.fold.plain` drops the box, for a row of extras inside one (an MCP entry's More).

**An option that does nothing right now.** Hide it when it belongs to another path: a different engine, provider, mode or placement. Disable it when a switch nearby is off, so the user can see what turning that on unlocks, and say why in a few words: `enableWhen(store, test, controls, reason)` (`store.js`) does both and returns the reason as a dim span to place. Call it after binding the controls, because `bindSetting` enables its control on every settings event and watchers run in order. Never hide a safety setting.

### Advanced tab (`tabs/advanced.js`, `.adv*` in app.css)
Modelled on the Advanced page of a Win2k property sheet: a `.note`, `Find:` (a label, no placeholder) with **Expand all** and **Collapse all**, one collapsible section per group, a dim line naming the modules that are off, then Bindings, then Diagnostics (core services, tool count, Restart core; the infobar's Details button opens this tab). Bindings is a collapsible section like the groups (not a group of settings: `bindings.js` draws the same `details.advsec` with `.advtitle` Bindings, `.advcount` = the shortcut rows shown, built in three plus a running module's, and `.advmark` while a shortcut is not its default, its title naming which), and the tab treats it as one of them: remembered in `connor.advanced.open`, set by Expand all / Collapse all, opened by a Find match, and opened (and remembered) by `switchTab('bindings')`. Diagnostics holds no settings: it is a box of its own and stays open.
```
.advcols (a single column: opening a section never moves the others sideways)
└─ details.advsec[data-group=<group>]   etched box like a fieldset
   ├─ summary   .advchev (▸ closed, ▾ open, drawn in CSS) · .advtitle (the group name, alone in its element) · .advcount (" · 7") · .advmark ("changed", right-aligned, hidden at the defaults)
   └─ .form
      └─ .advrow[data-path=<settings path>]   display: contents, so Find can hide a row
         label · .advctl (control + button.small Default, pushed right) · .hint.full (description)
```
**Sections.** Everything starts closed; the choice per group name is kept in `localStorage` (`connor.advanced.open`, like the Modules tab's open sections: a view choice of this window, not a setting of the core) and read when the groups are first drawn. A click on the summary is handled by the tab (`preventDefault`, then the tab sets `open`), because Find may be holding a section open and the click has to act on what is shown. **Find** opens the sections that match, closes the rest and changes nothing that is remembered; a click during Find only changes that search. **Expand all / Collapse all** set every section and are remembered; during Find they also override the matches. The count is the settings in the section now (a module that is off counts for nothing), and `3 of 7` while Find narrows it. The Voices group's count and marker include its own rows (Send per voice, each place: `voices_advanced.js` `count`, `changedNames`). **Marker:** `.advmark` shows when a setting in the section is not at its default, the same test as its row's Default button, and its title lists which (`Not at the default: Reply delay, Think first`); it stays on a closed section, so a person can find what they changed. Hidden sections (no live row, or none matching Find) take their `details` with them. Tests and helpers look a group up by its `.advtitle` (`boxOf` in `demo.js` accepts a fieldset legend or an Advanced section).
### Keys tab and the model picker
The Keys tab is about providers first. A full-width `fieldset` "Model providers" holds a note and `.provlist`, a two-column grid of `fieldset.provider[data-provider=<id>]`, one per row of `connor/providers.py`, in table order: a `.hint` with the provider's note · a `.form` with Key (a set / not set `.badge`, a password input, Set, Clear; or a dim "No key needed") and Address on a local server (with Default) · Test and Test with a tiny request, and Sign in where the provider has it · a `.provstatus` row with a round, inert `.lamp` and the last result: `.on` when the key was proved, `.warn` when only the server was reached or there's no free check, `.err` on a failure, unlit before any test · hints for where to get a key and what Connor can't use there. The tiny request always asks first and names the cost. While a sign-in waits, a `.note` offers Open the page again and Cancel. Below, a `fieldset[data-sec=others]` "Other services" keeps the old table, for every secret that isn't a provider's, leftovers included. Inputs have no placeholder: a `title` says what goes in.

`model_picker.js` is the one control that chooses a model: `modelPicker(ctx, {providerPath, modelPath, blank})` draws `.modelpick[data-picker=<modelPath>]`, a provider `select`, a model `select` from `llm.models` with a last entry Custom model ID…, a text field while custom, Refresh, and a `.hint` saying what the choice can't do (`limitsOf`), only from what the table or the model's list entry says. Provider and model always change in one `patchMany`, so nothing goes to the wrong provider in between. `blank` adds an empty first choice (the Fast model (default) of the Discord reply model, a row of Advanced), which clears both and hides the rest. The provider list offers only what can be used, a provider with its key set or one that needs none (`providerChoices`). A saved provider whose key is missing stays, disabled and marked "(no key)", with a `.hint[data-note=key]` and a Keys tab… button under the selects (`keyNotice`); no setting is changed by it. Every picker redraws on the `secrets` event, keeping a half-typed custom ID. General's Web row adds a `.hint` when a chosen provider can't do what its switch allows.

### Confirmations box (General tab)
A full-width `fieldset` "Confirmations" below the two columns, above API usage: permission settings, so in plain view and never in Advanced. It sits in General because it covers core and Discord actions alike. A short hint saying what Ask and Go ahead unless I say no mean, then a `.form` with two rows (`CONFIRM_ROWS` in `tabs/general.js`: PC commands = `confirm.pc_commands` + `pc.allow_shell`, Discord sends = `confirm.discord_sends` + `modules.discord.send_enabled`; a test compares the keys with `confirm_policy.GROUPS`, which also holds the drafts group, left out of the box): label · `select[data-confirm=<group>]` Off / Ask / Go ahead unless I say no / Don’t ask · a `.hint` naming what the row covers. Off shows while the row's switch is false and writes only that switch; any other choice writes the mode and turns the switch back on in one `patchMany`. Then "Go ahead after:" seconds (`confirm.soft_s`, `enableWhen`: off while no row goes ahead) and "Ask waits:" seconds (`confirm.ask_timeout_s`, also the wait of Hermes, the coding agent and Discord drafts), one hint saying plainly what Don’t ask means (straight away, no question, nothing to cancel, still logged by kind), and one line naming what always asks and why (too hard to undo to go ahead on a timer or without asking) and where the MCP server's Confirm and the Hermes and coding agent Permissions are. Seconds are clamped in the control and in the core. PC control keeps only the Steam library switch. The Discord module section has no switch any more: a dim line and a "General tab…" button point here. The MCP server's Confirm select (Ask for every call / Ask unless read-only / Don’t ask) is the only confirmation control of a server and the Add a server form has the same select, starting on Don’t ask, with a line saying to pick Ask for a server that can spend money or delete things. The Hermes and coding agent sections have only their Permissions select, which decides how the agent's own requests are answered (starting a coding task and Hermes asking Connor to change something follow it: asked unless it is Allow all; only deleting a coding task's session and a model switch Hermes wants confirmed always ask); they have no "Answer within" field.

Nothing is listed by hand. The tab walks `settings.get`'s schema and each module's `settings_schema` for `advanced: true`, so a new knob is one marker on its field: `advanced()` in `config.py`, or `json_schema_extra={"advanced": true, "group": "..."}` in a user module (docs/modules.md 6.1). Core groups come first, then modules in their order; a module's rows show while it is enabled. Default is disabled at the default, which is what shows what has been changed. No warnings per row: a page of amber would mean nothing. Safety, permission, privacy and confirmation settings are never here, and a test fails if one is marked. The one exception is the Discord persona's Persona safety switch, which the owner asked to have in Advanced.

**Bindings** (`bindings.js`) is a full-width `details.advsec[data-sec=bindings]` (closed to begin with, see Sections above; its body is `.advbody`) outside the columns, because a table and the SteamVR steps don't fit one: the keyboard shortcuts with Record, Default and Clear, a module's hotkeys (`defineModule({hotkeys})`, the VRChat chatbox key, shown while the module is on), then the SteamVR help with Open bindings. Find reaches each of them. `switchTab('bindings')` opens this section, and `--tab bindings` too. Talk mode is not here: it stays in the Voice tab's Listening mode, in plain view, and a test keeps it there.

### Inputs
Text, number, search, textarea and select all use `--field`, `--sunken`, text `--text-hi`, padding `4px 5px`, min-height 21, radius 0, and no outline.
`select` uses `appearance: none` plus an inline SVG that draws a **raised 16×17 drop button with a pixel arrow** (shape-rendering crispEdges).
Checkbox: 13×13 sunken square with a 7×7 pixel check SVG in accent. Radio: same size, round, with a radial accent dot.
Range: a 4-px shallow track and an 11×19 raised thumb. Wrap checkboxes as `label.check`.

### Tables (listview)
Wrap in `.gridwrap` (sunken field with 2px padding and overflow auto) around `table.grid`. `th` is sticky, raised panel, normal weight, `--text-hi`.
`td` has `3px 6px` padding and a 1px `#141914` bottom line. Even rows `#151a15`, hover `#1b241a`, `tr.selected` uses `--sel`. `td.num` is right-aligned and mono.
`td.actions` is right-aligned and nowrap. `table.kv` is a plain key/value list with a dim first column.

### Scrollbars
WebKit, 16px (28px in VR). The track is the 2×2 dither, the thumb is raised panel (min 24px), and the single buttons are raised
with **pixel-arrow SVG data URIs** in accent. On press they switch to `--pressed` and the arrow shifts 1px. The corner is panel.

### Title bar (`index.html`, `app.css`)
The window is frameless. `.window` is the full-height panel with a 1-px outer frame bevel. `.titlebar` is 24px tall with
`-webkit-app-region: drag` and the **one allowed big gradient** (`--title-a → --title-b 45% → --title-c`).
`body.inactive` (window blur) greys it out. It contains a 16px pixelated icon, `CONNOR` in Silkscreen 16px, a bold `– personal assistant`, badges
(`core online|wait|stopped`, `mode attach|demo`), and `.wctl` caption buttons (`no-drag`). Double-clicking the bar toggles maximize.
The window controls go through `window.connor.windowControls`. If the bridge is missing, they are hidden.
`.infobar` sits under the title bar (amber or `.err` red) and holds a small msgicon, the message and `button.small` actions.

### Status bar
`.statusbar` is 22px tall, flex with a 2px gap. Each `.sb` cell is `--shallow` (sunken 1px), nowrap.
Cells, left to right: core lamp+text · Listen/Think/Speak lamps · (hands-free cell, `--ok-bg`) · STT · TTS · VR · USE (`.sb.res`) · `.sb.grow` hint · `.sb.clock` (mono) with the Marlett size grip.
Lamp labels use the pixel font in dim text.
The TTS cell says the voice that really speaks (`provider · name`, never an id or path); when the chosen engine isn't the one speaking it reads `pocket loading · kokoro` (or `not ready`). It follows `tts.status` and `tts.voice`, not the Voice tab's setting (`statusinfo.js`).
The USE cell (`.sb.res`, pixel label `USE`, hidden until the core reports) is Connor's own cost in short units: `CPU 4% · RAM 1.2G · VRAM 1.9G · GPU 7%`, a field the core can't measure left out, and a `button.small` **Unload** after the VRAM figure only while a model sits on the graphics card. No animation. It asks the core for updates only while the window is visible.
**It is the cell that gives way first** (`flex: 0 1000 auto`, against 1 for every other cell; the hint cell's room is its own text, not 0): when the four figures don't fit the bar, `statusinfo.js` measures that and drops to `CPU 4% · VRAM 1.9G`, and when even that doesn't fit the figures are cut with an ellipsis. STT, TTS, VR, the hint and the clock keep their words at 1100 px (shot `data/research/shots/statusbar-1100x700.png`). The hover text always opens with `Connor’s own use:` and all four figures in full units (`1.2 GB`), then the whole card's numbers and the loaded models.

### Lamps / LEDs
`.lamp` is 9×9, **`border-radius: 50%`**, `pointer-events: none`, unlit `#1f281d` with an inset bevel. `.on` is accent, `.warn` is amber, `.err` is red,
and each has its own light/dark inset bevel. VR lamps are 16-20px with 2px bevels. **Lamps must be round and non-interactive**
(see Gotchas). Square markers are reserved for checkboxes (and the small tab-alert square).

### Badges
`span.badge` is 15px tall with a 1px `--lo` border, Silkscreen at `--pix-fs`, uppercase.
`<b>` is the left half (`--border` background, dark text) and `<i>` is the right half (`--bg0` background, accent text, 1px divider). Variants: `.off` (grey),
`.bad` (red-brown `#8a4a40`), `.warn` (olive `#8c7a3e`). Build them with `h('span.badge.warn', h('b','tool'), h('i','run'))`.

### Meters and sparklines
`.meter` is a 15px shallow field with 2px padding. The fill is a child `div` with `width:%` and a **segmented** fill:
`repeating-linear-gradient(90deg, var(--accent) 0 7px, transparent 7px 9px)` (VR: 14px blocks with 4px gaps).
`.warn` and `.err` swap the color. Thresholds used in cards: ≥75% warn, ≥90% err. Confidence meters: <0.6 warn, <0.35 err.
`sparkline()` in cards.js draws an inline SVG `polyline` (green if up, red if down) plus a dashed `#3d4d3a` baseline at the first value,
using `vector-effect: non-scaling-stroke` and `preserveAspectRatio: none`, inside a shallow field.

### Message icons
`.msgicon` is a 32px square with a bold Verdana `?`, `!`, `i` or `*` on an accent, amber (`.warn`) or red (`.err`) background, with a 2px inset bevel.
It is a square bevelled block, *not* a round glossy icon.

### Toasts
Desktop: `#toasts` is fixed at the bottom right, 300px wide, max 4. Each `.toast` is a mini-dialog (outline + raised) with a `.toast-cap` (card green,
`warn`/`alarm` olive, `err` brown) and a pre-wrap body. Clicking dismisses it. It auto-closes after 6s (alarm 20s).
Call `toast(text, level, title, action?)` from `store.js`; `action = {label, run}` adds one small button under the text (the Memory tab's "Remembered: ..." toast has **Undo**), and that toast stays 12s. VR: `.vtoast` rows with a 44px msgicon, max 2, 6s (alarm 15s) and 3.5s for the shutter toast.

### Dialogs and confirm
`.dialog` (outline + raised, 3px padding) contains `.caption` (gradient bar, bold `--text-hi`), `.body` (10px 12px) and `.buttons` (right-aligned).
The desktop chat confirm (`.confirm-box`, max 520px) has the caption `Confirm action` + a `needs ok` warn badge, a `?` warn msgicon, a bold `.ctitle`,
a mono `.cdetail` well, a countdown `.meter` + "or say yes/no", and **Yes / No** buttons. Once resolved, the caption turns grey (`.resolved`).
A soft confirmation (`auto_approve`, `.confirm-box.soft`) has a `»` msgicon, "say stop to cancel", Cancel focused, and its words from `confirm_words.js` `softWords(kind)`: sends (`discord`, `discord_image`) keep caption `Auto-send`, badge `auto send`, "sending in Ns", **Send now / Cancel** and the stamp AUTO-SENT; every other kind says `Goes ahead`, badge `auto go`, "going ahead in Ns", **Go now / Cancel** and WENT AHEAD. The VR panel uses the same words.
VR `.vconfirm` is a full-panel dim overlay (`rgba(4,6,4,.78)`) with a 72px msgicon, a 30px title, a 22px mono detail, an amber meter and two
130px-tall buttons in 48px Silkscreen (YES in accent, NO in `#e0a399`).

### Chat posts (forum layout)
`.post` is a grid `92px 1fr`. `.author` uses `#161c16` with a right line and holds `.name` (pixel 8px, accent for the bot), `.when` and `.src` (dim 10px).
`.content` is Verdana 12/1.5. `.toolline` shows a mono badge, the name and the summary (wrapped, see Gotchas). `.caret` is the blinking block cursor while streaming.
`.divider` is a centred pixel-font row ("Earlier", "Now"). `.post.err` and `.post.sys` are variants. Below the transcript: `.partial` (live STT line),
`.attachments` chips, and `.composer` (grid: textarea 62px · Send/Stop column · 140×62 `.talk` button with a Silkscreen 16px label, a mic SVG and a hint + lamp).

**Chats (header, Archived, Undo; `chat.js`, `.arch*`, `.undobar`, `.ctxmenu` in app.css).** The `.chat-toolbar` holds three small buttons, **New chat**, **Archived (n)** and **Delete this chat**, then Mute voice. **Archived** toggles `.archbox`, a sunken list above the sub-tabs with a row per kept chat (title, message count, **Open**, **Continue this chat**, **Delete**). **Open** puts `.archview` in place of the sub-tabs, the transcript and the composer (`.page.archive-open`): a bar with **Continue this chat**, **Delete** and **Back to the chat**, then a read-only transcript made by the same `renderHistory` and paging, with no menu. Both deletes ask with `window.confirm` and say the messages are erased for good and that Memory is not touched; a single message asks nothing. After a delete `.undobar` sits under the transcript for about 8 seconds with **Undo**. The core says what happened (`chat.deleted`, `chat.restored`, `chat.started`, `chats.changed`, protocol.md "Chats") and the views follow it, so a second window agrees. A post knows the stored rows it shows (`el._post.ids`), its live turn (`turn`) and the post it answers (`pair`).

### Cards (`cards.js` + `.card*` in theme.css, shared by desktop and VR)
`renderCard({card_id, kind, data}, {conn, vr, onAskCapture})` returns `div.card[data-kind]` containing `.card-cap` (bold ellipsized `.ttl` + pixel `.kind`
label) and `.card-body`. A renderer that throws falls back to an error body. Unknown kinds render as a kv table. Payload contracts are in
`docs/protocol.md` → "Cards".

| kind | Label | Body |
|---|---|---|
| `text` | note | Paragraphs split on blank lines. |
| `images` | images | `.gallery` grid of figures (VR: 3 columns, 9em). Click opens the lightbox gallery with Prev/Next. |
| `price` | quote | `.big` price, ▲/▼ change in `.up`/`.down`, sparkline, a sub line (asset · points · source). |
| `weather` | weather | 11×11 **pixel SVG icon** (`weatherIcon`, crispEdges rects), `.big` temperature, kv (feels/wind/humidity/sun), a zebra `table.days` with small icons. |
| `fact_check` | fact check | `.verdict.v-true|false|mixed|unverified` stamp in pixel font, the quoted claim, a summary, `ol.srcs`. |
| `sources` | sources | `ol.srcs` with external links and a dim host. |
| `qr` | qr | 12em pixelated QR on white plus a contents well. |
| `capture` | capture | Zoomable `.shot` plus prompt, and an "Ask about this…" button (desktop only). |
| `ocr` | ocr | A floated Copy button, the source image, a `pre.well`. |
| `translation` | translate | Original well plus the translation at 1.4em in `--text-hi`, with optional romanization. |
| `timer` | timer/alarm/reminder | Live `.countdown` (mono 2.2em, amber `DONE`, dim `CANCELLED`), then a sub line: `Ends`/`Due` and the time, or `Finished`/`Cancelled` and when. On the VR panel it reads `12 min` rather than `11:43`: see below. |
| `stopwatch` | stopwatch | Live `.countup` (the same type), counting from a stored start. Stopped, it shows `04:12.3`, to the tenth, or amber `RESET`. A sub line: `Started` and the time, `Running`, `Paused`, or `Reached` and the time. Laps newest first in `.swlaps` (`.swlap`: lap, its own time, dim total), the newest 5 and a count of the rest. Pause or Resume, Lap, Reset as `button.small` in chat; none in VR or the overlay, where the voice does it. |
| `list` | list | `ul.items` with **square bevelled bullets** (not round). |
| `system` | system | `table.bars` of meters (CPU/RAM/GPU/VRAM/disks), top-process kv tables, uptime in the title. |
| `song` | song | 7.5em cover (9em in VR) with a `♪` placeholder, title/artist/meta, link buttons (Apple Music/Spotify/YouTube/Shazam; a 2-col 56px grid in VR), and where it was heard. |
| `confirm_result` | confirm | `.stamp.up` Approved / `.stamp.down` Denied. |
| `discord_draft` | discord | Interactive: a `.dthread` with `.bubble` messages (yours on the right, `#24411f`), a confidence meter, a reason, a status stamp, and Approve/Edit/Regenerate/Skip. VR hides Edit and the text box and uses 84px Silkscreen buttons in a 2fr/1fr/1fr grid. Updates in place from `persona.draft`, `persona.sent` and regenerated cards (`isDuplicateCard` skips the duplicate). |
| `discord_autoreply` | discord | An `auto sent` badge, the time, the confidence and the thread. |

Card CSS rules: sizes are in em, `max-width: 46em` on desktop (`none` in VR), and `pre-wrap` paragraphs.
`.well` is the shallow field. `.sub` is dim .85em. `.big` is 2em.

`opts.compact` is for places where nothing can be clicked: the desktop overlay and card PNGs. They pass no `conn`, and their CSS hides buttons and inputs.
`opts.imageActions` (desktop chat) adds `.card-acts` to the caption: **Copy image** and **Save PNG**, 8 px Silkscreen `button.cardact`, shown while the pointer is on the card. They are the one hover-only control in the app, so never use them in VR. Pressing one sends the card to Electron, which draws it offscreen; nothing is drawn before that.

**Clocks that count (`.countdown`, `.countup`; `clocks.js`).** Live ones hold a `data-due` or `data-since`, and one timer serves the page while any exists. A stopped clock loses the attribute, so it takes no more ticks, and with none left the page runs no timer. Write text through `setText`, which skips what hasn't changed. The VR panel calls `useCoarseClocks()`, because each change of text there is a 5.2 MB frame: `0:50`, `12 min`, `3 h 05 min`, `2 d 04 h`, all changing on the same wall-clock mark, so don't add anything to a card that keeps moving on the panel. While the wrist panel is in view (`vr.status.panel_in_view`, through `clocksInView(on)`) they count in seconds like the desktop, all on one tick, and go back to the coarse marks when it isn't, writing nothing as they go. A clock that has stopped shows the exact time everywhere. The desktop and overlay count in seconds. How a card hears that its clock stopped: protocol.md "Live clocks".

### Right-click menu (`app/main/context_menu.js`, `attachContextMenu` in `main.js`)
A **native** `Menu`, from Electron's `context-menu` event, in the desktop window only: the overlay is click-through and the VR panel has no use for one, so it isn't in `hardenContents`, which runs on those too. Native because main already holds what the menu needs (Chromium's `editFlags` and field type, `wc.paste()`), so the page gets no new power and no text goes through page code; and the tray's menu is native too. So it wears Windows' colors rather than the retro look, on purpose. A custom one would need clipboard access in the page.

| Under the pointer | Offered |
|---|---|
| Selected text | Copy |
| Text box | Cut, Copy, Paste, Select all, each enabled from `editFlags`; Paste also needs text on the clipboard (`clipboard.has`, the formats only), because Chromium says it can paste with nothing to paste |
| Password field | Paste only, whatever is selected. Its contents are never read |
| Any other editable field | Paste only: a field type not on the `TEXT_BOXES` list fails towards leaving Copy out |
| Link (http, https, mailto) | Copy link |
| Loaded image | Copy image, with `wc.copyImageAt`: the page already holds the picture, and `copyPng` would need the bytes fetched again |
| Anything else | No menu |

These add up: a selected link shows Copy and Copy link. Select all follows `canSelectAll`, which Chromium sets for an empty box too, so it stays enabled there: seeing that would mean reading the box. Inspect element isn't offered, not even with `--dev`. Ctrl+C, Ctrl+V and Ctrl+X don't go through this: nothing in `main.js` or the renderer catches them, and the shortcuts shown in the menu are only hints (`registerAccelerator: false`).

A part of the UI that wants its own right-click calls `preventDefault()` on the DOM `contextmenu` event: Chromium then doesn't raise `context-menu`, so that part wins with no change here. One does: a chat message (`.post.user`, `.post.bot`, a stored card post) has its own small menu, `.ctxmenu`, a page element in the retro style: **Delete with Connor’s reply** (the first and default item) and **Delete this message only** on yours, **Delete** on a reply. It stands back when there is selected text in the post, or the pointer is on a link, a picture or a field, so those keep the window's menu (Copy, Copy link, Copy image). It sits on `viewsHost` only, so an archived chat opened read only has no menu. The card buttons Copy image and Save PNG are ordinary buttons and don't depend on it. Chat text is selectable: `user-select: none` stays on chrome such as buttons, labels, badges and summaries, and a test keeps it off what people read.

A screenshot run never shows a menu, and the check run reads what would have shown (`contextMenuChecks`) from real right-clicks. Nothing clicks an item, so the clipboard isn't written.

To check it by hand, right-click: selected text in a chat post; the chat box; a Keys field; a link in a `sources` card; a picture in an `images` card; an empty part of a tab, which shows nothing.

### Desktop overlay island (`.island` in theme.css, motion in `app/overlay/overlay.css`)
The Dynamic Island idea in Connor's own language: a compact block that drops from the top edge of the screen. It is a **Win2k tab turned upside down**: a card hanging from the screen edge, with the tab radius on its bottom corners. No glass, no blur, no glow, no pill.

The size setting is one CSS variable, `--s`: `--card-fs` is `11px * --s`, `--pix-fs` is `8px * --s`, the width is `380px * --s`. Don't use `webContents.setZoomFactor` for this: zoom is shared by every `file://` window in the session, so it would also zoom the main window.

Compact form: at most 3 gallery images, 3 forecast days and 3 sources, smaller pictures, no process tables on `system`, and long content is cut off by the height limit (`380px * --s`). Add rules here when a card kind needs a smaller form; never write a second renderer.

Motion: the block starts above the screen at `scale(.62, .5)` and drops in .36 s with a slight overshoot (`cubic-bezier(.2, 1.25, .4, 1)`). It retracts in .24 s. A newer card comes down as the old one goes up. Animate `transform` and `opacity` only, so the compositor does the work and a game loses nothing. With no card on the page there is no timer and no animation.

The Overlay tab previews the island in `.ovl-strip`, the top of a screen in small, with the caption and the reply under it while those are on.

### Transcription caption (`.capline` in theme.css, motion in `app/overlay/overlay.css`, logic in `app/overlay/caption.js`)
What Connor heard, while the owner talks to it, and its reply under that. `docs/protocol.md` has the rules; this is the look.

- **Desktop:** the island's family, in the same window: raised `--panel`, a 1-px `--lo` outline, the tab radius on its bottom corners, 380 px wide × `--s`, Verdana 12 px × `--s` at 1.4. No caption bar, no label. It hangs from the top edge, or 3 px under the card on screen; a card drops over it, never under it (`#stage` is above `#caption`), and it slides down to make room. A card's height is read when it changes, by a `ResizeObserver` that lives as long as the card.
- **Text:** `.listening` is `--text-dim`, the plain word `Listening`; `.partial` is `--text`; `.final` is `--text-hi`. No dots and no blinking. At most two lines: `.t` is a clipped column aligned to the end, so the newest words stay and the oldest go off the top. Text changes never animate.
- **Reply:** `.capline.capreply`, a card of the same family, 3 px × `--s` under the caption, in `--text`. Both sit in one `.capblock`, which is what drops and retracts, so they move as one and can't overlap. It's the opposite of the caption: it shows one page of the answer, the one being spoken (the core cuts pages to fit, so nothing is lost), with `-webkit-line-clamp: 8` only a net for text that wraps wider than the core assumed. With several pages a `.pager` row (`2 / 4`, `--text-dim`, right-aligned) sits under the text, inside the card, and is hidden for a reply of one page. A turn Connor started itself has no caption, and the reply hangs alone.
- **VR:** `render.transcript` draws the same thing in PIL as one image: `BG`, a 2-px bevel, a 5-px accent bar like a toast's, Consolas 26. A second line grows the box downwards and the rest of the canvas stays transparent. It's 640x88 with no reply. With one it's 640x288: the reply box follows 6 px under the caption box, Consolas 24 on 29-px lines, one page of the answer: up to 6 lines, or 5 with the marker (`2 / 4`, 18 px, `TEXT_DIM`, right-aligned) in the sixth row. The core fits pages to this (`render.reply_cols`), so the ellipsis `_wrap` would draw past 6 lines is only a net. The VR rule of no animation holds: it appears and goes at once.
- **Settings:** the Transcription box on the Overlay tab has one select in plain view, Caption: Off, What I said, or What I said and the reply (the desktop and the headset together). Its timing is one Advanced row in the Overlay group.

### Lightbox
`openLightbox(src, title, {fallback, source, nav})` builds a fixed `.lightbox` overlay (`rgba(4,6,4,.82)`) around a `.dialog`
with a caption + `r` close capbtn, an image on a field body, and a footer (`< Prev`, `Next >`, `n / N`, Open source, Open image, Close).
Esc or a backdrop click closes it. Images go through `safeImg`, and broken images fall back to the thumbnail and then to "image unavailable".

### Module sections (Modules tab, `tabs/modules.js` + `.mod*` in app.css)
One collapsible section per module, in `ui.order`, built from `modules.list`:
```
.modlist (column, gap 6)
└─ .modsec[data-mod=<id>]          1px --lo outline on --panel; .open / .off modifiers
   ├─ .modhead  role=button, Enter/Space toggles
   │    .modtw (▸/▾) · .modname · .modver · .grow · .lamp · .modstat (ellipsis, ≤360px) · label.check.modenable "Enabled"
   └─ .modbody  (hidden while closed; built on first open)
        .moddesc · .note.err (missing requirements / start error) · .modkeys (API-key rows) · .modui (the section) · .hint.modfoot
```
- The open header uses the title-bar green gradient fading into `--panel`; `.off` dims the name. The LED follows `modules.status`
  (`on` green, `warn` amber, `err` red, `off` dark), the status text sits next to it, and the full detail is its tooltip.
- The **Enabled** checkbox calls `modules.enable/disable` (30 s timeout). Clicking it never toggles the section. When the module
  can't start, a `warn` toast names the first missing requirement and the error note shows all of them.
- **Section content** comes from the module's renderer file: `defineModule({ id, section(body, mctx) })`. Without `section`,
  `schemaForm(mctx)` (`modules/form.js`) builds a `.form` grid from the settings JSON schema (bool → checkbox with its
  description, enum → select, integer/number → clamped number input, string list → textarea one per line, string → text;
  labels from pydantic `title`; `hidden`/`deprecated` fields are skipped, and `advanced` ones, which the Advanced tab draws). Use regular group boxes inside `.modui`;
  the last fieldset has no bottom margin.
- `mctx` gives `bind(el, key, opts)` / `field(key, label?)` / `form(keys)` bound to `settings.modules.<id>.<key>`,
  `lamp(st)`, `onStatus(fn)`, `onInfo(fn)`, `onShow(fn)` (section opened), `isRunning()` and `request(cmd, data, opts)`.
  A stopped module's commands fail: show "Unavailable." or a dim note instead of an error toast.
- Open/closed state is saved per module in localStorage. A module's own tabs (`defineModule({tab})` or `{tabs: [...]}`) and chat
  conversations (`defineModule({chat})`) appear only while it runs.

**Nested entries** (a list of things inside one section, e.g. the MCP servers - `modules/mcp_servers.js`, `.mcp*` in app.css):
```
.mcplist (column, gap 4)
└─ .mcpsrv[data-server=<name>]     shallow bevel on --panel2; .open / .off / .bad modifiers
   ├─ .mcphead  role=button: .modtw · .lamp · .mcpname (mono) · .mcptag (kind, dim 10px) · .grow · .mcpstat · label.check "On"
   └─ .mcpbody  (hidden while closed): .form fields · fieldset.mcpinteg (an integration's settings) · tools line (dim)
                · .note.err + pre.mcplog (last stderr lines, only while failing) · Test / Remove row
```
- Same LED language as the module heading; the open row gets a short `--ok-bg` gradient, a failing entry's status turns red.
- Fields save on `change` and only when valid (a `.note.warn` under the form says what's missing). An entry is not rebuilt
  while focus is inside it; it refreshes when focus leaves.
- Destructive buttons use two clicks ("Click to remove", reverts after 3 s) - never a native dialog.
- Integration UIs register with `defineIntegration({ id, section(body, ix), cards })` (`modules/integrations.js`) and render into
  `fieldset.mcpinteg` with plain `.form` rows.

---

## 5. Layout system

**Desktop window**: frameless BrowserWindow, default 1100×760, minimum 860×560, bounds saved to app prefs, close-to-tray.
```
.window (100vh flex column, panel, outer bevel, 4px pad)
├─ .titlebar 24px
├─ .infobar (optional)
├─ .sheet (flex:1, margin 6px 2px 4px)
│   ├─ .tabbar
│   │    .tabs (tab strip) · .tabspin (arrows, only when the tabs don't fit)
│   └─ .tabpanel (flex:1, raised, 10px pad, position:relative)
│        └─ .page × N  (absolute inset 10px; only .active shows)
└─ .statusbar 22px
#toasts (fixed)
```
- `.page` scrolls (`overflow:auto`). Add `page.classList.add('page-scroll')` for 4px right padding next to the scrollbar.
  A tab that sets `flex: true` gets `.page.flex`: a column flex with `overflow:hidden`. The chat tab uses this so the transcript flexes
  and the composer stays pinned.
- `.page .cols` is a two-column grid (`1fr 1fr`, column gap 10px, top-aligned) for side-by-side fieldsets.
- **Spacing scale** (px): 2 · 3 · 4 · 6 · 8 · 10 · 12. Use 6 for control gaps, 10 for panel padding and fieldset spacing, 2-3 for bevel insets.
  Control heights are 23 (button), 21 (input), 19 (small button), 15 (badge/meter) and 22 (status bar).

**VR panel** (`app/vrpanel`): a fixed **1024×1280 portrait** page (`html, body` and `.panel` are hard-sized, overflow hidden),
read at arm's length, with 2px/4px bevels and everything roughly ×2.
```
.panel (flex column, gap 12, pad 10/14/14)
├─ .vhead 64px  gradient · 32px icon · 32px name · LISTEN/THINK/SPEAK lamps · 24px mono clock
├─ .vtoasts (≤2)
├─ .exchange  sunken field, max-height 470, overflow hidden (YOU utterance · CONNOR tool lines ≤3 · answer line-clamped to 9)
├─ .vcards    flex:1, scrollable, newest first, ≤6 cards
├─ .subs      interpreter subtitles (32px translation), hides after 20s
├─ .vfoot     grid 2fr 1fr 1fr 1fr of 104px .vbtn (TALK · STOP · WRIST/FOLLOW/WORLD · CENTER)
├─ .vconfirm  full overlay
└─ .vconn     red "connecting / core stopped" strip above the footer
```
VR rules: laser targets should be **≥56px tall** (footer 104, confirm 130, draft buttons 84). There is no hover-only UI, no keyboard-only controls,
and nothing animates.

---

## 6. Architecture and how-to

**Files.** `theme.css` holds the shared tokens and components. `app.css` is the desktop layout. `panel.css` overrides the VR tokens and layout. `dom.js` has `h()` and safety helpers.
`store.js` has settings state, binding (`bindSetting`, `bindRadios`, `enableWhen`) and toasts. `ws.js` is the core `Connection` (request/on/inject/mock). `cards.js` is the shared cards and lightbox.
`talk.js` is the shared talk-button logic. `demo.js` has demo data. `tabs/*.js` are the pages.

**Registering a tab.** A tab module exports `{ id, label, flex?, mount(page, ctx), show?(), open?(place) }`. Add it to `FRONT_TABS` or `BACK_TABS` in `app/renderer/app.js`
(the order is the strip order; Voices and the module tabs sit between them). `--screenshot --tab all` asks the renderer for its visible tabs, so `TABS` in `app/main/main.js` is only the fallback for when that fails: keep it current. `ctx = { conn, store, toast, switchTab, setTabAlert, setTabCount, tabActive, bridge }`.
`mount` runs once at boot. If it throws, the page shows a `.note.err` instead of breaking the app. `show()` runs on every activation, so use it to refresh data.
A tab that belongs to a module isn't added to those lists: declare it as `defineModule({ tab: {...} })` in `app/renderer/modules/<id>.js`, or `{ tabs: [...] }` for more than one
(and set `ui.tab = {id, label}` on the Python module). It sits just before Modules, or ahead of the tab named by its `before`, and its strip entry is hidden while the module is off.
The Discord module's settings tab keeps the id `persona` (saved state, demo variants and links use it); only its label changed, from Discord Setup to Discord.
`PLACES` in `app.js` names places inside a tab: `switchTab('bindings')` and `switchTab('discord')`, and `--tab` with those names, open the tab and then call its `open(place)`.

**`h()` DOM helper** (`dom.js`). `h('tag.cls1.cls2#id', attrs?, ...children)`:
- Strings always become **text nodes**. Nothing is parsed as HTML. Children can be nested arrays, and `null`/`false` are skipped.
- `on*` function attrs become listeners. `class` is appended. `style` takes an object. `dataset` takes an object. `text` sets textContent. `value`, `checked`, `disabled` and `selected` are set as properties. `false`/`null` attrs are skipped.
- SVG tags (`svg, path, polyline, polygon, rect, line, circle, g, text`) are created in the SVG namespace.
- Also exported: `clear`, `$`, `$$`, `fmtTime`, `fmtDateTime`, `safeUrl` (http/https only), `safeImg` (+ data:image and blob:), `extLink` (opens
  in the system browser via `window.connor.openExternal`), and `hostOf`.

**Settings binding** (`store.js`):
```js
const el = h('input', { type: 'text' });
bindSetting(store, el, 'general.location', { parse, format, event, invert, disabled, label, onApply });
bindRadios(store, radios, 'hotkeys.talk_mode');
store.watch('state', s => ...);   // runs immediately if a value exists; returns unsubscribe
await store.patch('tts.enabled', false);  // optimistic; on error re-emits settings + error toast
```
Controls are disabled until settings arrive. A focused text field is never overwritten while the user types, and Enter blurs (commits).
A `select` gets an extra option if the saved value isn't in its list. If `parse` returns `undefined`, the change is rejected and the control snaps back. Tabs usually wrap this in tiny
local helpers (`text()`, `check()`, `sel()`, `num()`; see `tabs/general.js`).

**Cards in both places.** Desktop chat calls `renderCard(d, { conn, onAskCapture })` and appends it to the current bot post (or a system post).
The VR panel calls `renderCard(d, { conn, vr: true })`, prepends it to `.vcards` and trims to 6. Same DOM and same theme rules; `panel.css` only
rescales with `--card-fs: 22px` and adds `.vcards …` overrides. **To add a card kind:** add a renderer in `RENDERERS` that returns `{title, body, dataset?}` (a module's kind instead goes in
`defineModule({ cards: {kind: render}, cardOpts: {kind: {label}} })`, which calls `registerCard`),
add its label to `KIND_LABEL`, style it under `.card .xxx` in em units, add a VR override if it needs laser-sized buttons, document it in
`docs/protocol.md`, and add a sample to `demoCards()`.

**VR panel pipeline.** `app/main/vrpanel.js` creates a hidden **offscreen** BrowserWindow (1024×1280, sandboxed, `backgroundThrottling:false`,
30 fps cap). Each `paint` event becomes a BGRA bitmap with a 12-byte header (`CNRF`, width, height) and is sent as binary on the `role=vrframes` socket
to the core, which uploads it to the SteamVR overlay. Laser input arrives as `vr.panel.input` and is replayed with `webContents.sendInputEvent`
as real mouse events, so `:active` and click work normally.

**Demo mode and screenshots** (for visual checks without a core):
```powershell
app\node_modules\electron\dist\electron.exe app --demo --tab chat --screenshot $env:TEMP\connor\shot.png
#   -> shot.png (window) + shot-panel.png (VR frame, 1024x1280)
#   --tab all            -> shot-<tab>.png for every tab
#   --tab bindings       -> the Advanced tab at its Bindings section
#   --tab discord        -> the Chat tab's Discord sub-tab
#   --tab colors         -> the General tab at its Colors box
#   --demo-variant X     -> theme-<preset> (connor, amber, blue, red, purple, grey: the window, -panel.png, and with
#                           --overlay-shots the overlay and card PNGs, all in that preset) | theme-warn (the contrast warning)
#                           | handsfree | calm | persona | persona-<section> | persona-actions | listen (alias music)
#                           | wake | webspeech | parakeet | parakeet-gpu | coding | translate | translate-stopped
#                           | chat-<conversation>[-top] | modules | modules-<id>[,<id>]
#                           | personas-connor | personas-me | personas-how | personas-stale
#                           | discord-<friend> (a DM or group in the Discord sub-tab) | discord-empty
#                           | elevenlabs | sounds-off | vr-follow | chatbox-off | module-off | tabs-many
#                           | transcription-off (Caption off) | reply-off (Caption on What I said)
#                           | providers (Keys with test results; Fast, Smart and the reply model on other providers)
#                           | check (see below)
#   --screenshot-delay ms (default 2500)   --dev opens DevTools   --attach uses a running core
#   --window-size 860x560   captures at that size (860x560 is the smallest window)
#   --overlay-shots      -> also shot-overlay-<kind>.png (the island over a backdrop, drawn offscreen),
#                           shot-overlay-caption-<listening|partial|final|under-card|reply|reply-long|
#                           reply-under-card|reply-alone>.png,
#                           shot-card-<kind>.png (card PNGs) and shot-chat-card-actions.png
```
To capture every preset, and what the core draws in VR for each (no headset, SteamVR or running Connor needed):
```powershell
foreach ($p in 'connor','amber','blue','red','purple','grey') {
  app\node_modules\electron\dist\electron.exe app --demo-variant "theme-$p" --tab colors --overlay-shots --screenshot "$env:TEMP\connor\$p.png"
}
core\.venv\Scripts\python scripts\theme_shots.py $env:TEMP\connor\vr-colors
```
The `connor` run must come out pixel-identical to a capture from before themes.

Screenshot runs use a throwaway `userData` profile (`%TEMP%\connor-screenshot-profile`), skip the single-instance lock, create no tray,
and don't start the core in demo mode, so they are **safe next to the user's running Connor**. If you need to stop one, kill only your own PID.
`demo.js` mocks commands (`conn.mock`) and injects events (`conn.inject`). `runDemo(ctx)` covers the desktop and `runPanelDemo(conn)` covers the panel.
Add demo data for any new screen.

**Control checks.** The renderer has no test runner, so `--demo-variant check` makes `runChecks` drive the real controls against the mocked core, and the run waits for them, then prints `DEMO CHECKS {passed, failed, failures}`. Every Advanced row must change its own setting and nothing else, and Default must bring it back; what depends on a setting must follow it; the strip must fit, then scroll with extra tabs. It also drives the Bindings section, the Connor profile's master, the Discord sub-tab with its counts, and the transcription caption: its switches, then the real `app/overlay/caption.js` on a bare element (the marker, updates in place, the newest two lines, a reply under it held to six lines from its start, a reply alone, a retract stopped by new text). And the Colors box: the default against the old values written out, each preset and each element reaching the computed variables and only its own setting, Default and Reset all restoring them, a bad saved value falling back, the contrast warning. Other pages can't be seen from there, so main ends the run by checking the VR panel, the overlay page and the card page take a theme and give it back (`themeDeliveryChecks`), and by right-clicking in the real window to see what the menu would offer (`contextMenuChecks`). Run it at 860x560 too.
The Advanced tab's demo schema is `demo_schema.js`, generated from the real models by `scripts\make_demo_schema.py` (a test fails if it's out of date), so a screenshot shows the real titles.

**Icons.** `node app/dev/make-icons.js` regenerates `app/assets/icon-{16,32,48,256}.png` from a 16×16 character sprite
(palette K/D/B/M/G/L/W from the theme greens) with nearest-neighbour scaling and a hand-written PNG encoder. There are no dependencies.
Display icons with `image-rendering: pixelated`. In-UI glyphs are inline crispEdges SVGs (scroll arrows, select arrow, checkmark, weather) or
Marlett characters. Don't use icon fonts or emoji.

**Security.** Both pages have a strict CSP (`script-src 'self' file:`, `connect-src` only `127.0.0.1`), and both run sandboxed with contextIsolation.
The preload exposes only `window.connor`. Navigation is blocked and external URLs go to the system browser (http/https/mailto only).

---

## 7. Gotchas we hit

1. **Square lamps looked like checkboxes.** The 9-px sunken square status LEDs (e.g. on the Discord tab, next to real checkboxes) read as
   unchecked checkboxes. Fix (285a375): `.lamp { border-radius: 50%; pointer-events: none; }`. Status indicators are round and inert. Anything square and sunken reads as a checkbox.
2. **Tool summaries were cut off twice.** CSS `text-overflow: ellipsis` on `.toolline .tsum` *and* the core's short `res.summary()` both truncated them.
   Fix (b6b8b3d): the core sends `summary(600)`, and the desktop wraps (`white-space: pre-wrap; overflow-wrap: anywhere; align-items: flex-start`,
   with the name set to `flex: none`). The VR panel clamps to 140 chars **in JS** with `…` because its exchange box has a fixed height.
   Rule: don't put `ellipsis` on information the user needs to read. Wrap it instead.
3. **Hidden windows are clamped to the screen work area.** On 1080p a new 1280-px-tall window came out about 940px tall. Fix: `enableLargerThanScreen`,
   `useContentSize`, then `_applySize()` steers `setContentSize` until `getContentSize` is exact (frameless windows land 1-2px off).
   `_fixSize()` re-checks real paint sizes (bounded to 4 retries) and drops frames while a resize is pending.
4. **Offscreen paints only happen on change.** There are no frames until something repaints, so call `invalidate()` when the frames socket (re)opens and when VR
   connects, or the overlay stays blank. Each frame is about 5.2MB (BGRA), so any CSS animation in the panel streams 30fps continuously. That's why the panel has **no
   animations**. Back-pressure: frames are dropped when more than about 2 are buffered. Use `toBitmap()` (`getBitmap()` is deprecated).
5. **The wheel delta sign is inverted.** The core sends DOM-style deltas, and Chromium `sendInputEvent` wheel deltas have the opposite sign, so they are negated.
6. **ES modules are blocked on `file://` in a normal browser.** Both pages use `<script type="module">`. Electron's `loadFile` is fine,
   but opening `index.html` directly in Chrome fails. Preview with Electron `--demo`, or serve `app/` over `http://127.0.0.1`
   (`ws.js` accepts `?port=&token=` and `?demo=1` works there).
7. **No placeholder or example text in inputs.** The user removed the example placeholders (`e.g. …`, `optional`) from the Persona friends table
   (fff1bad). New fields get a label and, if needed, a `.hint` line, not placeholder examples. Placeholders also fail contrast (2.9:1).
   Some older ones remain and are candidates to remove if touched:
   `keys.js`, `modules/discord-persona-tab.js` (import path),
   `chat.js` composer, `log.js`/`memory.js` filters, and the `cards.js` regenerate box.
8. **Never use `innerHTML` for untrusted text.** The codebase has zero `innerHTML`/`insertAdjacentHTML`. Everything goes through `h()` / `textContent`.
   URLs go through `safeUrl`/`safeImg`. Keep it that way: LLM output, Discord messages and web titles are all untrusted.
9. **The VR panel can't type.** There's no keyboard in the headset, so cards hide Edit and free-text inputs when `opts.vr` is set (Regenerate runs without
   instructions). The talk button must release on `mouseleave` as well as `mouseup`, or the laser can leave it stuck "held".
10. **Silkscreen blurs** at non-multiple-of-8 sizes. Bold Tahoma is used for captions instead of a bold pixel font.
11. **The Electron background color must match `--bg0`** (`#121612`) on both windows, or you get a white flash and a white panel before the first paint. Other themes keep this dark color for that moment: main has no theme yet when the windows open.
12. **Card titles are single-line ellipsis by design** (`.card-cap .ttl`). Put anything long in the body.
13. **The ElevenLabs voice id leaked into the status bar.** Show the human-readable name (`elevenName`), and in general never show raw ids where a label exists.
14. **A card image needs its images eager.** `img()` in cards.js sets `loading="lazy"`, and a lazy image below the fold never loads in a window nobody scrolls. `app/overlay/cardshot.js` switches them to eager and waits for load and decode (6 s at most) and for the fonts before the capture.
15. **Windows clamps hidden windows** (gotcha 3), so card PNGs don't resize the window: `Emulation.setDeviceMetricsOverride` sets the exact CSS size at scale 2 and `Page.captureScreenshot` takes it, any height.
16. **A screenshot run behind another window counts as hidden.** The page went `hidden` while Electron still said visible and focused, timers fell up to 38 s behind, and about 3 runs in 10 of the control checks never finished, with nothing printed. Screenshot runs set `backgroundThrottling: false`, and a check run that can't finish now prints `DEMO CHECKS DID NOT FINISH` and how far it got.

---

## 8. Do / Don't checklist

**Do**
- Use the CSS variables and bevel tokens. New surfaces are `--panel` + `--raised`, new wells are `--field` + `--sunken`/`--shallow`.
- Use `fieldset`/`legend` + `.form` grids for settings, `.gridwrap > table.grid` for lists, and `button.small` in rows.
- Give buttons the 1-px pressed text shift. Use `button.default` for the primary action and `.danger` for destructive ones.
- Use round, inert `.lamp`s for status, `.badge`s for compact state, and segmented `.meter`s for levels.
- Use Silkscreen only in uppercase, at 8/16/24/32/48px, for labels and titles, and Verdana/Tahoma for anything people read.
- Size card internals in em, and add `.vcards …` overrides for laser-sized (≥56px) buttons.
- Build DOM with `h()`, bind settings with `bindSetting`, and report with `toast()`.
- Add demo data and check new screens with `--demo --screenshot` (desktop and `-panel.png`).
- Keep text-dim at least `#7d9872` for content. Use the light-on-tinted pairs (`--err-text` on `--red-bg`, `--warn-text` on `--amber-bg`) for messages.
- Put every new color in a variable with a row in `TOKENS` (`theme.js`), so themes reach it. In SVG, set it through `style` (`style: { fill: 'var(--accent)' }`); a data: image needs a `--svg-*` of its own.

**Don't**
- Don't use glow, blur shadows, glass/backdrop-filter, gradients (other than caption bars), rounded corners, pill buttons, or neon/purple/cyan.
- Don't use emoji or icon fonts as icons. Use pixel SVGs, Marlett or the `.msgicon` blocks.
- Don't make square indicators that look clickable, or interactive lamps.
- Don't use `text-overflow: ellipsis` on content the user needs (tool output, messages). Wrap it.
- Don't use placeholder or example text in inputs.
- Don't use `innerHTML` or render HTML from the core.
- Don't use animations, hover-only affordances or keyboard-only controls in the VR panel.
- Don't use real `border`s for 3D edges (they change box size). Use the inset shadow stacks.
- Don't open the renderer from `file://` in a normal browser, and don't kill or reuse the user's running Connor instance for screenshots.
