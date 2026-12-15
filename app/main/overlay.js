// Desktop overlay window: cards drop down from the top of the screen (app/overlay/index.html), and
// the transcription caption hangs in the same window, beside them: a card never ends the caption
// and the caption never holds a card back.
//
// The core decides everything (connor/overlay.py: which cards, the queue, silence while in VR;
// connor/caption.py: what the caption says, about 4 updates a second at most, when it goes).
// This file only owns the window. Rules that must never break:
//   * click-through for its whole area, always: setIgnoreMouseEvents(true) with no forwarding;
//   * never focused: focusable:false + showInactive, no taskbar or Alt-Tab entry (toolbar window);
//   * topmost, re-asserted while something shows. Exclusive-fullscreen games can't be drawn over;
//   * hidden while nothing shows, and no timer runs then. The window is only created when the
//     first card arrives and is destroyed when the overlay is turned off;
//   * nothing can bring it back after quitting: shutdown() closes it for good.
'use strict';
const { BrowserWindow, ipcMain, powerMonitor, screen } = require('electron');
const path = require('path');

const BASE_W = 460;              // window at scale 1 (DIP); the island inside is narrower
const BASE_H = 560;              // the tallest card with the caption and a reply under it
const HIDE_FALLBACK_MS = 900;    // the page reports the end of the retract animation before this
const REASSERT_MS = 3000;        // while showing: stay above other topmost windows
const DEFAULTS = { enabled: false, caption: 'said_reply', position: 'top_center', monitor: '', scale: 1, opacity: 1 };

class DesktopOverlay {
  /**
   * @param {object} o
   * @param {string} o.preload
   * @param {(wc: Electron.WebContents) => void} o.harden
   * @param {(reason: string) => void} o.onClear  sleep or lock: tell the core to drop its queue
   */
  constructor({ preload, harden, onClear }) {
    this.preload = preload;
    this.harden = harden;
    this.onClear = onClear;
    this.s = { ...DEFAULTS };
    this.win = null;
    this.ready = false;
    this.active = false;             // a card is showing or retracting
    this.captioning = false;         // the transcription caption is up
    this.closed = false;
    this.pending = null;             // the show message waiting for the page to load
    this.pendingCaption = null;      // the same for the caption
    this.pendingClocks = [];         // timers ending and stopwatches changing, for that show message
    this.modules = null;
    this.theme = null;               // settings.ui.theme, as a message for the page
    this._hideTimer = null;
    this._topTimer = null;

    ipcMain.on('connor:overlay:ready', e => this._onReady(e.sender));
    // (a caption sent while the page's idle was on its way: the page shows it, so the window stays)
    ipcMain.on('connor:overlay:idle', e => { if (this._mine(e.sender) && !this.captioning) this._hide(); });
    const relayout = () => { if (this.active || this.captioning) this._layout(); };
    screen.on('display-metrics-changed', relayout);
    screen.on('display-added', relayout);
    screen.on('display-removed', relayout);
    const sleep = reason => () => { this.clear(); this.onClear(reason); };
    powerMonitor.on('suspend', sleep('suspend'));
    powerMonitor.on('lock-screen', sleep('lock'));
  }

  _mine(sender) { return !!this.win && !this.win.isDestroyed() && sender === this.win.webContents; }

  _create() {
    const win = new BrowserWindow({
      show: false,
      width: BASE_W,
      height: BASE_H,
      frame: false,
      thickFrame: false,
      transparent: true,
      backgroundColor: '#00000000',
      hasShadow: false,
      roundedCorners: false,
      resizable: false,
      movable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      focusable: false,
      skipTaskbar: true,
      alwaysOnTop: true,
      type: 'toolbar',              // WS_EX_TOOLWINDOW: no Alt-Tab entry
      title: 'Connor overlay',
      webPreferences: {
        preload: this.preload,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        spellcheck: false,
        backgroundThrottling: false,
      },
    });
    win.setIgnoreMouseEvents(true);
    win.setAlwaysOnTop(true, 'screen-saver');
    win.setMenu(null);
    this.harden(win.webContents);
    win.webContents.on('render-process-gone', () => this._destroy());
    win.on('closed', () => { if (this.win === win) { this.win = null; this.ready = false; this.active = this.captioning = false; this._stop(); } });
    win.loadFile(path.join(__dirname, '..', 'overlay', 'index.html'));
    this.win = win;
    this.ready = false;
    return win;
  }

  _destroy() {
    const win = this.win;
    this.win = null;
    this.ready = false;
    this.active = this.captioning = false;
    this._stop();
    if (win && !win.isDestroyed()) win.destroy();
  }

  _stop() {
    clearTimeout(this._hideTimer);
    clearInterval(this._topTimer);
    this._hideTimer = this._topTimer = null;
  }

  _onReady(sender) {
    if (!this._mine(sender)) return;
    this.ready = true;
    this._layout();
    if (this.theme) this._send(this.theme);
    if (this.modules) this._send(this.modules);
    if (this.pending) { const m = this.pending; this.pending = null; this._send(m); }
    for (const m of this.pendingClocks.splice(0)) this._send(m);
    if (this.pendingCaption) { const m = this.pendingCaption; this.pendingCaption = null; this._send(m); }
  }

  _send(msg) {
    if (this.win && !this.win.isDestroyed() && this.ready) this.win.webContents.send('connor:overlay', msg);
  }

  _display() {
    const id = String(this.s.monitor || '');
    return (id && screen.getAllDisplays().find(d => String(d.id) === id)) || screen.getPrimaryDisplay();
  }

  _layout() {
    const win = this.win;
    if (!win || win.isDestroyed()) return;
    const scale = Math.min(2, Math.max(0.6, Number(this.s.scale) || 1));
    const wa = this._display().workArea;
    const width = Math.min(wa.width, Math.round(BASE_W * scale));
    const height = Math.min(wa.height, Math.round(BASE_H * scale));
    const x = this.s.position === 'top_left' ? wa.x
      : this.s.position === 'top_right' ? wa.x + wa.width - width
        : wa.x + Math.round((wa.width - width) / 2);
    const b = { x, y: wa.y, width, height };
    win.setBounds(b);
    // moving onto a monitor with another DPI scale can land at the old size: set it again there
    const got = win.getBounds();
    if (got.width !== width || got.height !== height) win.setBounds(b);
    this._send({ type: 'layout', position: this.s.position, scale, opacity: this.s.opacity });
  }

  _assert() {
    const win = this.win;
    if (!win || win.isDestroyed()) return;
    win.setIgnoreMouseEvents(true);
    win.setAlwaysOnTop(true, 'screen-saver');
    win.moveTop();
  }

  _hide() {
    this.active = this.captioning = false;
    this._stop();
    if (this.win && !this.win.isDestroyed()) {
      this.win.hide();
      if (!this._wanted()) this._destroy();     // Test with the overlay off: leave nothing behind
    }
  }

  /** Something may need the window again soon, so it stays, hidden, with nothing running. */
  _wanted() { return !!this.s.enabled || this.s.caption !== 'off'; }

  /** The fallback ran out without the page's idle: the cards are done, whatever else is up. */
  _settle() {
    this._hideTimer = null;
    if (this.captioning) {
      this.active = false;
      this._send({ type: 'clear-cards' });
    } else this.clear();
  }

  /** Stay on top while anything shows. */
  _holdTop() {
    this._assert();
    if (!this._topTimer) this._topTimer = setInterval(() => this._assert(), REASSERT_MS);
  }

  // ---------------------------------------------------------------- from the core
  /** `settings.overlay` changed (or just arrived). */
  apply(s) {
    this.s = { ...DEFAULTS, ...(s || {}) };
    if (!this.win) return;
    if (this.active || this.captioning) this._layout();
    else if (!this._wanted()) this._destroy();
  }

  /** User modules' card renderers (hello / modules.changed), so their cards draw here too. */
  setModules(modules, core) {
    this.modules = { type: 'modules', modules, port: core.port, token: core.token };
    this._send(this.modules);
  }

  /** settings.ui.theme changed (or just arrived). One message to the page, and only if it's loaded;
   *  a window that loads later gets it in _onReady. No window is made or shown for it. */
  setTheme(theme) {
    this.theme = { type: 'theme', theme: theme || null };
    this._send(this.theme);
  }

  /** `overlay.show` {id, card, seconds, test} */
  show(msg) {
    if (this.closed) return;
    clearTimeout(this._hideTimer);
    this._hideTimer = null;
    const win = this.win && !this.win.isDestroyed() ? this.win : this._create();
    const m = { type: 'show', ...msg };
    this.active = true;
    this._layout();
    if (this.ready) this._send(m); else this.pending = m;
    if (!win.isVisible()) win.showInactive();
    this._holdTop();
  }

  /** `timer.ended` or `stopwatch.update`: the card on the page follows it. With no card up it's nobody's
   *  business here (a card still to come has it from the core), so no window is made, shown or woken. */
  clockEvent(event, data) {
    const m = { type: 'clock', event, data };
    if (this.pending) this.pendingClocks = [...this.pendingClocks, m].slice(-8);
    else if (this.active) this._send(m);
  }

  /** `overlay.dismiss`: retract, then hide. */
  dismiss() {
    if (!this.win || !this.active) return;
    this.pending = null;
    this._send({ type: 'hide' });
    clearTimeout(this._hideTimer);
    this._hideTimer = setTimeout(() => this._settle(), HIDE_FALLBACK_MS);
  }

  /** `overlay.caption` {text, state, reply?, page?}. Only the first of a run touches the window: the
   *  rest are a message to the page. */
  caption(msg) {
    if (this.closed) return;
    const first = !this.captioning;
    const win = this.win && !this.win.isDestroyed() ? this.win : this._create();
    const m = { type: 'caption', text: msg.text, state: msg.state, reply: msg.reply, page: msg.page };
    this.captioning = true;
    if (first) this._layout();
    if (this.ready) this._send(m); else this.pendingCaption = m;
    if (first) {
      if (!win.isVisible()) win.showInactive();
      this._holdTop();
    }
  }

  /** `overlay.caption.hide`: it goes up, and the window goes with it if no card is left. */
  captionHide() {
    if (!this.win || !this.captioning) return;
    this.captioning = false;
    this.pendingCaption = null;
    this._send({ type: 'caption-hide' });
    if (!this.active && !this._hideTimer) this._hideTimer = setTimeout(() => this._settle(), HIDE_FALLBACK_MS);
  }

  /** Hide right now, no animation (sleep, lock, the core went away). */
  clear() {
    this.pending = this.pendingCaption = null;
    if (!this.win || this.win.isDestroyed()) return;
    this._send({ type: 'clear' });
    this._hide();
  }

  /** Connor is quitting: close for good. */
  shutdown() {
    this.closed = true;
    this.pending = this.pendingCaption = null;
    this._destroy();
  }
}

/** Monitors for the settings list: [{id, label, primary}] (id is a string, as stored in settings). */
function displays() {
  const primary = screen.getPrimaryDisplay().id;
  return screen.getAllDisplays().map((d, i) => ({
    id: String(d.id),
    primary: d.id === primary,
    label: `${d.label || `Monitor ${i + 1}`} (${d.size.width}x${d.size.height})`,
  }));
}

module.exports = { DesktopOverlay, displays };
