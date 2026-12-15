// General tab: names, location and units, language model, safe search, window, colors, confirmations, API usage.
// (Optional features have their settings in the Modules tab, tuning knobs in the Advanced tab, and
// how Connor sounds in the Voices tab: general.persona is the Connor profile's master.)
import { h, clear } from '../dom.js';
import { bindSetting, enableWhen, getPath } from '../store.js';
import { isUnavailable } from '../ws.js';
import { modelPicker, loadProviders } from '../model_picker.js';
import { colorsBox } from './colors_box.js';

// The Confirmations box: two rows, each Off / Ask / Go ahead unless I say no / Don't ask. A row is a
// group of core/connor/confirm_policy.py GROUPS (settings.confirm.<key>.mode) plus the switch that
// is its Off: PowerShell on/off, Discord sends on/off. A test compares these keys with GROUPS.
// [group key, label, the Off switch, what the row covers].
const CONFIRM_ROWS = [
  ['pc_commands', 'PC commands', 'pc.allow_shell',
    'running PowerShell commands, and closing apps and windows. Off turns PowerShell off only; closing apps and windows keep the choice this row had.'],
  ['discord_sends', 'Discord sends', 'modules.discord.send_enabled',
    'messages and images Connor sends for you, and starting background Discord when a send needs it. Off: nothing is sent.'],
];
const CONFIRM_CHOICES = [['off', 'Off'], ['ask', 'Ask'], ['soft', 'Go ahead unless I say no'], ['never', 'Don’t ask']];
const CONFIRM_SOFT_MIN = 2, CONFIRM_SOFT_MAX = 120, CONFIRM_ASK_MIN = 15, CONFIRM_ASK_MAX = 600;
const secondsIn = (lo, hi) => v => (v !== '' && isFinite(+v) ? Math.max(lo, Math.min(hi, Math.round(+v))) : undefined);
const setIn = (o, path, v) => {
  const ks = path.split('.');
  let t = o;
  ks.forEach((k, i) => { if (i === ks.length - 1) t[k] = v; else t = t[k] = t[k] || {}; });
  return o;
};
/** What a row shows: Off while its switch is off (only an explicit false, so an absent module isn't Off), else its mode. */
const rowChoice = (s, key, offPath) => (getPath(s, offPath) === false ? 'off' : (((s.confirm || {})[key] || {}).mode || 'ask'));

const EFFORTS = [['default', 'Model default'], ['low', 'Low (fastest)'], ['medium', 'Medium'], ['high', 'High'],
  ['xhigh', 'Extra high'], ['max', 'Max (slowest)']];

export default {
  id: 'general',
  label: 'General',

  mount(page, ctx) {
    const { conn, store } = ctx;
    page.classList.add('page-scroll');

    const text = (path, attrs = {}) => { const el = h('input', { type: 'text', ...attrs }); bindSetting(store, el, path); return el; };
    const check = (path, label) => { const el = h('input', { type: 'checkbox' }); bindSetting(store, el, path); return h('label.check', el, label); };
    const sel = (path, opts) => {
      const el = h('select', opts.map(o => (Array.isArray(o) ? h('option', { value: o[0] }, o[1]) : h('option', { value: o }, o))));
      bindSetting(store, el, path);
      return el;
    };

    const namesBox = h('fieldset', h('legend', 'Names'),
      h('div.form',
        h('label', 'Your name:'), text('general.user_name'),
        h('label', 'Assistant:'), text('general.assistant_name')),
      h('div.hint', { style: { marginTop: '6px' } }, 'The assistant’s name is also the wake word, unless the Voice tab sets another.'),
      h('div.row', { style: { marginTop: '6px' } }, h('span.hint', 'How it sounds is in the Voices tab.'),
        h('button.small', { onclick: () => ctx.switchTab('personas') }, 'Voices…')));

    const youBox = h('fieldset', h('legend', 'Location and units'),
      h('div.form',
        h('label', 'Location:'), text('general.location'),
        h('label', 'Units:'), sel('general.units', [['imperial', 'Imperial (°F, mi)'], ['metric', 'Metric (°C, km)']]),
        h('label', 'Currency:'), text('general.currency', { style: { width: '70px' } })));

    // what the chosen providers can't do with the Web switch (the core leaves those tools out)
    const webNote = h('div.hint.hidden');
    const drawWebNote = async () => {
      const l = store.get('llm') || {};
      let list = [];
      try { list = await loadProviders(conn); } catch { return; }
      const lacking = kind => [...new Set([l.fast_provider, l.smart_provider])]
        .map(id => list.find(p => p.id === id)).filter(p => p && !p[kind]).map(p => p.label);
      const noSearch = lacking('web_search'), noFetch = lacking('web_fetch');
      const lines = [];
      if (l.web && noSearch.length) lines.push(`Web search is off for ${noSearch.join(' and ')}: it has none.`);
      if (l.web && noFetch.length) lines.push(`Fetching web pages is off for ${noFetch.join(' and ')}: it has none.`);
      webNote.textContent = lines.join(' ');
      webNote.classList.toggle('hidden', !lines.length);
    };
    store.watch('settings', drawWebNote);

    const llmBox = h('fieldset', h('legend', 'Language model'),
      h('div.form',
        h('label', 'Fast model:'), h('div.col', modelPicker(ctx, { providerPath: 'llm.fast_provider', modelPath: 'llm.fast_model', follow: { providerPath: 'llm.smart_provider', modelPath: 'llm.smart_model' } }),
          h('div.row', h('span.dim', 'effort'), sel('llm.fast_effort', EFFORTS))),
        h('label', 'Smart model:'), h('div.col', modelPicker(ctx, { providerPath: 'llm.smart_provider', modelPath: 'llm.smart_model' }),
          h('div.row', h('span.dim', 'effort'), sel('llm.smart_effort', EFFORTS))),
        h('label', ''), h('div.hint', 'Reasoning effort: how hard the model thinks before answering. Higher = smarter but slower and pricier. '
          + 'Model default leaves it to the model (Claude Haiku 5.5 uses medium and Sonnet 5.5 high; other models use their own). Low or medium keeps voice replies snappy. '
          + 'A provider that takes fewer levels gets the nearest one. Keys and tests for each provider are in the Keys tab.'),
        h('label', 'Web:'), h('div.col', check('llm.web', 'Let Connor search the web and read web pages'),
          h('div.hint', 'Anthropic charges $10 per 1000 searches (Advanced sets how many one question may run). Other providers bill their own way, and reading a page costs the tokens it adds.'),
          webNote),
        h('label', ''), h('div.hint', 'Which turns use the Smart model is in the Advanced tab.')));

    // ---------------------------------------------------------- confirmations (permission settings: never in Advanced)
    const confirmRows = [];
    const askingRows = s => CONFIRM_ROWS.map(([key, , offPath]) => rowChoice(s, key, offPath));
    for (const [key, label, offPath, note] of CONFIRM_ROWS) {
      const choice = h('select', { 'data-confirm': key }, CONFIRM_CHOICES.map(([v, l]) => h('option', { value: v }, l)));
      const apply = () => { choice.disabled = !store.settings; if (store.settings) choice.value = rowChoice(store.settings, key, offPath); };
      store.watch('settings', apply);
      apply();
      choice.addEventListener('change', () => {
        // Off writes the switch only, so the mode last chosen comes back with the next choice; any other
        // choice writes the mode and, if the switch was off, turns it back on, in one patch
        const patch = choice.value === 'off' ? setIn({}, offPath, false)
          : setIn(getPath(store.settings || {}, offPath) === false ? setIn({}, offPath, true) : {}, `confirm.${key}.mode`, choice.value);
        store.patchMany(patch).catch(() => {});
      });
      confirmRows.push(h('label', `${label}:`), h('div.row.wrap', choice, h('span.hint', note)));
    }
    const softWait = h('input', { type: 'number', min: CONFIRM_SOFT_MIN, max: CONFIRM_SOFT_MAX, step: 1, style: { width: '56px' } });
    bindSetting(store, softWait, 'confirm.soft_s', { parse: secondsIn(CONFIRM_SOFT_MIN, CONFIRM_SOFT_MAX) });
    enableWhen(store, s => askingRows(s).includes('soft'), [softWait]);
    const askWait = h('input', { type: 'number', min: CONFIRM_ASK_MIN, max: CONFIRM_ASK_MAX, step: 5, style: { width: '56px' } });
    bindSetting(store, askWait, 'confirm.ask_timeout_s', { parse: secondsIn(CONFIRM_ASK_MIN, CONFIRM_ASK_MAX) });
    const confirmBox = h('fieldset', h('legend', 'Confirmations'),
      h('div.hint', { style: { marginBottom: '6px' } },
        'How Connor asks before doing something for you. Ask: nothing happens until you say yes. '
        + 'Go ahead unless I say no: it goes ahead by itself after the seconds set, even when you are away, '
        + 'unless you stop it first with Cancel, by saying no or stop, or on the VR panel.'),
      h('div.form', ...confirmRows,
        h('label', 'Go ahead after:'), h('div.row', softWait, h('span.dim', 's, for a row on Go ahead unless I say no')),
        h('label', 'Ask waits:'), h('div.row', askWait, h('span.dim', 's for a yes, then gives up and nothing happens. Also used by Hermes, the coding agent and a Discord reply held for its safety.'))),
      h('div.hint', { style: { marginTop: '6px' } },
        'Don’t ask means Connor does it straight away: no question, no countdown and nothing to cancel, so a misheard request or '
        + 'an instruction hidden in a web page goes through. Each one is still written to the log, by kind and without what it was.'),
      h('div.hint', { style: { marginTop: '6px' } },
        'Always asked: shutting down or restarting the PC, killing processes, and installing or removing modules and MCP packages. '
        + 'These are too hard to undo to go ahead on a timer or without asking. '
        + 'Each MCP server’s Confirm and the Permissions of Hermes and the coding agent are in the Modules tab.'));

    const toolsBox = h('fieldset', h('legend', 'Search tools'),
      h('div.form',
        h('label', 'Safe search:'), check('tools.safe_search', 'Filter image search results')));

    // ---------------------------------------------------------- window (Electron prefs, not settings)
    const closeTray = h('input', { type: 'checkbox' });
    const winBox = h('fieldset', h('legend', 'Window'),
      h('label.check', closeTray, 'Closing the window keeps Connor running in the tray'),
      h('div.hint', { style: { marginTop: '6px' } }, 'Quit from the tray icon menu. Voice, hotkeys and VR keep working while the window is hidden.'));
    const prefs = ctx.bridge && ctx.bridge.prefs;
    if (prefs) {
      prefs.get().then(p => { closeTray.checked = !!p.closeToTray; }).catch(() => {});
      closeTray.addEventListener('change', () => prefs.set({ closeToTray: closeTray.checked }));
    } else { closeTray.disabled = true; }

    // ---------------------------------------------------------- API usage / cost
    const usageTotals = h('div.statgrid');
    const usageBody = h('tbody');
    const usageNote = h('div.hint', { style: { marginTop: '6px' } });
    const money = v => (v >= 1 ? `$${v.toFixed(2)}` : v >= 0.01 ? `$${v.toFixed(3)}` : `$${(v || 0).toFixed(4)}`);
    const ktok = n => (n >= 1e6 ? `${(n / 1e6).toFixed(2)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}k` : String(n || 0));
    const usageBox = h('fieldset', h('legend', 'API usage'),
      usageTotals,
      h('div.gridwrap', { style: { maxHeight: '200px', marginTop: '6px' } },
        h('table.grid', h('thead', h('tr', h('th', 'What'), h('th', 'Provider'), h('th', 'Model'), h('th', 'Calls'), h('th', 'Input'),
          h('th', 'Cached'), h('th', 'Output'), h('th', 'Cost'), h('th', 'Per call'))), usageBody)),
      usageNote,
      h('div.row', { style: { marginTop: '6px' } }, h('button.small', { onclick: loadUsage }, 'Refresh')));

    async function loadUsage() {
      try {
        const u = await conn.request('usage.summary', { days: 30 });
        clear(usageTotals);
        for (const [k, label] of [['today', 'Today'], ['week', 'Last 7 days'], ['month', 'Last 30 days']]) {
          const t = u[k] || {};
          usageTotals.append(h('span.k', label), h('span', h('b', money(t.cost || 0)), h('span.dim', `  ${t.calls || 0} calls`)));
        }
        clear(usageBody);
        if (!(u.by_source || []).length) usageBody.append(h('tr', h('td', { colspan: 9, class: 'dim' }, 'No API calls recorded yet.')));
        for (const r of u.by_source || []) {
          const cost = r.cost_source === 'none' ? h('td.num.dim', { title: 'Connor has no prices for this provider.' }, 'not priced')
            : h('td.num', { title: r.cost_source === 'gateway' ? 'What this provider reported.' : 'Estimated from list prices.' }, money(r.cost));
          usageBody.append(h('tr', h('td', r.label), h('td', r.provider_label || r.provider || ''), h('td', String(r.model).replace('claude-', '')), h('td.num', String(r.calls)),
            h('td.num', ktok(r.input + (r.cache_write || 0))), h('td.num', ktok(r.cache_read)), h('td.num', ktok(r.output)),
            cost, r.cost_source === 'none' ? h('td.num.dim', '') : h('td.num', money(r.per_call))));
        }
        const ws = (u.month || {}).web_searches || 0;
        usageNote.textContent = `Anthropic and DeepSeek are estimated from token counts at list prices${ws ? `, with ${ws} web searches` : ''}. `
          + 'OpenRouter and OpenCode rows are what they reported. Local servers and other providers aren’t priced. Each provider’s own console shows the exact bill.';
      } catch (e) {
        clear(usageTotals).append(h('span.unavailable', isUnavailable(e) ? 'Core not connected.' : e.message));
      }
    }
    let usageTimer = null;
    conn.on('usage.updated', () => {
      if (!page.classList.contains('active')) return;
      clearTimeout(usageTimer);
      usageTimer = setTimeout(loadUsage, 800);
    });

    const version = h('i', '');
    store.watch('version', v => { version.textContent = v ? `v${v}` : ''; });
    const thinksWith = h('i', '');
    store.watch('settings', () => { thinksWith.textContent = String(store.get('llm.fast_model') || '').replace('claude-', ''); });
    const colors = colorsBox(ctx);
    this._colors = colors;
    this._confirm = confirmBox;
    page.append(
      h('div.cols', h('div', namesBox, youBox, winBox), h('div', llmBox, toolsBox)),
      colors,
      confirmBox,
      usageBox,
      h('div.badgerow',
        h('span.badge', h('b', 'connor'), version),
        h('span.badge', h('b', 'thinks with'), thinksWith),
        h('span.badge', h('b', 'runs on'), h('i', 'localhost')),
        h('span.badge', h('b', 'best viewed'), h('i', '1100x760'))));

    conn.on('hello', () => { if (page.classList.contains('active')) loadUsage(); });
    this._onShow = () => { loadUsage(); };
  },

  show() { if (this._onShow) this._onShow(); },

  /** switchTab('colors') / switchTab('confirmations'): that box, again once what is above it has its data and its height. */
  open(place) {
    const box = place === 'colors' ? this._colors : place === 'confirmations' ? this._confirm : null;
    if (!box) return;
    const go = () => box.scrollIntoView({ block: 'start' });
    go();
    setTimeout(go, 500);
  },
};
