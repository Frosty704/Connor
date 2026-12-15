// Log tab: live `log` events with level/source filters, pause, autoscroll.
import { h, clear } from '../dom.js';

const LEVELS = ['debug', 'info', 'warning', 'error'];
const RANK = { debug: 0, info: 1, warn: 2, warning: 2, error: 3, critical: 4 };
const MAX = 3000;

export default {
  id: 'log',
  label: 'Log',
  flex: true,

  mount(page, ctx) {
    const { conn } = ctx;
    const entries = [];
    let paused = false;
    let backlog = [];

    const level = h('select', LEVELS.map(l => h('option', { value: l }, l[0].toUpperCase() + l.slice(1) + (l === 'debug' ? ' (all)' : ' and up'))));
    level.value = 'info';
    const source = h('input', { type: 'search', placeholder: 'Filter source / text…', style: { width: '200px' } });
    const auto = h('input', { type: 'checkbox', checked: true });
    const pauseBtn = h('button.small.toggle', { onclick: () => {
      paused = !paused;
      pauseBtn.classList.toggle('on', paused);
      pauseBtn.textContent = paused ? 'Resume' : 'Pause';
      if (!paused) { backlog.forEach(addEntry); backlog = []; }
    } }, 'Pause');
    const count = h('span.dim');
    const list = h('div.loglines');

    page.append(
      h('div.log-toolbar',
        h('label', 'Level:'), level, source,
        h('label.check', auto, 'Autoscroll'),
        pauseBtn,
        h('button.small', { onclick: () => { entries.length = 0; clear(list); updateCount(); } }, 'Clear'),
        h('button.small', { onclick: copyAll }, 'Copy'),
        h('span.grow'), count),
      list);

    level.addEventListener('change', rerender);
    source.addEventListener('input', rerender);

    function matches(e) {
      if ((RANK[e.level] ?? 1) < RANK[level.value]) return false;
      const q = source.value.trim().toLowerCase();
      return !q || `${e.source} ${e.text}`.toLowerCase().includes(q);
    }

    function line(e) {
      const d = new Date((e.ts || Date.now() / 1000) * (e.ts > 1e12 ? 1 : 1000));
      const t = d.toLocaleTimeString([], { hour12: false });
      return h(`div.logline.l-${e.level}`,
        h('span.lt', t), h('span.ll', e.level.toUpperCase()), h('span.ls', { title: e.source }, e.source), h('span', e.text));
    }

    function updateCount() { count.textContent = `${entries.length} lines`; }

    function addEntry(e) {
      entries.push(e);
      if (entries.length > MAX) {
        const drop = entries.splice(0, entries.length - MAX);
        // cheap trim of the DOM: rerender occasionally
        if (drop.length && list.childElementCount > MAX) rerender();
      }
      if (matches(e)) {
        list.append(line(e));
        if (auto.checked) list.scrollTop = list.scrollHeight;
      }
      updateCount();
    }

    function rerender() {
      clear(list);
      const frag = document.createDocumentFragment();
      for (const e of entries) if (matches(e)) frag.append(line(e));
      list.append(frag);
      if (auto.checked) list.scrollTop = list.scrollHeight;
      updateCount();
    }

    function copyAll() {
      const text = entries.filter(matches).map(e => `${e.ts} ${e.level.toUpperCase()} ${e.source}: ${e.text}`).join('\n');
      navigator.clipboard && navigator.clipboard.writeText(text).then(() => ctx.toast('Log copied.', 'info'), () => {});
    }

    conn.on('log', d => {
      const e = { level: String(d.level || 'info').toLowerCase(), source: String(d.source || ''), text: String(d.text ?? ''), ts: d.ts };
      if (paused) { backlog.push(e); if (backlog.length > MAX) backlog.shift(); return; }
      addEntry(e);
      if (RANK[e.level] >= 3) ctx.setTabAlert('log', true);
    });
    conn.onStatus(({ status }) => {
      const msg = { open: 'connected to core', closed: 'connection lost, retrying', dead: 'core process stopped' }[status];
      if (msg) addEntry({ level: status === 'open' ? 'info' : 'warning', source: 'ui', text: msg, ts: Date.now() / 1000 });
    });
  },
};
