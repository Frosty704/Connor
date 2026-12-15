// Memory tab: timers/alarms/reminders, stopwatches, Remember things on its own, memories + notes + to-dos, conversation history.
//   memory.list {kind?} -> {items:[{id, kind, text, ts, category|title|done,due, source (memories: asked|auto|review|null)}]}
//   memory.delete {id, kind}
//   memory.auto -> {enabled, available, model, provider, cost_usd, idle_s, every_turns, max_new, waiting}
//   timers.list -> {timers:[{timer_id, label, due_ts, kind}]} ; timers.cancel {timer_id}
//   stopwatch.list -> {stopwatches:[card data]} ; stopwatch.pause|resume|lap|reset {stopwatch_id}
import { h, clear, fmtDateTime } from '../dom.js';
import { countdown, countup } from '../cards.js';
import { tenthsText } from '../clocks.js';
import { isUnavailable } from '../ws.js';
import { bindSetting } from '../store.js';

const KIND_LABEL = { memory: 'Memory', note: 'Note', todo: 'To-do' };
// who saved a memory (core: info_memories.source); a row from before it was kept says so
const SAVED_BY = { asked: 'you asked', auto: 'saved by Connor', review: 'saved by Connor' };
const savedBy = m => SAVED_BY[m.source] || 'saved earlier';
const usd = v => `$${v.toFixed(5).replace(/0+$/, '').replace(/\.$/, '')}`;
const textOf = m => m.text || m.content || m.value || m.fact || m.summary || JSON.stringify(m);
const asText = v => (typeof v === 'string' ? v : Array.isArray(v) ? v.map(b => (b && b.text) || '').join(' ') : v ? JSON.stringify(v) : '');

/** history.get rows are either {role, text, turn_id} messages or {user, assistant} pairs. */
function pairTurns(rows) {
  if (!rows.some(r => r && r.role)) return rows;
  const out = [];
  const byTurn = new Map();
  for (const r of rows) {
    const key = r.turn_id || `row${out.length}`;
    let t = byTurn.get(key);
    if (!t || (r.role === 'user' && t.user)) { t = { ts: r.ts, user: '', assistant: '' }; byTurn.set(key, t); out.push(t); }
    if (r.role === 'user') t.user = asText(r.text ?? r.content);
    else if (r.role === 'assistant') t.assistant = (t.assistant ? `${t.assistant} ` : '') + asText(r.text ?? r.content);
  }
  return out;
}

export default {
  id: 'memory',
  label: 'Memory',

  mount(page, ctx) {
    const { conn } = ctx;
    page.classList.add('page-scroll');

    // ---------------------------------------------------------- timers
    const tBody = h('tbody');
    const tStatus = h('div.unavailable.hidden');
    async function loadTimers() {
      try {
        const r = await conn.request('timers.list');
        const list = ((r && r.timers) || []).slice().sort((a, b) => (a.due_ts || 0) - (b.due_ts || 0));
        tStatus.classList.add('hidden');
        clear(tBody);
        if (!list.length) tBody.append(h('tr', h('td', { colspan: 5, class: 'dim' }, 'No timers, alarms or reminders pending.')));
        for (const t of list) {
          tBody.append(h('tr',
            h('td', h('span.badge', h('b', t.kind || 'timer'), h('i', 'set'))),
            h('td', t.label || h('span.dim', '(no label)')),
            h('td', { style: { whiteSpace: 'nowrap' } }, fmtDateTime(t.due_ts)),
            h('td.num', countdown(t.due_ts, 'cd-inline')),
            h('td.actions', h('button.small', { onclick: e => cancelTimer(t, e.currentTarget) }, 'Cancel'))));
        }
      } catch (e) {
        clear(tBody);
        tStatus.classList.remove('hidden');
        tStatus.textContent = isUnavailable(e) ? 'Timers are unavailable (core not connected or timer service not running).' : e.message;
      }
    }
    async function cancelTimer(t, btn) {
      btn.disabled = true;
      try { await conn.request('timers.cancel', { timer_id: t.timer_id }); loadTimers(); }
      catch (e) { btn.disabled = false; ctx.toast(isUnavailable(e) ? 'Unavailable.' : `Could not cancel: ${e.message}`, 'err'); }
    }
    const timerBox = h('fieldset', h('legend', 'Timers, alarms & reminders'),
      h('div.row', { style: { marginBottom: '6px' } }, h('button.small', { onclick: loadTimers }, 'Refresh'),
        h('span.dim', 'Ask Connor to “set a timer for 10 minutes” or “remind me at 6 to call Sam”.')),
      tStatus,
      h('div.gridwrap', { style: { maxHeight: '180px' } }, h('table.grid',
        h('thead', h('tr', h('th', 'Kind'), h('th', 'Label'), h('th', 'Due'), h('th', 'Left'), h('th', ''))), tBody)));
    // timer cards in chat mean the list changed, and so does one ending, however it ended
    conn.on('card', d => { if (d.kind === 'timer' && page.classList.contains('active')) loadTimers(); });
    conn.on('timer.ended', () => { if (page.classList.contains('active')) loadTimers(); });

    // ---------------------------------------------------------- stopwatches
    const sBody = h('tbody');
    const sStatus = h('div.unavailable.hidden');
    async function loadStopwatches() {
      try {
        const r = await conn.request('stopwatch.list');
        sStatus.classList.add('hidden');
        clear(sBody);
        const list = (r && r.stopwatches) || [];
        if (!list.length) sBody.append(h('tr', h('td', { colspan: 5, class: 'dim' }, 'No stopwatches running.')));
        for (const s of list) {
          const running = s.status === 'running';
          const act = (label, type) => h('button.small', { onclick: e => stopwatchAct(s, type, e.currentTarget) }, label);
          sBody.append(h('tr',
            h('td', h('span.badge', h('b', 'watch'), h('i', running ? 'run' : 'wait'))),
            h('td', s.label || h('span.dim', '(no label)')),
            h('td.num', running ? countup(s.run_ts * 1000 - (s.banked_s || 0) * 1000, 'cd-inline') : tenthsText((s.banked_s || 0) * 1000)),
            h('td.num', String((s.laps || []).length)),
            h('td.actions',
              running ? act('Pause', 'stopwatch.pause') : act('Resume', 'stopwatch.resume'),
              running ? act('Lap', 'stopwatch.lap') : null,
              act('Reset', 'stopwatch.reset'))));
        }
      } catch (e) {
        clear(sBody);
        sStatus.classList.remove('hidden');
        sStatus.textContent = isUnavailable(e) ? 'Stopwatches are unavailable (core not connected).' : e.message;
      }
    }
    async function stopwatchAct(s, type, btn) {
      btn.disabled = true;
      try { await conn.request(type, { stopwatch_id: s.stopwatch_id }); loadStopwatches(); }
      catch (e) { btn.disabled = false; ctx.toast(isUnavailable(e) ? 'Unavailable.' : `Could not do that: ${e.message}`, 'err'); }
    }
    const watchBox = h('fieldset', h('legend', 'Stopwatches'),
      h('div.row', { style: { marginBottom: '6px' } }, h('button.small', { onclick: loadStopwatches }, 'Refresh'),
        h('span.dim', 'Ask Connor to “start a stopwatch”. Give it a name to run several.')),
      sStatus,
      h('div.gridwrap', { style: { maxHeight: '180px' } }, h('table.grid',
        h('thead', h('tr', h('th', 'Kind'), h('th', 'Label'), h('th', 'Elapsed'), h('th', 'Laps'), h('th', ''))), sBody)));
    conn.on('card', d => { if (d.kind === 'stopwatch' && page.classList.contains('active')) loadStopwatches(); });
    conn.on('stopwatch.update', () => { if (page.classList.contains('active')) loadStopwatches(); });

    // ---------------------------------------------------------- memories / notes / todos
    const mBody = h('tbody');
    const mStatus = h('div.unavailable.hidden');
    const mKind = h('select',
      h('option', { value: '' }, 'Everything'), h('option', { value: 'memory' }, 'Memories'),
      h('option', { value: 'note' }, 'Notes'), h('option', { value: 'todo' }, 'To-dos'));
    const mFilter = h('input', { type: 'search', placeholder: 'Filter…', style: { width: '200px' } });
    const mCount = h('span.dim');
    let items = [];
    mFilter.addEventListener('input', renderItems);
    mKind.addEventListener('change', loadItems);

    async function loadItems() {
      try {
        const r = await conn.request('memory.list', mKind.value ? { kind: mKind.value } : {});
        items = (r && (r.items || r.memories)) || (Array.isArray(r) ? r : []);
        mStatus.classList.add('hidden');
        renderItems();
      } catch (e) {
        clear(mBody);
        mCount.textContent = '';
        mStatus.classList.remove('hidden');
        mStatus.textContent = isUnavailable(e) ? 'Memory is unavailable (the memory service is not running yet).' : e.message;
      }
    }

    function renderItems() {
      const q = mFilter.value.trim().toLowerCase();
      const rows = items.filter(m => !q || `${textOf(m)} ${m.title || ''} ${m.category || ''}`.toLowerCase().includes(q));
      mCount.textContent = `${rows.length} of ${items.length}`;
      clear(mBody);
      if (!rows.length) mBody.append(h('tr', h('td', { colspan: 4, class: 'dim' }, items.length ? 'Nothing matches.' : 'Nothing saved yet. Say “remember that…”, “take a note…” or “add … to my to-do list”.')));
      for (const m of rows) {
        const kind = m.kind || 'memory';
        const detail = kind === 'note' && m.title ? h('b', `${m.title}: `) : null;
        const todoBox = kind === 'todo' ? h('input', { type: 'checkbox', checked: !!m.done, disabled: true, title: m.done ? 'Done' : 'Open' }) : null;
        mBody.append(h('tr',
          h('td', { style: { whiteSpace: 'nowrap' } }, KIND_LABEL[kind] || kind, m.category ? h('div.hint', m.category) : null),
          h('td', { style: { whiteSpace: 'pre-wrap', textDecoration: m.done ? 'line-through' : 'none', color: m.done ? 'var(--text-dim)' : undefined } },
            todoBox, detail, String(textOf(m)), m.due ? h('span.dim', `  (due ${fmtDateTime(m.due)})`) : null),
          h('td', { style: { whiteSpace: 'nowrap' } }, fmtDateTime(m.ts || m.created || m.created_at),
            kind === 'memory' ? h('div.hint.savedby', savedBy(m)) : null),
          h('td.actions', h('button.small.danger', { onclick: () => del(m) }, kind === 'memory' ? 'Forget' : 'Delete'))));
      }
    }

    async function del(m) {
      if (!confirm(`Delete this ${KIND_LABEL[m.kind] || 'item'}?\n\n${String(textOf(m)).slice(0, 200)}`)) return;
      try {
        await conn.request('memory.delete', { id: m.id, kind: m.kind || 'memory' });
        items = items.filter(x => x !== m);
        renderItems();
      } catch (e) {
        ctx.toast(isUnavailable(e) ? 'Memory is unavailable.' : `Could not delete: ${e.message}`, 'err');
      }
    }

    // ---------------------------------------------------------- remember things on its own
    // general.remember_on_its_own; memory.auto -> {enabled, available, model, provider, cost_usd, idle_s, every_turns, max_new}
    const autoCheck = h('input', { type: 'checkbox' });
    bindSetting(ctx.store, autoCheck, 'general.remember_on_its_own');
    const autoHint = h('div.hint', { style: { margin: '4px 0' } });
    const autoCost = h('div.autocost', { style: { margin: '4px 0' } });
    async function loadAuto() {
      try {
        const st = await conn.request('memory.auto');
        const mins = Math.max(1, Math.round((st.idle_s || 180) / 60));
        const on = !!ctx.store.get('general.remember_on_its_own');     // the switch as it is on screen: the core's answer can be a save behind
        autoHint.textContent = on
          ? 'Connor saves lasting facts as you talk, without being asked: your preferences and dislikes, the people and pets in your life, projects and plans, and what you correct. A toast says what it kept, with Undo.'
          : 'Off. Connor keeps a fact only when you ask it to, and nothing is reviewed.';
        if (!on) autoCost.textContent = '';
        else {
          const price = st.cost_usd == null
            ? `Connor has no price for ${st.provider}, so it can’t say what a review costs.`
            : `Cost: about ${usd(st.cost_usd)} a review at ${st.provider}’s list price, ${st.max_new} facts at most.`;
          autoCost.textContent = `After a chat has been quiet for ${mins} minutes, or after about ${st.every_turns} messages, the Fast model (${st.model}) reads it once for anything missed. ${price} Only your own chats with Connor are read, never Discord, and nothing that looks like a password or key.`
            + (st.available ? '' : ' The Fast model has no key yet (Keys tab), so reviews are skipped until it has.');
        }
      } catch (e) {
        autoHint.textContent = '';
        autoCost.textContent = isUnavailable(e) ? 'Memory is unavailable (the core is not connected).' : e.message;
      }
    }
    let autoWas = null;
    ctx.store.watch('settings', () => {                    // the switch moved (here or elsewhere): say what it means now
      const on = !!ctx.store.get('general.remember_on_its_own');
      if (on !== autoWas) { autoWas = on; loadAuto(); }
    });
    conn.on('memory.saved', () => { if (page.classList.contains('active')) loadItems(); });
    const autoBox = h('fieldset', h('legend', 'Remember things on its own'),
      h('label.check', autoCheck, 'Remember things on its own'), autoHint, autoCost);

    const memBox = h('fieldset', h('legend', 'Memories, notes & to-dos'),
      h('div.row', { style: { marginBottom: '6px' } }, mKind, mFilter, h('button.small', { onclick: loadItems }, 'Refresh'), mCount),
      mStatus,
      h('div.gridwrap', { style: { maxHeight: '260px' } }, h('table.grid',
        h('thead', h('tr', h('th', 'Kind'), h('th', 'Text'), h('th', 'Saved'), h('th', ''))), mBody)));

    // ---------------------------------------------------------- history
    const hBody = h('tbody');
    const hStatus = h('div.unavailable.hidden');
    async function loadHistory() {
      try {
        const r = await conn.request('history.get', { limit: 100 });
        const turns = pairTurns((r && (r.turns || r.history)) || []);
        hStatus.classList.add('hidden');
        clear(hBody);
        if (!turns.length) hBody.append(h('tr', h('td', { colspan: 3, class: 'dim' }, 'No conversation history.')));
        for (const t of turns.slice().reverse()) {
          const user = asText(t.user || t.user_text || t.input || '');
          const bot = asText(t.assistant || t.assistant_text || t.reply || t.output || '') || (t.user ? '(no reply)' : '');
          hBody.append(h('tr',
            h('td', { style: { whiteSpace: 'nowrap', verticalAlign: 'top' } }, fmtDateTime(t.ts || t.created)),
            h('td', { style: { verticalAlign: 'top' } }, String(user).slice(0, 300)),
            h('td', { style: { verticalAlign: 'top', color: 'var(--text-dim)' } }, String(bot).slice(0, 400))));
        }
      } catch (e) {
        clear(hBody);
        hStatus.classList.remove('hidden');
        hStatus.textContent = isUnavailable(e) ? 'History is unavailable.' : e.message;
      }
    }
    const histBox = h('fieldset', h('legend', 'Conversation history'),
      h('div.row', { style: { marginBottom: '6px' } },
        h('button.small', { onclick: loadHistory }, 'Refresh'),
        h('button.small', { onclick: async () => {
          try { await conn.request('chat.new'); ctx.toast('Started a new chat. The last one is kept in Archived, in the Chat tab.', 'info'); loadHistory(); } catch (e) { ctx.toast(isUnavailable(e) ? 'Unavailable.' : e.message, 'warn'); }
        } }, 'New chat')),
      hStatus,
      h('div.gridwrap', { style: { maxHeight: '260px' } }, h('table.grid',
        h('thead', h('tr', h('th', 'When'), h('th', 'You said'), h('th', 'Connor said'))), hBody)));

    page.append(timerBox, watchBox, autoBox, memBox, histBox);
    this._onShow = () => { loadTimers(); loadStopwatches(); loadAuto(); loadItems(); loadHistory(); };
  },

  show() { if (this._onShow) this._onShow(); },
};
