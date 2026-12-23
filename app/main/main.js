// Connor - Electron main process.
//
//   electron .                         spawn the Python core and open the desktop UI
//   electron . --attach                use an already-running core (data/runtime.json)
//   electron . --dev                   open DevTools
//   electron . --demo                  renderer + VR panel show sample data (no core needed)
//   electron . --screenshot out.png [--tab chat|voice|vr|keys|memory|modules|log|general|<module tab>|bindings|discord|colors|all]
//                                      (bindings = the Bindings section of Advanced, discord = Chat's Discord sub-tab,
//                                       colors = General's Colors box, confirmations = General's Confirmations box;
//                                       --demo-variant theme-<preset> shows that preset)
//                                   [--scroll-to <module id>]   (Modules tab: open that section and scroll to it)
//                                      capture the window (+ <base>-panel.png for the panel) and quit
//                                      (all = every tab visible in the renderer, incl. module tabs)
//                                   [--window-size 860x560]   (capture at that window size)
//                                   [--overlay-shots]   (also <base>-overlay-*.png: the overlay
//                                      island in demo cards, drawn offscreen, nothing on the desktop)
'use strict';
const { app, BrowserWindow, ClipboardItem, Tray, Menu, clipboard, ipcMain, nativeImage, shell, dialog } = require('electron');
const fs = require('fs');
const path = require('path');
const { CoreProcess, ROOT } = require('./core-process');
const { Socket } = require('./core-link');
const { VrPanel } = require('./vrpanel');
const { DesktopOverlay, displays } = require('./overlay');
const { CardShots } = require('./cardshot');
const { menuTemplate } = require('./context_menu');

// ------------------------------------------------------------------ args
function argValue(name) {
  const i = process.argv.indexOf(name);
  return i >= 0 && i + 1 < process.argv.length ? process.argv[i + 1] : null;
}
const ARGS = {
  attach: process.argv.includes('--attach'),
  dev: process.argv.includes('--dev'),
  demo: process.argv.includes('--demo') || !!argValue('--demo-variant'),
  demoVariant: argValue('--demo-variant') || '1',
  screenshot: argValue('--screenshot'),
  tab: argValue('--tab'),
  scrollTo: argValue('--scroll-to'),
  delay: Number(argValue('--screenshot-delay')) || 2500,
  windowSize: /^(\d+)x(\d+)$/.exec(argValue('--window-size') || ''),      // screenshots at another size, e.g. 860x560
  overlayShots: process.argv.includes('--overlay-shots'),
  showWindow: process.argv.includes('--show-window'),
};
// a screenshot or check run is drawn offscreen: no window on the desktop, nothing that takes focus
const OFFSCREEN = !!ARGS.screenshot && !ARGS.showWindow;
// fallback for --tab all when the renderer can't be asked for its visible tabs
const TABS = ['chat', 'memory', 'voice', 'vr', 'overlay', 'personas', 'persona', 'modules', 'general', 'keys', 'advanced', 'log'];

const ASSETS = path.join(__dirname, '..', 'assets');
const PRELOAD = path.join(__dirname, 'preload.js');

// Demo mode without --attach is sample data only: no real core, and none of the real app's files.
const DEMO_ONLY = ARGS.demo && !ARGS.attach;

// Screenshot and demo runs get a throwaway profile each, so they never touch a running instance's cache/prefs. The
// single-instance lock goes by profile, so a demo also opens beside a running Connor.
if (ARGS.screenshot) app.setPath('userData', path.join(require('os').tmpdir(), 'connor-screenshot-profile'));
else if (DEMO_ONLY) app.setPath('userData', path.join(require('os').tmpdir(), 'connor-demo-profile'));

if (!ARGS.screenshot && !app.requestSingleInstanceLock()) {
  app.quit();
  process.exit(0);
}

// ------------------------------------------------------------------ prefs (app-local, not core settings)
const PREFS_PATH = () => path.join(app.getPath('userData'), 'connor-prefs.json');
let prefs = { closeToTray: true, bounds: null };
function loadPrefs() {
  try { prefs = { ...prefs, ...JSON.parse(fs.readFileSync(PREFS_PATH(), 'utf8')) }; } catch { /* defaults */ }
}
function savePrefs() {
  try { fs.writeFileSync(PREFS_PATH(), JSON.stringify(prefs, null, 2)); } catch { /* ignore */ }
}

// ------------------------------------------------------------------ state
const core = new CoreProcess({ attach: ARGS.attach });
// not even from "Restart core"
if (DEMO_ONLY) core.start = async () => {};
const control = new Socket('devtool');     // tray actions + vr.panel.input + state
const frames = new Socket('vrframes');     // binary panel frames
let mainWin = null;
let vrPanel = null;
let overlay = null;        // desktop overlay window (not in screenshot runs)
let cardShots = null;      // offscreen card -> PNG
let tray = null;
let quitting = false;
let ttsEnabled = true;

function broadcast(channel, payload) {
  for (const w of BrowserWindow.getAllWindows()) {
    if (!w.isDestroyed()) w.webContents.send(channel, payload);
  }
}

core.on('status', info => {
  broadcast('connor:core', info);
  if (info.state === 'ready') {
    control.connect({ port: info.port, token: info.token });
    frames.connect({ port: info.port, token: info.token });
  } else if (info.state === 'dead' || info.state === 'stopped') {
    control.close();
    frames.close();
  }
  updateTray();
});

function setModules(mods) {
  if (!Array.isArray(mods)) return;
  if (overlay) overlay.setModules(mods, core.info());
  if (cardShots) cardShots.setModules(mods, core.info());
}

// settings.ui.theme for the pages with no socket of their own. Only a change goes out: settings
// events are about anything. The desktop window and the VR panel read it from their own settings.
let themeKey = 'null';
function setTheme(theme) {
  const key = JSON.stringify(theme || null);
  if (key === themeKey) return;
  themeKey = key;
  if (overlay) overlay.setTheme(theme || null);
  if (cardShots) cardShots.setTheme(theme || null);
}

control.on('event', (type, data) => {
  if (type === 'vr.panel.input') {
    if (vrPanel) vrPanel.input(data);
  } else if (type === 'overlay.show') {
    if (overlay) overlay.show(data);
  } else if (type === 'overlay.dismiss') {
    if (overlay) overlay.dismiss();
  } else if (type === 'timer.ended' || type === 'stopwatch.update') {
    if (overlay) overlay.clockEvent(type, data);
  } else if (type === 'overlay.caption') {
    if (overlay) overlay.caption(data);
  } else if (type === 'overlay.caption.hide') {
    if (overlay) overlay.captionHide();
  } else if (type === 'card.render') {
    renderForCore(data);
  } else if (type === 'modules.changed') {
    setModules(data.modules);
  } else if (type === 'hello' || type === 'settings') {
    const s = data.settings;
    if (s && s.tts) { ttsEnabled = s.tts.enabled !== false; updateTray(); }
    if (s && s.overlay && overlay) overlay.apply(s.overlay);
    if (s && s.ui) setTheme(s.ui.theme);
    if (type === 'hello') setModules(data.modules);
  } else if (type === 'state' && vrPanel) {
    if (data.vr && data.vr.connected) vrPanel.invalidate();
  }
});
// tell the core this app can draw cards; hide the overlay when the core goes away
control.on('open', () => { control.request('client.register', { caps: ['card_render'] }).catch(() => {}); });
control.on('close', () => { if (overlay) overlay.clear(); });

/** A PNG onto the clipboard. Electron 45 removed clipboard.writeImage; write() takes ClipboardItems. */
const copyPng = png => clipboard.write([new ClipboardItem({ 'image/png': new Blob([png], { type: 'image/png' }) })]);

/** The core asked for a card image (`card.render`): draw it, answer `card.render.result`. */
async function renderForCore(d) {
  const reply = r => control.request('card.render.result', { request_id: d.request_id, ...r }, 15000).catch(() => {});
  try {
    if (!cardShots) throw new Error('card rendering is not available');
    const { png, width, height } = await cardShots.render({ kind: d.kind, data: d.data });
    if (d.copy) await copyPng(png);
    await reply({ ok: true, png_b64: png.toString('base64'), width, height });
  } catch (e) {
    await reply({ ok: false, error: String(e && e.message || e) });
  }
}

const cardFrom = c => ({ kind: String(c && c.kind || 'text'), data: c && typeof c.data === 'object' && c.data ? c.data : {} });

// ------------------------------------------------------------------ IPC
ipcMain.on('connor:boot', e => {
  e.returnValue = {
    core: core.info(),
    dev: { demo: ARGS.demo, screenshot: !!ARGS.screenshot, tab: ARGS.tab && ARGS.tab !== 'all' ? ARGS.tab : null },
  };
});
ipcMain.handle('connor:core:get', () => core.info());
ipcMain.handle('connor:core:restart', async () => { await core.restart(); return core.info(); });
ipcMain.on('connor:win', (e, cmd) => {
  const w = BrowserWindow.fromWebContents(e.sender);
  if (!w) return;
  if (cmd === 'minimize') w.minimize();
  else if (cmd === 'maximize') (w.isMaximized() ? w.unmaximize() : w.maximize());
  else if (cmd === 'close') w.close();
});
ipcMain.handle('connor:win:isMaximized', e => {
  const w = BrowserWindow.fromWebContents(e.sender);
  return !!(w && w.isMaximized());
});
ipcMain.on('connor:openExternal', (_e, url) => openExternal(url));
// Native open dialog -> absolute path (or null). Only returns a path; the renderer never reads files.
ipcMain.handle('connor:openFile', async (e, opts) => {
  const o = opts && typeof opts === 'object' ? opts : {};
  const filters = (Array.isArray(o.filters) ? o.filters : [])
    .filter(f => f && typeof f.name === 'string' && Array.isArray(f.extensions))
    .map(f => ({ name: f.name.slice(0, 80), extensions: f.extensions.map(String).filter(x => /^[\w*]{1,12}$/.test(x)) }));
  const w = BrowserWindow.fromWebContents(e.sender);
  const r = await dialog.showOpenDialog(w, {
    title: typeof o.title === 'string' ? o.title.slice(0, 120) : 'Open',
    properties: [o.directory ? 'openDirectory' : 'openFile'],
    filters: o.directory ? undefined : filters,
  });
  return r.canceled || !r.filePaths.length ? null : r.filePaths[0];
});
// Open one of Connor's own module folders in Explorer (created when missing). Nothing else.
ipcMain.handle('connor:openFolder', async (_e, which) => {
  const dir = path.join(ROOT, which === 'dev' ? 'modules-dev' : 'modules');
  fs.mkdirSync(dir, { recursive: true });
  const err = await shell.openPath(dir);
  return { ok: !err, error: err || null, path: dir };
});
ipcMain.handle('connor:prefs:get', () => ({ closeToTray: prefs.closeToTray }));
ipcMain.handle('connor:prefs:set', (_e, patch) => {
  if (patch && typeof patch.closeToTray === 'boolean') prefs.closeToTray = patch.closeToTray;
  savePrefs();
  return { closeToTray: prefs.closeToTray };
});

ipcMain.handle('connor:overlay:displays', () => displays());
// Card pictures from the Copy image / Save PNG buttons. Only the desktop window may ask.
ipcMain.handle('connor:card:copy', async (e, card) => {
  if (!mainWin || e.sender !== mainWin.webContents) return { ok: false, error: 'not allowed' };
  try {
    const { png } = await cardShots.render(cardFrom(card));
    await copyPng(png);
    return { ok: true };
  } catch (err) { return { ok: false, error: String(err && err.message || err) }; }
});
ipcMain.handle('connor:card:save', async (e, card) => {
  if (!mainWin || e.sender !== mainWin.webContents) return { ok: false, error: 'not allowed' };
  try {
    const c = cardFrom(card);
    const stamp = new Date().toISOString().replace(/[-:]/g, '').replace('T', '-').slice(0, 15);
    const name = `connor-${c.kind.replace(/[^\w-]/g, '_')}-${stamp}.png`;
    const r = await dialog.showSaveDialog(mainWin, {
      title: 'Save card as PNG',
      defaultPath: path.join(app.getPath('pictures'), name),
      filters: [{ name: 'PNG image', extensions: ['png'] }],
    });
    if (r.canceled || !r.filePath) return { ok: false, canceled: true };
    const { png } = await cardShots.render(c);
    fs.writeFileSync(r.filePath, png);
    return { ok: true };
  } catch (err) { return { ok: false, error: String(err && err.message || err) }; }
});

function openExternal(url) {
  try {
    const u = new URL(url);
    if (['http:', 'https:', 'mailto:'].includes(u.protocol)) shell.openExternal(u.toString());
  } catch { /* ignore malformed */ }
}

function hardenContents(wc) {
  if (ARGS.screenshot || ARGS.dev) {
    wc.on('console-message', e => {
      const level = e.level ?? '';
      if (level === 'error' || level === 'warning' || level === 3 || level === 2) {
        console.log(`[renderer ${level}] ${e.message} (${e.sourceId || ''}:${e.lineNumber || ''})`);
      }
    });
    wc.on('preload-error', (_e, p, err) => console.log('[preload error]', p, err));
  }
  wc.setWindowOpenHandler(({ url }) => { openExternal(url); return { action: 'deny' }; });
  wc.on('will-navigate', (e, url) => {
    if (!url.startsWith('file:')) { e.preventDefault(); openExternal(url); }
  });
}

// ------------------------------------------------------------------ windows
function rendererQuery() {
  const q = {};
  if (ARGS.demo) q.demo = ARGS.demoVariant;
  if (ARGS.tab && ARGS.tab !== 'all') q.tab = ARGS.tab;
  return q;
}

// Right-click, in the desktop window only. A page handler that calls preventDefault on its own
// contextmenu event wins: Chromium then doesn't raise this one. A screenshot run shows nothing.
let menuProbe = null;      // contextMenuChecks reads what would have shown
function attachContextMenu(win) {
  const wc = win.webContents;
  wc.on('context-menu', async (_e, params) => {
    // the formats only: this doesn't read what's on the clipboard
    const hasText = params.isEditable ? await clipboard.has('text/plain').catch(() => true) : false;
    if (win.isDestroyed()) return;
    const template = menuTemplate(params, hasText, wc, url => clipboard.writeText(url).catch(() => {}));
    if (ARGS.screenshot) { if (menuProbe) menuProbe(template); return; }
    if (template.length) Menu.buildFromTemplate(template).popup({ window: win });
  });
}

function createMainWindow() {
  const b = prefs.bounds || {};
  const size = ARGS.screenshot && ARGS.windowSize;
  mainWin = new BrowserWindow({
    width: size ? +size[1] : b.width || 1100,
    height: size ? +size[2] : b.height || 760,
    x: b.x, y: b.y,
    minWidth: 860,
    minHeight: 560,
    frame: false,
    show: false,
    backgroundColor: '#121612',
    title: 'Connor',
    icon: nativeImage.createFromPath(path.join(ASSETS, 'icon-256.png')),
    webPreferences: {
      preload: PRELOAD,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
      // a screenshot run behind another window counts as hidden, and its timers fall up to 40 s behind
      backgroundThrottling: !ARGS.screenshot,
      // a screenshot run draws offscreen and never shows a window, so it can't take the user's focus or
      // cover what they're doing; --show-window shows it, for watching a run
      offscreen: OFFSCREEN,
    },
  });
  if (OFFSCREEN) mainWin.webContents.setFrameRate(30);
  hardenContents(mainWin.webContents);
  attachContextMenu(mainWin);
  mainWin.loadFile(path.join(__dirname, '..', 'renderer', 'index.html'), { query: rendererQuery() });
  mainWin.once('ready-to-show', () => { if (!OFFSCREEN) mainWin.show(); });
  mainWin.on('maximize', () => mainWin.webContents.send('connor:win:maximized', true));
  mainWin.on('unmaximize', () => mainWin.webContents.send('connor:win:maximized', false));
  const saveBounds = () => {
    if (!mainWin.isMaximized() && !mainWin.isMinimized()) { prefs.bounds = mainWin.getBounds(); savePrefs(); }
  };
  mainWin.on('resized', saveBounds);
  mainWin.on('moved', saveBounds);
  mainWin.on('close', e => {
    if (!quitting && prefs.closeToTray && tray && !ARGS.screenshot) {
      e.preventDefault();
      mainWin.hide();
    }
  });
  mainWin.on('closed', () => { mainWin = null; if (!prefs.closeToTray) app.quit(); });
  if (ARGS.dev) mainWin.webContents.openDevTools({ mode: 'detach' });
}

function showMain() {
  if (!mainWin) createMainWindow();
  if (mainWin.isMinimized()) mainWin.restore();
  mainWin.show();
  mainWin.focus();
}

function createVrPanel() {
  vrPanel = new VrPanel({ frames, preload: PRELOAD, query: ARGS.demo ? { demo: ARGS.demoVariant } : {} });
  hardenContents(vrPanel.win.webContents);
}

function createOverlay() {
  cardShots = new CardShots({ preload: PRELOAD, harden: hardenContents });
  if (ARGS.screenshot) return;             // never put anything on the desktop from a screenshot run
  overlay = new DesktopOverlay({
    preload: PRELOAD,
    harden: hardenContents,
    onClear: reason => { if (control.open) control.request('overlay.clear', { reason }).catch(() => {}); },
  });
}

// ------------------------------------------------------------------ tray
function updateTray() {
  if (!tray) return;
  const st = core.state;
  tray.setToolTip(`Connor - core ${st}${ttsEnabled ? '' : ' (voice muted)'}`);
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: 'Show Connor', click: showMain },
    { type: 'separator' },
    {
      label: 'Mute voice', type: 'checkbox', checked: !ttsEnabled, enabled: control.open,
      click: item => {
        control.request('settings.update', { patch: { tts: { enabled: !item.checked } } })
          .catch(() => updateTray());
      },
    },
    { label: 'Stop speaking', enabled: control.open, click: () => control.request('tts.stop').catch(() => {}) },
    { type: 'separator' },
    { label: core.attach ? 'Reconnect to core' : 'Restart core', click: () => core.restart() },
    { type: 'separator' },
    { label: 'Quit Connor', click: () => { quitting = true; app.quit(); } },
  ]));
}

function createTray() {
  const img = nativeImage.createFromPath(path.join(ASSETS, 'icon-16.png'));
  img.addRepresentation({ scaleFactor: 2, buffer: fs.readFileSync(path.join(ASSETS, 'icon-32.png')) });
  tray = new Tray(img);
  tray.on('click', showMain);
  control.on('open', updateTray);
  control.on('close', updateTray);
  updateTray();
}

// ------------------------------------------------------------------ screenshots (dev)
const sleep = ms => new Promise(r => setTimeout(r, ms));

async function runScreenshots() {
  const out = path.resolve(ARGS.screenshot);
  const base = out.replace(/\.png$/i, '');
  fs.mkdirSync(path.dirname(out), { recursive: true });
  await new Promise(r => (mainWin.webContents.isLoading() ? mainWin.webContents.once('did-finish-load', r) : r()));
  await sleep(ARGS.delay);
  // ?demo=check drives real controls and takes as long as it takes: a fixed delay can cut it off
  const checksDone = () => mainWin.webContents.executeJavaScript('!!(window.__demoChecks && window.__demoChecks.done)').catch(() => true);
  for (let i = 0; ARGS.demoVariant === 'check' && i < 240 && !await checksDone(); i++) await sleep(500);
  const shots = [];
  if (ARGS.tab === 'all') {
    // the renderer's visible tabs (module tabs come and go with their modules)
    let ids = TABS;
    try {
      ids = await mainWin.webContents.executeJavaScript(
        "[...document.querySelectorAll('#tabs .tab:not(.hidden)')].map(b => b.dataset.tab)");
    } catch { /* fall back to the static list */ }
    for (const t of ids) {
      mainWin.webContents.send('connor:app', { action: 'tab', tab: t });
      await sleep(900);
      const img = await mainWin.webContents.capturePage();
      const f = `${base}-${t}.png`;
      fs.writeFileSync(f, img.toPNG());
      shots.push(f);
    }
  } else {
    if (ARGS.scrollTo && /^[\w-]+$/.test(ARGS.scrollTo)) {
      await mainWin.webContents.executeJavaScript(`(() => {
        const el = document.querySelector('.modsec[data-mod="${ARGS.scrollTo}"]');
        if (!el) return false;
        if (!el.classList.contains('open')) el.querySelector('.modhead')?.click();
        el.scrollIntoView({ block: 'start' });
        return true;
      })()`).catch(() => false);
      await sleep(900);
    }
    const img = await mainWin.webContents.capturePage();
    fs.writeFileSync(out, img.toPNG());
    shots.push(out);
  }
  if (vrPanel) {
    vrPanel.invalidate();
    await sleep(600);
    if (vrPanel.lastImage) {
      fs.writeFileSync(`${base}-panel.png`, vrPanel.lastImage.toPNG());
      shots.push(`${base}-panel.png`);
    }
  }
  if (ARGS.overlayShots) shots.push(...await runOverlayShots(base));
  // ?demo=check: the renderer has no test runner, so the demo drives the controls and reports here
  const checks = await mainWin.webContents.executeJavaScript('window.__demoChecks || null').catch(() => null);
  if (checks) {
    if (ARGS.demoVariant === 'check') {
      for (const r of [...await themeDeliveryChecks(), ...await contextMenuChecks(), ...await vrPanelClockChecks(), ...await captionClipChecks()]) {
        if (r.pass) checks.passed++;
        else { checks.failed++; checks.failures.push(r); }
      }
    }
    console.log('DEMO CHECKS', JSON.stringify(checks));
  } else if (ARGS.demoVariant === 'check') {
    const got = await mainWin.webContents.executeJavaScript('JSON.stringify(window.__demoProgress || null)').catch(e => `unreadable: ${e && e.message}`);
    console.log('DEMO CHECKS DID NOT FINISH', got);
  }
  console.log('SCREENSHOTS', JSON.stringify(shots), 'panel', JSON.stringify(vrPanel && vrPanel.lastImage ? vrPanel.lastImage.getSize() : null),
    'frames', JSON.stringify(vrPanel ? vrPanel.stats : {}));
  if (cardShots) cardShots.destroy();
  quitting = true;
  stopped = true;
  control.close();
  frames.close();
  await core.stop();
  app.exit(0);
}

/** The renderer's checks can't see other pages, so ?demo=check ends here: the VR panel, the overlay
 *  page and the card page each take a theme, offscreen as always. */
async function themeDeliveryChecks() {
  const out = [];
  const ok = (name, pass, detail = '') => out.push({ name, pass: !!pass, detail: pass ? '' : String(detail) });
  const theme = { preset: 'amber', overrides: { accent: '#d0a040' } };
  const json = JSON.stringify(theme);
  const names = ['--accent', '--text', '--text-dim', '--panel', '--title-a', '--bg0'];
  const read = wc => wc.executeJavaScript(`Object.fromEntries(${JSON.stringify(names)}.map(n => [n, getComputedStyle(document.documentElement).getPropertyValue(n).trim()]))`);
  const same = (got, want) => names.every(n => got[n] === want[n]);
  const show = (got, want) => names.filter(n => got[n] !== want[n]).map(n => `${n}: ${got[n]}, wanted ${want[n]}`).join(' ');
  let overlayWin = null;
  try {
    const want = await mainWin.webContents.executeJavaScript(`import('./theme.js').then(m => ({
      desk: m.themeVars(${json}, 'desktop'), vr: m.themeVars(${json}, 'vr'), deskBase: m.themeVars(null, 'desktop'), vrBase: m.themeVars(null, 'vr') }))`);

    const panel = vrPanel.win.webContents;
    let got = await read(panel);
    ok('vr panel: its own brighter text by default', same(got, want.vrBase) && got['--text'] === '#c8e2bc' && got['--text-dim'] === '#8eaa83', show(got, want.vrBase));
    ok('vr panel: takes a theme', await panel.executeJavaScript(`window.__demoTheme(${json})`) === true);
    got = await read(panel);
    ok('vr panel: the theme reaches its variables, with its own text', same(got, want.vr), show(got, want.vr));
    ok('vr panel: the same theme again repaints nothing', await panel.executeJavaScript(`window.__demoTheme(${json})`) === false);
    await panel.executeJavaScript('window.__demoTheme(null)');
    got = await read(panel);
    ok('vr panel: back to the default', same(got, want.vrBase), show(got, want.vrBase));

    // what main holds for a window that isn't loaded yet, and hands over when it is
    const sent = [];
    const stub = Object.assign(Object.create(DesktopOverlay.prototype), { ready: false, modules: null, pending: null, pendingClocks: [], pendingCaption: null, theme: null,
      _layout() {}, win: { isDestroyed: () => false, webContents: { send: (_c, m) => sent.push(m) } } });
    stub.setTheme(theme);
    ok('overlay: nothing goes to a page still loading', !sent.length, JSON.stringify(sent));
    stub._onReady(stub.win.webContents);
    ok('overlay: the theme goes when the page is ready', sent.length === 1 && sent[0].type === 'theme' && sent[0].theme === theme, JSON.stringify(sent));
    stub.setTheme(null);
    ok('overlay: a change goes at once', sent.length === 2 && sent[1].type === 'theme' && sent[1].theme === null, JSON.stringify(sent));

    overlayWin = new BrowserWindow({
      show: false, width: 600, height: 300, frame: false,
      webPreferences: { offscreen: true, preload: PRELOAD, contextIsolation: true, sandbox: true, backgroundThrottling: false },
    });
    await overlayWin.loadFile(path.join(__dirname, '..', 'overlay', 'index.html'));
    await sleep(300);
    got = await read(overlayWin.webContents);
    ok('overlay: the default as it was', same(got, want.deskBase), show(got, want.deskBase));
    overlayWin.webContents.send('connor:overlay', { type: 'theme', theme });
    await sleep(300);
    got = await read(overlayWin.webContents);
    ok('overlay: the message reaches its variables', same(got, want.desk), show(got, want.desk));
    overlayWin.webContents.send('connor:overlay', { type: 'theme', theme: null });
    await sleep(300);
    got = await read(overlayWin.webContents);
    ok('overlay: and back', same(got, want.deskBase), show(got, want.deskBase));

    const card = { kind: 'text', data: { title: 'Colors', body: 'A card picture.' } };
    cardShots.setTheme(theme);
    const shot = await cardShots.render(card);
    got = await read(cardShots.win.webContents);
    ok('card picture: drawn in the theme', shot.png.length > 0 && same(got, want.desk), show(got, want.desk));
    cardShots.setTheme(null);
    await cardShots.render(card);
    got = await read(cardShots.win.webContents);
    ok('card picture: and back', same(got, want.deskBase), show(got, want.deskBase));
  } catch (e) {
    ok('theme delivery checks ran to the end', false, e && e.stack);
  }
  if (overlayWin && !overlayWin.isDestroyed()) overlayWin.destroy();
  return out;
}

/** The VR panel's clocks in the real page, in real time, counting the paints Chromium makes (each one is
 *  a 5.2 MB frame in the headset): coarse out of view, in seconds on one tick while in view, right at
 *  once on coming into view, and back to coarse without a paint of its own on leaving. The panel page
 *  is told what the core would tell it in `vr.status`. Only paints that touch the clock count: the
 *  header's time changes on a timer of its own. */
async function vrPanelClockChecks() {
  const out = [];
  const ok = (name, pass, detail = '') => out.push({ name, pass: !!pass, detail: pass ? '' : String(detail) });
  try {
    const wc = vrPanel.win.webContents;
    const js = code => wc.executeJavaScript(code);
    const texts = () => js('window.__demoClocks()');
    const exact = t => /^(\d+d )?(\d+:)?\d\d:\d\d$/.test(t);
    const coarse = t => /^(0:\d\d|\d+ min|\d+ h \d\d min|\d+ d \d\d h)$/.test(t);
    let paints = 0, box = null;                        // box: where the clock is on the page
    const count = (_e, d) => {
      if (box && d.x < box.right && d.x + d.width > box.left && d.y < box.bottom && d.y + d.height > box.top) paints++;
    };
    wc.on('paint', count);
    await js('window.__demoQuiet()');                  // the demo's confirmation counts down every second
    await js('window.__demoView(false)');
    await sleep(700);
    box = await js(`(() => { const r = document.querySelector('.countup[data-since]').getBoundingClientRect();
      return { left: r.left, right: r.right, top: r.top, bottom: r.bottom }; })()`);
    ok('vr panel clocks: the header time is written only when it changes', await js(`(() => {
      const el = document.getElementById('vclock'), seen = new MutationObserver(() => {});
      el.textContent = '';
      window.__demoClockTick();
      const was = el.textContent;
      seen.observe(el, { childList: true, characterData: true, subtree: true });
      window.__demoClockTick();
      const writes = seen.takeRecords().length;
      seen.disconnect();
      return was !== '' && (writes === 0 || el.textContent !== was);
    })()`));
    await sleep(300);
    // the in-view tick is on the second: leave half way between, so its paint is not counted as one after
    const midSecond = () => sleep((1500 - Date.now() % 1000) % 1000);
    const watch = async ms => {                        // paints and distinct readings over a stretch
      const p0 = paints, seen = new Set([(await texts()).join('|')]);
      const end = Date.now() + ms;
      while (Date.now() < end) { await sleep(100); seen.add((await texts()).join('|')); }
      return { paints: paints - p0, readings: seen.size };
    };
    const base = await texts();
    ok('vr panel clocks: the demo has a running stopwatch on the panel', base.length === 1, JSON.stringify(base));
    ok('vr panel clocks: out of view they read coarse', base.every(coarse), JSON.stringify(base));
    const still = await watch(2600);
    ok('vr panel clocks: out of view nothing is painted for them', still.paints <= 1 && still.readings <= 2, JSON.stringify(still));

    await js('window.__demoView(true)');
    const at = await texts();
    ok('vr panel clocks: in view they read in seconds at once', at.length === 1 && at.every(exact), JSON.stringify(at));
    const run = await watch(3600);
    ok('vr panel clocks: in view the reading changes each second', run.readings >= 3 && run.readings <= 5, JSON.stringify(run));
    ok('vr panel clocks: ... in about one paint a second', run.paints >= 2 && run.paints <= 6, JSON.stringify(run));
    await js('window.__demoView(true)');
    const same = await watch(1500);
    ok('vr panel clocks: told it is in view again changes nothing', same.paints <= 3 && same.readings <= 3, JSON.stringify(same));

    await midSecond();
    const before = paints, held = await texts();
    await js('window.__demoView(false)');
    await sleep(150);
    ok('vr panel clocks: leaving view paints nothing at once', paints === before && (await texts()).join('|') === held.join('|'), `${paints - before} paints`);
    const away = await watch(2600);
    ok('vr panel clocks: out of view again they are coarse as before', away.paints <= 1 && away.readings <= 2, JSON.stringify(away));
    await js('window.__demoView(true)');
    ok('vr panel clocks: back in view they are exact at once', (await texts()).every(exact), JSON.stringify(await texts()));
    await js('window.__demoView(false)');
    await js('window.__demoHello(true)');
    // the reading it left was exact too, so only a count shows it ticks. 3.6 s holds 3 ticks (4 readings) and
    // asks for 3: one tick lost to a busy machine still passes, a clock that stopped (1) or ticks at half speed (2) doesn't
    const hi = await watch(3600);
    ok('vr panel clocks: a page that connects while it is in view counts in seconds', (await texts()).every(exact) && hi.readings >= 3, JSON.stringify(hi));
    await midSecond();
    await js('window.__demoHello(false)');
    await sleep(200);                                  // a hello redraws the panel: not the clock's doing
    const late = await watch(2200);                    // two seconds' marks: a clock still counting shows both
    ok('vr panel clocks: ... and a hello that says it is not in view stops them painting', late.paints <= 1 && late.readings <= 2, JSON.stringify(late));
    await js('window.__demoView(false)');
    wc.removeListener('paint', count);
  } catch (e) {
    ok('vr panel clock checks ran to the end', false, e && e.stack);
  }
  return out;
}

/** The desktop reply card in the real overlay page, offscreen: a page the core cuts to 46 columns is
 *  measured in Verdana 12 px, where capitals are wider than the lowercase it was sized by, and none
 *  may reach past the clamp (the desktop's last line would be cut mid-answer). The pages are what
 *  connor/caption.py `paginate` makes of an all-caps reply (4 pages, then one of the widest letters
 *  at its fullest: 5 lines, and the 6 a one-page reply holds). */
async function captionClipChecks() {
  const out = [];
  const ok = (name, pass, detail = '') => out.push({ name, pass: !!pass, detail: pass ? '' : String(detail) });
  let win = null;
  try {
    const caps = [
      'THE QUICK BROWN FOX JUMPS OVER THE LAZY DOG NEAR THE RIVERBANK. MEANWHILE THE OWL WATCHES FROM A TALL PINE TREE, THINKING ABOUT BREAKFAST! IS ANYBODY GOING TO WAKE THE SLEEPY BADGER UP BEFORE NOON?',
      'NOBODY ANSWERS, SO THE BADGER SLEEPS ON THROUGH THE WHOLE BRIGHT MORNING. THE QUICK BROWN FOX JUMPS OVER THE LAZY DOG NEAR THE RIVERBANK. MEANWHILE THE OWL WATCHES FROM A TALL PINE TREE, THINKING ABOUT BREAKFAST!',
      'IS ANYBODY GOING TO WAKE THE SLEEPY BADGER UP BEFORE NOON? NOBODY ANSWERS, SO THE BADGER SLEEPS ON THROUGH THE WHOLE BRIGHT MORNING. THE QUICK BROWN FOX JUMPS OVER THE LAZY DOG NEAR THE RIVERBANK.',
      'MEANWHILE THE OWL WATCHES FROM A TALL PINE TREE, THINKING ABOUT BREAKFAST! IS ANYBODY GOING TO WAKE THE SLEEPY BADGER UP BEFORE NOON? NOBODY ANSWERS, SO THE BADGER SLEEPS ON THROUGH THE WHOLE BRIGHT MORNING.',
    ];
    const wide = 'WOMEN MOVED DOWN HOMEWORK MOMMY WHO MEDDLED WITH DOOM ODD QUOTA WHOM MAYHEM WOMEN MOVED DOWN HOMEWORK MOMMY WHO MEDDLED WITH DOOM ODD QUOTA WHOM MAYHEM WOMEN MOVED DOWN HOMEWORK MOMMY WHO MEDDLED WITH DOOM ODD QUOTA WHOM';
    const wideOne = `${wide} MAYHEM WOMEN MOVED DOWN HOMEWORK MOMMY WHO`;
    const pages = [...caps.map((t, i) => [`caps page ${i + 1} / 4`, t, `${i + 1} / 4`]), ['widest letters, a page of 5 lines', wide, '2 / 4'],
      ['widest letters, a one-page reply of 6 lines', wideOne, '']];
    win = new BrowserWindow({ show: false, width: 1280, height: 580, frame: false, enableLargerThanScreen: true,
      webPreferences: { offscreen: true, preload: PRELOAD, contextIsolation: true, sandbox: true, backgroundThrottling: false } });
    win.webContents.setFrameRate(30);
    await win.loadFile(path.join(__dirname, '..', 'overlay', 'index.html'), { query: { backdrop: '1' } });
    for (const [name, text, no] of pages) {
      await win.webContents.executeJavaScript(`window.__demoClear(); window.__demoCaption('', '', 'top_center', 1, 1, ${JSON.stringify(text)}, ${JSON.stringify(no)})`);
      await sleep(250);
      const m = await win.webContents.executeJavaScript(`(() => {
        const t = document.querySelector('.capreply .t'), cs = getComputedStyle(t), lh = parseFloat(cs.lineHeight);
        const shown = t.getBoundingClientRect().height, was = t.style.webkitLineClamp;
        t.style.webkitLineClamp = 'none';
        const all = t.getBoundingClientRect().height;
        t.style.webkitLineClamp = was;
        return { clamp: Number(cs.webkitLineClamp), shown: Math.round(shown / lh * 10) / 10, all: Math.round(all / lh * 10) / 10 };
      })()`);
      ok(`desktop reply card: ${name} is not cut by the line clamp`, m.all <= m.clamp + 0.05, JSON.stringify(m));
    }
  } catch (e) {
    ok('desktop reply card checks ran to the end', false, e && e.stack);
  }
  if (win) win.destroy();
  return out;
}

/** Real right-clicks in the real window, on a real chat post and on elements put there for this, so
 *  it's Chromium saying what a password field is. A screenshot run shows no menu, and nothing is
 *  clicked on one, so the clipboard is never written. */
async function contextMenuChecks() {
  const out = [];
  const ok = (name, pass, detail = '') => out.push({ name, pass: !!pass, detail: pass ? '' : String(detail) });
  const wc = mainWin.webContents;
  const js = code => wc.executeJavaScript(code);
  const labelsOf = t => (t ? t.filter(i => i.label).map(i => i.label) : null);
  const enabledOf = (t, label) => !!(t && t.find(i => i.label === label && i.enabled));
  const same = (got, want) => JSON.stringify(got) === JSON.stringify(want);
  // what would show for a right-click at this point, or null if Chromium raised nothing in time
  const rightClickAt = async ({ x, y }) => {
    const shown = new Promise(res => {
      const timer = setTimeout(() => res(null), 2500);
      menuProbe = t => { clearTimeout(timer); res(t); };
    });
    const at = { x: Math.round(x), y: Math.round(y) };
    wc.sendInputEvent({ type: 'mouseMove', ...at });
    wc.sendInputEvent({ type: 'mouseDown', ...at, button: 'right', clickCount: 1 });
    wc.sendInputEvent({ type: 'mouseUp', ...at, button: 'right', clickCount: 1 });
    const t = await shown;
    menuProbe = null;
    return t;
  };
  const centre = `const r = el.getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2 };`;
  const rightClick = async (name, prepare = '') => rightClickAt(await js(`(() => {
    getSelection().removeAllRanges();
    const el = document.querySelector('#menucheck [data-c="${name}"]');
    ${prepare}
    ${centre}
  })()`));
  try {
    ok('right-click: only the desktop window listens', wc.listenerCount('context-menu') === 1
      && vrPanel.win.webContents.listenerCount('context-menu') === 0);

    wc.send('connor:app', { action: 'tab', tab: 'chat' });
    await sleep(500);
    const post = await js(`(() => {
      const el = [...document.querySelectorAll('.transcript:not(.hidden) .post .text')].find(e => e.textContent.trim());
      if (!el) return null;
      el.scrollIntoView({ block: 'center' });
      const s = getSelection();
      s.selectAllChildren(el);
      const r = s.getRangeAt(0).getClientRects()[0];
      return r ? { text: s.toString(), x: r.left + Math.min(r.width / 2, 20), y: r.top + r.height / 2 } : null;
    })()`);
    ok('right-click: a chat message can be selected', post && post.text.trim(), JSON.stringify(post));
    if (post) {
      const t = await rightClickAt(post);
      ok('right-click: selected chat text offers Copy', same(labelsOf(t), ['Copy']), JSON.stringify(labelsOf(t)));
    }

    await js(`(() => new Promise(done => {
      const box = document.createElement('div');
      box.id = 'menucheck';
      box.style.cssText = 'position:fixed;left:30px;top:60px;z-index:99999;width:400px;padding:8px;display:flex;flex-direction:column;gap:6px;background:var(--panel)';
      const add = (tag, name, props = {}, style = '') => { const e = Object.assign(document.createElement(tag), props); e.dataset.c = name; e.style.cssText = style; box.append(e); return e; };
      const long = 'some words in a box to select '.repeat(6);
      add('p', 'text', { textContent: 'Some plain words to select on the page.' });
      add('div', 'blank', {}, 'height:24px');
      add('input', 'box', { type: 'text', value: long }, 'width:100%');
      add('textarea', 'area', { value: long }, 'width:100%');
      add('input', 'password', { type: 'password', value: long }, 'width:100%');
      add('input', 'check', { type: 'checkbox' });
      add('a', 'link', { href: 'https://example.com/page', textContent: 'A link somewhere' }, 'align-self:flex-start');
      const img = add('img', 'image', { src: 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7' }, 'width:32px;height:32px;align-self:flex-start');
      document.body.append(box);
      img.decode().catch(() => {}).then(done);
    }))()`);
    const selectIt = 'el.focus(); el.select();';
    const collapse = 'el.focus(); el.setSelectionRange(0, 0);';
    let t = await rightClick('text', 'getSelection().selectAllChildren(el);');
    ok('right-click: selected text offers Copy', same(labelsOf(t), ['Copy']), JSON.stringify(labelsOf(t)));
    t = await rightClick('blank');
    ok('right-click: nothing to offer means no menu', t && !t.length, JSON.stringify(labelsOf(t)));
    t = await rightClick('check');
    ok('right-click: a checkbox has nothing to offer', t && !t.length, JSON.stringify(labelsOf(t)));
    for (const name of ['box', 'area']) {
      t = await rightClick(name, collapse);
      ok(`right-click: ${name} offers every edit`, same(labelsOf(t), ['Cut', 'Copy', 'Paste', 'Select all']), JSON.stringify(labelsOf(t)));
      ok(`right-click: ${name} with nothing selected can't cut or copy`, !enabledOf(t, 'Cut') && !enabledOf(t, 'Copy') && enabledOf(t, 'Select all'), JSON.stringify(t));
      t = await rightClick(name, selectIt);
      ok(`right-click: ${name} with text selected can cut and copy`, enabledOf(t, 'Cut') && enabledOf(t, 'Copy'), JSON.stringify(t));
    }
    t = await rightClick('password', collapse);
    ok('right-click: a password field offers Paste only', same(labelsOf(t), ['Paste']), JSON.stringify(labelsOf(t)));
    t = await rightClick('password', selectIt);
    ok('right-click: and with its text selected', same(labelsOf(t), ['Paste']), JSON.stringify(labelsOf(t)));
    t = await rightClick('link');
    ok('right-click: a link offers Copy link', same(labelsOf(t), ['Copy link']), JSON.stringify(labelsOf(t)));
    t = await rightClick('image');
    ok('right-click: an image offers Copy image', same(labelsOf(t), ['Copy image']), JSON.stringify(labelsOf(t)));
  } catch (e) {
    ok('right-click checks ran to the end', false, e && e.stack);
  }
  menuProbe = null;
  await js(`getSelection().removeAllRanges(); document.getElementById('menucheck')?.remove();`).catch(() => {});
  return out;
}

/** The overlay island in demo cards and the card PNG path, offscreen: nothing reaches the desktop. */
async function runOverlayShots(base) {
  const out = [];
  const demo = await mainWin.webContents.executeJavaScript(
    "import('./demo.js').then(m => m.demoCards().map(c => ({ kind: c.kind, data: c.data })))");
  const pick = kind => demo.find(c => c.kind === kind);
  // the colors of this run (--demo-variant theme-<preset>), here as the settings event would bring them
  const theme = await mainWin.webContents.executeJavaScript("window.__connor.store.get('ui.theme') || null");
  cardShots.setTheme(theme);
  const win = new BrowserWindow({
    show: false, width: 1280, height: 580, frame: false, enableLargerThanScreen: true,
    backgroundColor: '#2c3a4a',
    webPreferences: { offscreen: true, preload: PRELOAD, contextIsolation: true, sandbox: true, backgroundThrottling: false },
  });
  let last = null;
  win.webContents.on('paint', (_e, _d, image) => { last = image; });
  win.webContents.setFrameRate(30);
  await win.loadFile(path.join(__dirname, '..', 'overlay', 'index.html'), { query: { backdrop: '1' } });
  await win.webContents.executeJavaScript(`window.__demoTheme(${JSON.stringify(theme)})`);
  const scenes = [['weather', 'top_center', 1, 1], ['price', 'top_center', 1, 1], ['song', 'top_center', 1, 1],
    ['images', 'top_center', 1, 1], ['timer', 'top_left', 1, 1], ['text', 'top_right', 1.3, 0.85]];
  for (const [kind, position, scale, opacity] of scenes) {
    const card = pick(kind);
    if (!card) continue;
    await win.webContents.executeJavaScript(`window.__demoShow(${JSON.stringify(card)}, '${position}', ${scale}, ${opacity})`);
    await sleep(900);
    win.webContents.invalidate();
    await sleep(150);
    if (last) {
      const f = `${base}-overlay-${kind}.png`;
      fs.writeFileSync(f, last.toPNG());
      out.push(f);
    }
  }
  // the transcription caption: alone, keeping the newest two lines, and under a card; then the
  // reply under it, a short one, a long one, one page of a paged reply, under a card, and with no caption
  const long = 'Set a timer for ten minutes and remind me to check the oven when it goes off, '
    + 'then turn the music down a little while I am on this call and read me the shopping list';
  const asked = 'What is the weather like this weekend';
  const short = 'Mostly sunny on Saturday and a little rain on Sunday afternoon.';
  const longer = `${short} It should stay mild through both days, with the warmest part around two in the afternoon. `.repeat(5);
  // (a page is what the core cuts to fit, at most five lines of 46 characters with several: the second of four here)
  const page = 'Meanwhile the owl watches from a tall pine tree, thinking about breakfast! Is anybody going to wake the sleepy badger up before noon?';
  const caps = [['listening', 'Listening', 'listening', null, ''], ['partial', long, 'partial', null, ''],
    ['final', asked, 'final', null, ''], ['under-card', asked, 'final', 'weather', ''],
    ['reply', asked, 'final', null, short], ['reply-long', asked, 'final', null, longer],
    ['reply-paged', asked, 'final', null, page, '2 / 4'],
    ['reply-under-card', asked, 'final', 'weather', short], ['reply-alone', '', '', null, short]];
  for (const [name, text, state, kind, reply, pageNo = ''] of caps) {
    const card = kind && pick(kind);
    await win.webContents.executeJavaScript(`window.__demoClear();
      window.__demoCaption(${JSON.stringify(text)}, '${state}', 'top_center', 1, 1, ${JSON.stringify(reply)}, ${JSON.stringify(pageNo)});
      ${card ? `window.__demoShow(${JSON.stringify(card)})` : ''}`);
    await sleep(900);
    win.webContents.invalidate();
    await sleep(150);
    if (last) {
      const f = `${base}-overlay-caption-${name}.png`;
      fs.writeFileSync(f, last.toPNG());
      out.push(f);
    }
  }
  win.destroy();
  for (const kind of ['weather', 'images', 'system', 'discord_draft', 'coding_task']) {
    const card = pick(kind);
    if (!card) continue;
    const { png, width, height } = await cardShots.render(card);
    const f = `${base}-card-${kind}.png`;
    fs.writeFileSync(f, png);
    out.push(f);
    console.log('CARD PNG', kind, width, height, png.length);
  }
  // Copy image / Save PNG are hover-only: show them for the picture
  mainWin.webContents.send('connor:app', { action: 'tab', tab: 'chat' });
  await sleep(800);
  await mainWin.webContents.executeJavaScript(`(() => {
    const all = [...document.querySelectorAll('.transcript:not(.hidden) .card-acts')];
    all.forEach(e => { e.style.display = 'inline-flex'; });
    if (all[0]) all[0].closest('.card').scrollIntoView({ block: 'start' });
  })()`);
  await sleep(400);
  const chat = `${base}-chat-card-actions.png`;
  fs.writeFileSync(chat, (await mainWin.webContents.capturePage()).toPNG());
  out.push(chat);
  return out;
}

// ------------------------------------------------------------------ lifecycle
// Why the app ended, in data/logs/electron-exit.log. A "started" line with no "exit" after it means
// Electron was killed from outside or crashed: this process got no chance to write anything.
function exitLog(what) {
  if (ARGS.screenshot || DEMO_ONLY) return;
  try {
    const dir = path.join(__dirname, '..', '..', 'data', 'logs');
    fs.mkdirSync(dir, { recursive: true });
    fs.appendFileSync(path.join(dir, 'electron-exit.log'), `${new Date().toISOString()} pid ${process.pid} ${what}\n`);
  } catch { /* logging must never stop a quit */ }
}
exitLog('started');
app.on('before-quit', () => exitLog(`before-quit (window closed by user or tray Quit; closeToTray=${prefs.closeToTray})`));
app.on('render-process-gone', (e, wc, d) => exitLog(`renderer gone: ${d.reason} (${d.exitCode}) ${wc.getURL().slice(-40)}`));
app.on('child-process-gone', (e, d) => exitLog(`child gone: ${d.type} ${d.reason} (${d.exitCode})`));
process.on('uncaughtException', e => exitLog(`uncaught: ${e && e.stack ? e.stack.slice(0, 400) : e}`));
process.on('exit', code => exitLog(`exit code ${code}`));

app.on('second-instance', showMain);

app.whenReady().then(() => {
  loadPrefs();
  createMainWindow();
  createVrPanel();
  createOverlay();
  if (!ARGS.screenshot) createTray();
  core.start();
  if (ARGS.screenshot) runScreenshots().catch(e => { console.error(e); app.exit(1); });
  const quitAfter = Number(argValue('--quit-after'));   // dev: exercise the normal Quit path
  if (quitAfter > 0) setTimeout(() => { console.log('quit-after: quitting'); quitting = true; app.quit(); }, quitAfter);
});

app.on('window-all-closed', () => {
  // keep running in the tray; the offscreen panel window also keeps the app alive
});

let stopped = false;
app.on('before-quit', () => { quitting = true; if (overlay) overlay.shutdown(); });
app.on('will-quit', e => {
  if (stopped) return;
  e.preventDefault();
  stopped = true;
  control.close();
  frames.close();
  if (vrPanel) vrPanel.destroy();
  if (overlay) overlay.shutdown();
  if (cardShots) cardShots.destroy();
  core.stop().finally(() => app.quit());
});
