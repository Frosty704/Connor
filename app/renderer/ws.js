// WebSocket client for the Connor core (desktop UI + VR panel).
//
//   const conn = new Connection({role: 'ui'});
//   conn.on('chat.delta', d => ...);          // '*' receives (type, data)
//   conn.onStatus(s => ...);                  // s.status: waiting|connecting|open|closed|dead
//   const r = await conn.request('settings.get');
//   conn.send('ptt.start');                   // fire-and-forget
//
// Port/token come from ?port=&token= (so the page also works in a normal browser),
// otherwise from window.connor (Electron preload), which also reports core restarts.

export class CommandError extends Error {
  constructor(message, type) {
    super(message);
    this.type = type;
    this.unavailable = /unknown command/i.test(message) || /not connected/i.test(message);
  }
}

/** True when the core doesn't implement the command (yet) or we're offline. */
export const isUnavailable = e => !!(e && e.unavailable);

export class Connection {
  constructor({ role = 'ui', timeout = 12000 } = {}) {
    this.role = role;
    this.timeout = timeout;
    this.ws = null;
    this.port = null;
    this.token = null;
    this.status = 'waiting';
    this.coreInfo = null;
    this.handlers = new Map();
    this.statusHandlers = new Set();
    this.pending = new Map();
    this.mocks = new Map();
    this.queue = [];
    this.seq = 0;
    this.backoff = 400;
    this.retryTimer = null;
    this.connectedOnce = false;
  }

  // ---------------------------------------------------------------- config
  start() {
    const q = new URLSearchParams(location.search);
    const bridge = window.connor;
    if (q.get('port') && q.get('token')) {
      this._configure(q.get('port'), q.get('token'));
    } else if (bridge && bridge.port && bridge.token) {
      this._configure(bridge.port, bridge.token);
    } else {
      this._setStatus('waiting');
    }
    if (bridge && bridge.onCore) {
      bridge.onCore(info => {
        this.coreInfo = info;
        if (info.state === 'ready' && info.port && info.token) {
          if (String(info.port) !== String(this.port) || info.token !== this.token || !this.isOpen) this._configure(info.port, info.token);
        } else if (info.state === 'dead') {
          clearTimeout(this.retryTimer);      // don't spin while there is no core; main tells us when it's back
          this._setStatus('dead');
        } else if (info.state === 'starting' && this.status !== 'open') {
          this._setStatus('waiting');
        }
      });
      if (bridge.getCore) bridge.getCore().then(info => {
        this.coreInfo = info;
        if (info && info.state === 'dead' && this.status !== 'open') this._setStatus('dead');
      }).catch(() => {});
    }
    return this;
  }

  _configure(port, token) {
    this.port = port;
    this.token = token;
    this.backoff = 400;
    this._close();
    this._open();
  }

  get url() {
    return `ws://127.0.0.1:${this.port}/ws?token=${encodeURIComponent(this.token)}&role=${encodeURIComponent(this.role)}`;
  }

  /** URL for files served by the core under data/ (rel like "captures/x.png"). */
  fileUrl(rel) {
    if (!this.port) return '';
    return `http://127.0.0.1:${this.port}/files/${String(rel).replace(/^\/+/, '')}?token=${encodeURIComponent(this.token)}`;
  }

  // ---------------------------------------------------------------- socket
  get coreDead() { return !!(this.coreInfo && this.coreInfo.state === 'dead'); }

  _open() {
    clearTimeout(this.retryTimer);
    if (!this.port) return;
    if (this.coreDead) { this._setStatus('dead'); return; }
    this._setStatus('connecting');
    let ws;
    try { ws = new WebSocket(this.url); } catch { this._retry(); return; }
    this.ws = ws;
    ws.onopen = () => {
      if (this.ws !== ws) return;
      this.backoff = 400;
      this.connectedOnce = true;
      this._setStatus('open');
      const q = this.queue.splice(0);
      for (const m of q) ws.send(m);
    };
    ws.onmessage = ev => {
      if (typeof ev.data !== 'string') return;
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === 'reply') { this._reply(msg); return; }
      this._dispatch(msg.type, msg.data || {});
    };
    ws.onclose = () => {
      if (this.ws !== ws) return;
      this.ws = null;
      this._failPending('not connected');
      if (this.coreDead) { this._setStatus('dead'); return; }
      this._setStatus('closed');
      this._retry();
    };
    ws.onerror = () => { /* close follows */ };
  }

  _close() {
    clearTimeout(this.retryTimer);
    if (this.ws) { const ws = this.ws; this.ws = null; try { ws.close(); } catch { /* ignore */ } }
  }

  _retry() {
    clearTimeout(this.retryTimer);
    this.retryTimer = setTimeout(() => this._open(), this.backoff);
    this.backoff = Math.min(Math.round(this.backoff * 1.8), 8000);
  }

  get isOpen() { return !!this.ws && this.ws.readyState === WebSocket.OPEN; }

  _setStatus(s) {
    this.status = s;
    for (const fn of this.statusHandlers) { try { fn({ status: s, core: this.coreInfo, port: this.port }); } catch (e) { console.error(e); } }
  }

  onStatus(fn) { this.statusHandlers.add(fn); fn({ status: this.status, core: this.coreInfo, port: this.port }); return () => this.statusHandlers.delete(fn); }

  // ---------------------------------------------------------------- events
  on(type, fn) {
    if (!this.handlers.has(type)) this.handlers.set(type, new Set());
    this.handlers.get(type).add(fn);
    return () => this.handlers.get(type).delete(fn);
  }

  _dispatch(type, data) {
    for (const key of [type, '*']) {
      const set = this.handlers.get(key);
      if (!set) continue;
      for (const fn of [...set]) {
        try { key === '*' ? fn(type, data) : fn(data); } catch (e) { console.error(`handler for ${type} failed`, e); }
      }
    }
  }

  /** Dispatch a local (fake) event, e.g. for demo mode. */
  inject(type, data = {}) { this._dispatch(type, data); }

  /** Demo/offline: answer `type` requests locally. fn(data) -> reply data. */
  mock(type, fn) { this.mocks.set(type, fn); }

  // ---------------------------------------------------------------- commands
  request(type, data = {}, { timeout } = {}) {
    if (this.mocks.has(type)) {
      try { return Promise.resolve(this.mocks.get(type)(data)); } catch (e) { return Promise.reject(new CommandError(String(e), type)); }
    }
    if (!this.isOpen) return Promise.reject(new CommandError('not connected', type));
    const id = `r${++this.seq}`;
    return new Promise((resolve, reject) => {
      const t = setTimeout(() => {
        this.pending.delete(id);
        reject(new CommandError(`timeout waiting for ${type}`, type));
      }, timeout || this.timeout);
      this.pending.set(id, { resolve, reject, t, type });
      this.ws.send(JSON.stringify({ type, id, data }));
    });
  }

  /** Fire-and-forget. Queued briefly while reconnecting. */
  send(type, data = {}) {
    if (this.mocks.has(type)) { try { this.mocks.get(type)(data); } catch { /* ignore */ } return; }
    const m = JSON.stringify({ type, data });
    if (this.isOpen) this.ws.send(m);
    else if (this.queue.length < 20 && /^(ptt|tts\.stop|chat\.cancel)/.test(type) === false) this.queue.push(m);
  }

  _reply(msg) {
    const p = this.pending.get(msg.id);
    if (!p) return;
    this.pending.delete(msg.id);
    clearTimeout(p.t);
    if (msg.error) p.reject(new CommandError(String(msg.error), p.type));
    // services report config problems (e.g. missing keys) as {ok:false, error}
    else if (msg.data && msg.data.ok === false && msg.data.error) p.reject(new CommandError(String(msg.data.error), p.type));
    else p.resolve(msg.data);
  }

  _failPending(reason) {
    for (const [id, p] of this.pending) { clearTimeout(p.t); p.reject(new CommandError(reason, p.type)); this.pending.delete(id); }
  }
}
