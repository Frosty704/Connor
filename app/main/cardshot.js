// Card -> PNG with the real card renderer, in a short-lived offscreen window
// (app/overlay/cardshot.html). Nothing is drawn unless asked: the window is created for a request
// and closed shortly after the last one, so no card creation ever costs an image.
'use strict';
const { BrowserWindow } = require('electron');
const path = require('path');

const WIDTH = 580;                 // CSS px; the PNG is twice that (device scale factor 2)
const MAX_HEIGHT = 2400;
const SCALE = 2;
const JOB_TIMEOUT_MS = 15000;
const IDLE_CLOSE_MS = 20000;

class CardShots {
  constructor({ preload, harden }) {
    this.preload = preload;
    this.harden = harden;
    this.win = null;
    this.loaded = null;
    this.chain = Promise.resolve();
    this.modules = null;
    this.theme = null;
    this._idle = null;
  }

  /** settings.ui.theme: read by the next picture drawn, nothing is drawn for it. */
  setTheme(theme) { this.theme = theme || null; }

  /** User modules' card renderers (see DesktopOverlay.setModules). */
  setModules(modules, core) { this.modules = { modules, port: core.port, token: core.token }; }

  /** @returns {Promise<{png: Buffer, width: number, height: number}>} one job at a time */
  render(card) {
    const job = this.chain.then(() => this._job(card));
    this.chain = job.catch(() => {});
    return job;
  }

  async _job(card) {
    clearTimeout(this._idle);
    let timer;
    const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('card render timed out')), JOB_TIMEOUT_MS); });
    try {
      return await Promise.race([this._draw(card), timeout]);
    } catch (e) {
      this.destroy();                     // never reuse a window in an unknown state
      throw e;
    } finally {
      clearTimeout(timer);
      this._idle = setTimeout(() => this.destroy(), IDLE_CLOSE_MS);
    }
  }

  _open() {
    if (this.win && !this.win.isDestroyed()) return this.loaded;
    const win = new BrowserWindow({
      show: false,
      width: WIDTH,
      height: 400,
      useContentSize: true,
      frame: false,
      thickFrame: false,
      resizable: false,
      enableLargerThanScreen: true,
      focusable: false,
      skipTaskbar: true,
      backgroundColor: '#121612',
      webPreferences: {
        offscreen: { deviceScaleFactor: SCALE },
        preload: this.preload,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        spellcheck: false,
        backgroundThrottling: false,
      },
    });
    this.harden(win.webContents);
    win.webContents.on('render-process-gone', () => this.destroy());
    this.win = win;
    this.loaded = win.loadFile(path.join(__dirname, '..', 'overlay', 'cardshot.html'));
    return this.loaded;
  }

  async _draw(card) {
    await this._open();
    const wc = this.win.webContents;
    const arg = JSON.stringify({ card: { kind: card.kind, data: card.data }, width: WIDTH, maxHeight: MAX_HEIGHT, modules: this.modules, theme: this.theme });
    const size = await wc.executeJavaScript(`window.__renderCard(${arg})`);
    if (!wc.debugger.isAttached()) wc.debugger.attach('1.3');
    try {
      // exact CSS size at scale 2, whatever Windows lets a hidden window be
      await wc.debugger.sendCommand('Emulation.setDeviceMetricsOverride',
        { width: WIDTH, height: size.height, deviceScaleFactor: SCALE, mobile: false });
      const shot = await wc.debugger.sendCommand('Page.captureScreenshot', {
        format: 'png', fromSurface: true, captureBeyondViewport: true,
        clip: { x: 0, y: 0, width: WIDTH, height: size.height, scale: 1 },
      });
      return { png: Buffer.from(shot.data, 'base64'), width: WIDTH * SCALE, height: size.height * SCALE };
    } finally {
      if (wc.debugger.isAttached()) wc.debugger.detach();
    }
  }

  destroy() {
    clearTimeout(this._idle);
    const win = this.win;
    this.win = null;
    this.loaded = null;
    if (win && !win.isDestroyed()) win.destroy();
  }
}

module.exports = { CardShots, WIDTH, SCALE };
