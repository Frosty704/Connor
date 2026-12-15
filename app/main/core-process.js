// Supervises the Python core: spawn (default) or attach to an already-running one.
'use strict';
const { spawn } = require('child_process');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const { EventEmitter } = require('events');

const ROOT = path.resolve(__dirname, '..', '..');           // Connor/
const CORE_DIR = path.join(ROOT, 'core');
const PYTHON = path.join(CORE_DIR, '.venv', 'Scripts', 'python.exe');
const RUNTIME = path.join(ROOT, 'data', 'runtime.json');
const LOG_DIR = path.join(ROOT, 'data', 'logs');
const READY_TIMEOUT_MS = 90_000;

/** The venv python.exe is a launcher that spawns the real interpreter; kill the whole tree. */
function killTree(child) {
  if (!child || child.exitCode !== null) return;
  if (process.platform === 'win32' && child.pid) {
    try {
      spawn('taskkill', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
        .on('error', () => { try { child.kill(); } catch { /* ignore */ } });
      return;
    } catch { /* fall through */ }
  }
  try { child.kill(); } catch { /* ignore */ }
}

/**
 * Events:
 *   'status' {state:'starting'|'ready'|'dead'|'stopped', port, token, code, error, tail}
 */
class CoreProcess extends EventEmitter {
  constructor({ attach = false } = {}) {
    super();
    this.attach = attach;
    this.child = null;
    this.port = null;
    this.token = null;
    this.state = 'stopped';
    this.tail = [];          // last stdout/stderr lines, shown when the core dies
    this.logStream = null;
    this._stopping = false;
  }

  info() {
    return { state: this.state, port: this.port, token: this.token, attach: this.attach,
             error: this.error || null, tail: this.state === 'dead' ? this.tail.slice(-40) : [] };
  }

  _set(state, extra = {}) {
    this.state = state;
    Object.assign(this, extra);
    this.emit('status', this.info());
  }

  start() {
    this.error = null;
    return this.attach ? this._attach() : this._spawn();
  }

  // ---------------------------------------------------------------- attach
  async _attach() {
    this._set('starting');
    const deadline = Date.now() + READY_TIMEOUT_MS;
    while (Date.now() < deadline) {
      try {
        const rt = JSON.parse(fs.readFileSync(RUNTIME, 'utf8'));
        if (rt.port && rt.token) {
          const ok = await fetch(`http://127.0.0.1:${rt.port}/health`).then(r => r.ok).catch(() => false);
          if (ok) { this._set('ready', { port: rt.port, token: rt.token }); return; }
        }
      } catch { /* not written yet */ }
      await new Promise(r => setTimeout(r, 750));
    }
    this._set('dead', { error: `--attach: no live core found via ${RUNTIME}` });
  }

  // ---------------------------------------------------------------- spawn
  _openLog() {
    try {
      fs.mkdirSync(LOG_DIR, { recursive: true });
      this.logStream = fs.createWriteStream(path.join(LOG_DIR, 'core-console.log'), { flags: 'a' });
      this.logStream.write(`\n===== ${new Date().toISOString()} spawning core =====\n`);
    } catch { this.logStream = null; }
  }

  _line(line, stream) {
    this.tail.push(line);
    if (this.tail.length > 200) this.tail.shift();
    if (this.logStream) this.logStream.write(`[${stream}] ${line}\n`);
    const m = /^CONNOR_READY port=(\d+)/.exec(line);
    if (m && this.state === 'starting') {
      clearTimeout(this._readyTimer);
      this._set('ready', { port: Number(m[1]) });
    }
  }

  _spawn() {
    if (this.child) return;
    if (!fs.existsSync(PYTHON)) {
      this._set('dead', { error: `Python venv not found: ${PYTHON}` });
      return;
    }
    this._openLog();
    this.token = crypto.randomBytes(24).toString('base64url');
    this.tail = [];
    this._stopping = false;
    this._set('starting', { port: null });
    const env = {
      ...process.env,
      CONNOR_TOKEN: this.token,
      CONNOR_PORT: '0',
      CONNOR_WATCH_STDIN: '1',
      PYTHONUNBUFFERED: '1',
      PYTHONIOENCODING: 'utf-8',
    };
    delete env.ELECTRON_RUN_AS_NODE;
    let child;
    try {
      child = spawn(PYTHON, ['-m', 'connor'], {
        cwd: CORE_DIR, env, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'],
      });
    } catch (e) {
      this._set('dead', { error: String(e) });
      return;
    }
    this.child = child;
    for (const [name, s] of [['out', child.stdout], ['err', child.stderr]]) {
      let buf = '';
      s.setEncoding('utf8');
      s.on('data', chunk => {
        buf += chunk;
        let i;
        while ((i = buf.indexOf('\n')) >= 0) {
          this._line(buf.slice(0, i).replace(/\r$/, ''), name);
          buf = buf.slice(i + 1);
        }
      });
    }
    child.stdin.on('error', () => {});
    child.on('error', e => { this.error = String(e); });
    child.on('exit', (code, signal) => {
      clearTimeout(this._readyTimer);
      this.child = null;
      if (this.logStream) { this.logStream.write(`===== core exited code=${code} signal=${signal} =====\n`); this.logStream.end(); this.logStream = null; }
      if (this._stopping) this._set('stopped', { port: null });
      else {
        const c = typeof code === 'number' && code > 0x7fffffff ? code - 0x100000000 : code;   // Windows unsigned codes
        this._set('dead', { port: null, code: c, error: this.error || `core exited (code ${c ?? signal})` });
      }
    });
    this._readyTimer = setTimeout(() => {
      if (this.state === 'starting') {
        this.error = 'core did not report CONNOR_READY in time';
        killTree(child);
      }
    }, READY_TIMEOUT_MS);
  }

  /** Graceful stop: close stdin (core watches it), then tree-kill after a grace period. */
  stop(graceMs = 8000) {
    if (this.attach || !this.child) { this._set('stopped'); return Promise.resolve(); }
    this._stopping = true;
    const child = this.child;
    return new Promise(resolve => {
      const t = setTimeout(() => killTree(child), graceMs);
      child.once('exit', () => { clearTimeout(t); resolve(); });
      try { child.stdin.end(); } catch { killTree(child); }
    });
  }

  async restart() {
    if (this.child) await this.stop();
    return this.start();
  }
}

module.exports = { CoreProcess, ROOT };
