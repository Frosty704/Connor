// Offscreen VR panel: renders app/vrpanel/index.html and streams BGRA frames to the core.
'use strict';
const { BrowserWindow } = require('electron');
const path = require('path');

const PANEL_W = 1024;
const PANEL_H = 1280;
const FPS = 30;
const MAX_BUFFERED = PANEL_W * PANEL_H * 4 * 2;   // drop frames when > ~2 frames are queued

class VrPanel {
  /**
   * @param {object} o
   * @param {import('./core-link').Socket} o.frames  role=vrframes socket
   * @param {string} o.preload
   * @param {object} o.query  extra query params for the page (demo etc.)
   */
  constructor({ frames, preload, query = {} }) {
    this.frames = frames;
    this.lastImage = null;
    this.stats = { sent: 0, dropped: 0 };
    this.win = new BrowserWindow({
      show: false,
      width: PANEL_W,
      height: PANEL_H,
      useContentSize: true,
      frame: false,
      thickFrame: false,
      resizable: false,
      enableLargerThanScreen: true,
      transparent: false,
      backgroundColor: '#121612',
      webPreferences: {
        offscreen: true,
        preload,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        backgroundThrottling: false,
      },
    });
    // Windows clamps new windows to the work area (e.g. 940 px tall on 1080p); resizing
    // afterwards is allowed. Exact size is re-checked against real paint sizes in _fixSize.
    this._applySize();
    this._sizeFixes = 0;
    this.win.webContents.setFrameRate(FPS);
    this.win.webContents.on('paint', (_e, _dirty, image) => this._onPaint(image));
    this.win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
    this.win.webContents.on('will-navigate', e => e.preventDefault());
    this.win.loadFile(path.join(__dirname, '..', 'vrpanel', 'index.html'), { query });
    // When the frames socket (re)opens, force a full repaint so the overlay isn't blank.
    frames.on('open', () => this.invalidate());
  }

  invalidate() {
    if (!this.win.isDestroyed()) this.win.webContents.invalidate();
  }

  /** setContentSize can land 1-2 px off on frameless windows; steer until it reports exact. */
  _applySize() {
    let rw = PANEL_W, rh = PANEL_H;
    for (let i = 0; i < 4; i++) {
      this.win.setContentSize(rw, rh);
      const [cw, ch] = this.win.getContentSize();
      if (cw === PANEL_W && ch === PANEL_H) break;
      rw += PANEL_W - cw;
      rh += PANEL_H - ch;
    }
  }

  /** Paint sizes lag resizes; if they're still wrong after a while, re-apply (bounded). */
  _fixSize(width, height) {
    if ((width === PANEL_W && height === PANEL_H) || this._sizeFixes >= 4 || this._fixPending) return;
    this._sizeFixes++;
    this._fixPending = true;
    setTimeout(() => {
      if (this.win.isDestroyed()) return;
      this._applySize();
      this._fixPending = false;
      this.invalidate();
    }, 250);
  }

  _onPaint(image) {
    const { width, height } = image.getSize();
    this._fixSize(width, height);
    this.lastImage = image;
    if (this._fixPending) return;          // don't stream a frame we're about to resize
    if (!this.frames.open) return;
    if (this.frames.bufferedAmount > MAX_BUFFERED) { this.stats.dropped++; return; }
    const bgra = image.toBitmap();           // BGRA8, top-down (getBitmap() is deprecated)
    if (!bgra || bgra.length < width * height * 4) return;
    const header = Buffer.alloc(12);
    header.write('CNRF', 0, 'ascii');
    header.writeUInt32LE(width, 4);
    header.writeUInt32LE(height, 8);
    if (this.frames.sendBinary(Buffer.concat([header, bgra]))) this.stats.sent++;
  }

  /** Forward a core `vr.panel.input` event {kind, x, y, button, dx, dy}. */
  input(ev) {
    if (this.win.isDestroyed() || !ev) return;
    const wc = this.win.webContents;
    const x = Math.round(Number(ev.x) || 0);
    const y = Math.round(Number(ev.y) || 0);
    const button = ({ 1: 'middle', 2: 'right', middle: 'middle', right: 'right' })[ev.button] || 'left';
    switch (ev.kind) {
      case 'move':
        wc.sendInputEvent({ type: 'mouseMove', x, y });
        break;
      case 'down':
        wc.sendInputEvent({ type: 'mouseDown', x, y, button, clickCount: 1 });
        break;
      case 'up':
        wc.sendInputEvent({ type: 'mouseUp', x, y, button, clickCount: 1 });
        break;
      case 'scroll':
        // Core sends DOM-style deltas (positive dy = scroll down, ~100 per notch);
        // Electron/Chromium wheel deltas are the opposite sign (verified: deltaY -120 scrolls down 120 px).
        wc.sendInputEvent({ type: 'mouseWheel', x, y, deltaX: -(Number(ev.dx) || 0), deltaY: -(Number(ev.dy) || 0),
                            canScroll: true, hasPreciseScrollingDeltas: !!ev.smooth });
        break;
      default:
        break;
    }
  }

  reload() { if (!this.win.isDestroyed()) this.win.webContents.reload(); }

  destroy() { if (!this.win.isDestroyed()) this.win.destroy(); }
}

module.exports = { VrPanel, PANEL_W, PANEL_H };
