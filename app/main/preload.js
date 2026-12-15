// Preload for the desktop window, the offscreen VR panel and the overlay pages (sandboxed,
// contextIsolation on).
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

const boot = ipcRenderer.sendSync('connor:boot') || {};
const core = boot.core || {};

contextBridge.exposeInMainWorld('connor', {
  port: core.port || null,
  token: core.token || null,
  platform: process.platform,
  attach: !!core.attach,
  dev: boot.dev || {},
  /** Current core info {state, port, token, error, tail}. */
  getCore: () => ipcRenderer.invoke('connor:core:get'),
  /** Subscribe to core status changes (restart => new port/token). Returns unsubscribe. */
  onCore: cb => {
    const h = (_e, info) => cb(info);
    ipcRenderer.on('connor:core', h);
    return () => ipcRenderer.removeListener('connor:core', h);
  },
  restartCore: () => ipcRenderer.invoke('connor:core:restart'),
  windowControls: {
    minimize: () => ipcRenderer.send('connor:win', 'minimize'),
    maximize: () => ipcRenderer.send('connor:win', 'maximize'),
    close: () => ipcRenderer.send('connor:win', 'close'),
    isMaximized: () => ipcRenderer.invoke('connor:win:isMaximized'),
    onMaximized: cb => {
      const h = (_e, v) => cb(v);
      ipcRenderer.on('connor:win:maximized', h);
      return () => ipcRenderer.removeListener('connor:win:maximized', h);
    },
  },
  openExternal: url => ipcRenderer.send('connor:openExternal', String(url)),
  /** Native open dialog. filters: [{name, extensions:[..]}]; opts {directory?, title?} -> path | null. */
  openFile: (filters, opts = {}) => ipcRenderer.invoke('connor:openFile', { filters, ...opts }),
  /** Open Connor's user-module folder ('modules') or module workspace ('dev') in Explorer. */
  openFolder: which => ipcRenderer.invoke('connor:openFolder', which === 'dev' ? 'dev' : 'modules'),
  prefs: {
    get: () => ipcRenderer.invoke('connor:prefs:get'),
    set: patch => ipcRenderer.invoke('connor:prefs:set', patch),
  },
  /** Card pictures, drawn offscreen on demand: {kind, data} -> {ok, canceled?, error?}. */
  cards: {
    copyImage: card => ipcRenderer.invoke('connor:card:copy', card),
    savePng: card => ipcRenderer.invoke('connor:card:save', card),
  },
  /** Desktop overlay: the monitors for the settings list; the overlay page's link to main. */
  overlay: {
    displays: () => ipcRenderer.invoke('connor:overlay:displays'),
    onMessage: cb => {
      const h = (_e, m) => cb(m);
      ipcRenderer.on('connor:overlay', h);
      return () => ipcRenderer.removeListener('connor:overlay', h);
    },
    ready: () => ipcRenderer.send('connor:overlay:ready'),
    idle: () => ipcRenderer.send('connor:overlay:idle'),
  },
  /** Tray -> renderer requests (e.g. {action:'tab', tab:'chat'}). */
  onAppCommand: cb => {
    const h = (_e, cmd) => cb(cmd);
    ipcRenderer.on('connor:app', h);
    return () => ipcRenderer.removeListener('connor:app', h);
  },
});
