// Focus timer UI: the Modules-tab section and the "focus_timer" card. A user module's ui.js has
// no imports: everything comes through `api` (see AGENTS.md, "UI api").
export default function register(api) {
  const { h, clear } = api;

  function card(d) {
    const done = d.state === 'done';
    const until = d.ends_at ? new Date(d.ends_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
    return {
      title: done ? 'Focus session over' : `Focus · ${d.minutes} min`,
      body: h('div', h('div', done ? `${d.minutes} minutes done - time for a break.` : `Focusing until ${until}.`)),
    };
  }

  function section(body, m) {
    const state = h('span.dim', 'Checking…');
    const minutes = h('input', { type: 'number', min: 1, max: 180, style: { width: '64px' } });
    m.bind(minutes, 'minutes', { parse: v => { const n = Math.round(+v); return n >= 1 && n <= 180 ? n : undefined; } });
    const announce = h('input', { type: 'checkbox' });
    m.bind(announce, 'announce');
    async function load() {
      if (!m.isRunning()) { state.textContent = 'Module off.'; return; }
      try {
        const s = await m.request('focus_timer.status');
        state.textContent = s.running ? `Focusing - ${s.minutes_left} min left.` : 'No focus session.';
      } catch (e) { state.textContent = 'Unavailable.'; }
    }
    const start = h('button.small', { onclick: () => m.request('focus_timer.start').then(load).catch(e => api.toast(e.message, 'warn')) }, 'Start');
    const stop = h('button.small', { onclick: () => m.request('focus_timer.stop').then(load).catch(() => {}) }, 'Stop');
    clear(body).append(h('div.form',
      h('label', 'Length:'), h('div.row', minutes, h('span.dim', 'minutes')),
      h('label', 'Announce:'), h('label.check', announce, 'Say when a focus session is over'),
      h('label', 'Now:'), h('div.row', state, h('span.grow'), start, stop)));
    m.onStatus(load);
    m.onShow(load);
  }

  api.defineModule({ id: 'focus_timer', section, cards: { focus_timer: card }, cardOpts: { focus_timer: { label: 'focus' } } });
}
