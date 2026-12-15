// The translation engines, for every picker. core: connor/translate/engines.py. The figures come from
// translate.status (connor/translate/install.py), so they exist in one place.
import { h } from './dom.js';

export const TRANSLATE_ENGINES = [
  { id: 'azure', label: 'Azure Speech (cloud)', says: 'Hears and translates in one cloud service, billed for the audio.' },
  { id: 'gemma', label: 'Whisper + Gemma 4', local: true, says: 'Runs on this PC. Better on casual chat and slang.' },
  { id: 'translategemma', label: 'Whisper + TranslateGemma', local: true, says: 'Runs on this PC. More formal, and misreads some short casual lines.' },
  { id: 'whisper_claude', label: 'Whisper + your fast model', says: 'Your Fast model from General translates each line. Best on slang. Billed by the line on a paid provider; a local server is free but slower.' },
];
export const ENGINE_OPTIONS = TRANSLATE_ENGINES.map(e => [e.id, e.label]);
export const isLocalEngine = id => !!TRANSLATE_ENGINES.find(e => e.id === id && e.local);

/** The options side by side, with each local model's status and its own Install button. */
export function enginesTable(conn) {
  let info = null, chosen = '';
  const progress = {};                    // model -> its last translate.install event
  const rows = TRANSLATE_ENGINES.map(e => {
    const lamp = h('span.lamp'), text = h('span.dim'), gpu = h('td.num'), disk = h('td.num');
    const install = h('button.small.hidden', { onclick: () => start(e.id) }, 'Install');
    const tr = h('tr', h('td', e.label), gpu, disk, h('td', e.says),
      h('td.actions', h('div.row', { style: { justifyContent: 'flex-end' } }, lamp, text, install)));
    return { e, tr, lamp, text, gpu, disk, install };
  });
  const el = h('div.col', { style: { gap: '4px' } },
    h('div.gridwrap', h('table.grid',
      h('thead', h('tr', ['Engine', 'GPU memory', 'Disk', 'In short', 'Status'].map(t => h('th', t)))),
      h('tbody', rows.map(r => r.tr)))),
    h('div.hint', 'GPU memory is on top of Whisper, and only in use while translating. One local model runs at a time: choosing the other frees the first.'));

  function cloudStatus(r) {
    if (r.e.id !== 'whisper_claude' || !info || !info.llm || info.llm.ready) return ['Cloud', ''];
    return ['Needs an API key', ' err'];
  }
  function localStatus(g, p) {
    if (p && p.stage === 'error') return [`Install failed: ${p.message}`, ' err'];
    if (p) return [`Installing: ${p.message || ''}`, ''];
    if (!g) return ['Status unavailable', ''];
    if (!g.installed) return ['Not installed', ' err'];
    return g.running ? ['Loaded', ' on'] : ['Installed', ' warn'];
  }
  function render() {
    const busy = Object.values(progress).some(p => p && p.stage !== 'error')
      || rows.some(r => r.e.local && info && info[r.e.id] && info[r.e.id].installing);
    for (const r of rows) {
      const g = r.e.local && info ? info[r.e.id] : null, p = progress[r.e.id];
      const [text, lamp] = r.e.local ? localStatus(g, p) : cloudStatus(r);
      r.text.textContent = text;
      r.lamp.className = `lamp${lamp}`;
      r.gpu.textContent = !r.e.local ? 'none' : g ? `${g.gpu_gb} GB` : '';
      r.disk.textContent = !r.e.local ? 'none' : g ? `${g.disk_gb} GB` : '';
      r.install.classList.toggle('hidden', !g || g.installed || !!(p && p.stage !== 'error'));
      r.install.disabled = busy;
      r.tr.classList.toggle('selected', r.e.id === chosen);
    }
  }
  async function refresh() {
    try { info = await conn.request('translate.status', {}, { timeout: 5000 }); } catch { info = null; }
    render();
  }
  async function start(model) {
    progress[model] = { stage: 'check', message: 'starting' };
    render();
    try { await conn.request('translate.install', { model }, { timeout: 10000 }); }
    catch (e) { progress[model] = { stage: 'error', message: String((e && e.message) || e) }; render(); }
  }
  conn.on('translate.status', st => { info = st; render(); });
  conn.on('translate.install', p => {
    if (!p || !p.model) return;
    progress[p.model] = p.stage === 'done' ? null : p;
    render();
    if (p.stage === 'done' || p.stage === 'error') refresh();
  });
  conn.on('interpreter.state', () => refresh());
  render();
  return { el, refresh, choose(id) { chosen = id; render(); } };
}
