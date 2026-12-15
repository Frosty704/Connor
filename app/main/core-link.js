// Electron-main's own connections to the core:
//   * control  (role=devtool): tray actions, vr.panel.input forwarding, VR state.
//   * frames   (role=vrframes): binary offscreen panel frames.
// Uses Node's built-in WebSocket (Node >= 22).
'use strict';
const { EventEmitter } = require('events');

class Socket extends EventEmitter {
  constructor(role) {
    super();
    this.role = role;
    this.ws = null;
    this.cfg = null;
    this.backoff = 500;
    this._timer = null;
    this._ids = 0;
    this._pending = new Map();
  }

  get open() { return !!this.ws && this.ws.readyState === 1; }

  connect(cfg) {
    this.cfg = cfg;
    this.close();
    this._open();
  }

  close() {
    clearTimeout(this._timer);
    if (this.ws) {
      const ws = this.ws;
      this.ws = null;
      try { ws.close(); } catch { /* ignore */ }
    }
  }

  _open() {
    if (!this.cfg || !this.cfg.port) return;
    const url = `ws://127.0.0.1:${this.cfg.port}/ws?token=${encodeURIComponent(this.cfg.token)}&role=${this.role}`;
    let ws;
    try { ws = new WebSocket(url); } catch { return this._retry(); }
    ws.binaryType = 'arraybuffer';
    this.ws = ws;
    ws.onopen = () => { this.backoff = 500; this.emit('open'); };
    ws.onmessage = ev => {
      if (typeof ev.data !== 'string') return;
      let msg; try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === 'reply' && this._pending.has(msg.id)) {
        const p = this._pending.get(msg.id); this._pending.delete(msg.id);
        clearTimeout(p.t);
        msg.error ? p.reject(new Error(msg.error)) : p.resolve(msg.data);
        return;
      }
      this.emit('event', msg.type, msg.data || {});
    };
    ws.onclose = () => {
      if (this.ws !== ws) return;          // superseded
      this.ws = null;
      this.emit('close');
      this._retry();
    };
    ws.onerror = () => { /* onclose follows */ };
  }

  _retry() {
    clearTimeout(this._timer);
    this._timer = setTimeout(() => this._open(), this.backoff);
    this.backoff = Math.min(this.backoff * 2, 8000);
  }

  request(type, data = {}, timeout = 8000) {
    if (!this.open) return Promise.reject(new Error('not connected'));
    const id = `m${++this._ids}`;
    return new Promise((resolve, reject) => {
      const t = setTimeout(() => { this._pending.delete(id); reject(new Error('timeout')); }, timeout);
      this._pending.set(id, { resolve, reject, t });
      this.ws.send(JSON.stringify({ type, id, data }));
    });
  }

  sendBinary(buf) {
    if (!this.open) return false;
    this.ws.send(buf);
    return true;
  }

  get bufferedAmount() { return this.ws ? this.ws.bufferedAmount : 0; }
}

module.exports = { Socket };
