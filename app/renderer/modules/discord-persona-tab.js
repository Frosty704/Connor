// Discord tab (id "persona", it was Discord Setup): answering on or off and Pause, the background client, the
// people Connor answers (friends and groups in one table), the voice that answers on Discord, what is held for
// you, and what was done, for Connor replying to Discord DMs in your own texting style
// (core/connor/modules/discord/persona, docs/discord-persona.md). The tuning (reply model, effort, thinking, burst
// wait, reply delay, the client's sends per hour) and Persona safety are in the Advanced tab.
//   persona.status ; persona.pause {minutes?} ; persona.resume ; discord_bridge.status
//   discord_bridge.builds -> the Discord builds for the background client's picker
//   personas.list -> voices for the Voice column and the voice box (a voice is made in the Voices tab, with the
//     import of your messages and the build from them), the cost of the voice box, and the names of the voices in Recent
//     activity ; personas.preview {surface}
//   personas.sends -> which voice really answers, under the Voice column (how much of a voice is sent is the voice's own
//     setting now, in the Advanced tab)
//   persona.drafts.list {status} ; persona.log {limit} (rows carry profile and detail when a reply was made)
//   usage.summary -> what a reply has cost, for the notice on adding the first friend
//   discord_bridge.groups -> the group DMs the DM list has shown
//   settings.modules.discord.{persona_enabled, friends[], groups[], surface, friend_notice_seen, ...}
import { h, clear, fmtDateTime } from '../dom.js';
import { bindSetting } from '../store.js';
import { isUnavailable } from '../ws.js';
import { renderCard } from '../cards.js';
import { loadProviders } from '../model_picker.js';
import { loadVoices, hasVoice, voiceText } from './discord_voice.js';

const ACTION_BADGE = {
  auto_sent: ['auto', 'sent', ''], group_sent: ['group', 'sent', ''], draft: ['draft', 'new', 'warn'], draft_sent: ['draft', 'sent', ''],
  draft_skipped: ['draft', 'skip', 'off'], owner_sent: ['typed', 'sent', 'off'], aborted: ['auto', 'abort', 'warn'], send_failed: ['send', 'fail', 'bad'],
  reply_fallback: ['reply', 'plain', 'warn'], ignored: ['dm', 'ignored', 'off'], skipped: ['dm', 'skipped', 'off'], paused: ['kill', 'pause', 'warn'],
};
const GROUP_MODES = [['off', 'Off'], ['addressed', 'When addressed'], ['everything', 'Everything']];
const GROUP_MODE_TITLE = 'Off: read and shown, Connor stays quiet. When addressed: answers when someone says your name or an alias, or replies to you. Everything: waits for the chat to settle, then writes one reply about it.';
const CHANNEL_RE = /(?:\/channels\/@me\/)?(\d{15,22})\s*$/;
const num0 = n => Number(n || 0).toLocaleString();
const TERMS_NOTE = 'Driving your own Discord account from a program is against Discord’s terms, and the account could be limited or banned.';
const money = v => (v >= 1 ? `$${v.toFixed(2)}` : v >= 0.01 ? `$${v.toFixed(3)}` : v >= 0.0001 ? `$${v.toFixed(4)}` : v > 0 ? 'under $0.0001' : '$0');
const about = v => (v > 0 && v < 0.0001 ? money(v) : `about ${money(v)}`);
// The providers Connor has list prices for (core/connor/usage.py PRICED_PROVIDERS; the core sends them, this is for an
// older core) and the size of a typical DM reply for an estimate before any exist: about 4,500 input tokens (a full
// profile's prompt measured at about 4.4k; rules, the profile, the chat and retrieved examples) and a short answer.
const PRICED = ['anthropic', 'deepseek'];
const REPLY_TOKENS = { input: 4500, output: 100 };
/** The list price of a model from usage.summary's prices, found as core/connor/usage.py _price finds it. */
function listPrice(prices, model) {
  const keys = Object.keys(prices || {}).filter(k => !k.endsWith('@long')).sort((a, b) => b.length - a.length);
  return (prices || {})[keys.find(k => String(model || '').startsWith(k)) || 'claude-sonnet-5-5'] || null;
}

/** What one reply costs, in words, from the provider table and the usage of past replies (usage.summary,
 *  source persona_reply): the model it calls, then a measured average per call, or with no replies yet a
 *  list-price estimate for a typical reply, or why there is no figure. */
function replyCostText(providers, usage, provider, model) {
  const row = (providers || []).find(p => p.id === provider);
  const label = (row && row.label) || provider || 'your provider';
  const which = `${String(model || '').replace('claude-', '') || 'the Fast model'} on ${label}`;
  const head = `Each reply is one call to your reply model (${which})`;
  if (row && row.url_editable) return `${head}. A server on this PC bills nothing per token: it costs context and time there.`;
  const rows = ((usage && usage.by_source) || []).filter(r => r.source === 'persona_reply');
  const priced = rows.filter(r => r.cost_source !== 'none');
  const calls = priced.reduce((n, r) => n + (r.calls || 0), 0);
  if (calls) return `${head}, ${about(priced.reduce((n, r) => n + (r.cost || 0), 0) / calls)} per call by your last ${usage.period_days || 30} days of replies.`;
  const pricedBy = (usage && Array.isArray(usage.priced_providers)) ? usage.priced_providers : PRICED;   // the core's list; PRICED for an older core
  if (rows.length || (provider && !pricedBy.includes(provider))) return `${head}. Connor has no prices for ${label}, so its own console shows the bill.`;
  const p = model && listPrice(usage && usage.prices, model);
  if (p) {
    const est = (REPLY_TOKENS.input * p.input + REPLY_TOKENS.output * p.output) / 1e6;
    return `${head}, ${about(est)} per reply at list price (an estimate from ${num0(REPLY_TOKENS.input)} input and ${num0(REPLY_TOKENS.output)} output tokens; no replies yet).`;
  }
  return `${head}. No replies have been made yet; the API usage table in the General tab shows what they cost once there are some.`;
}

// The line under a row's Voice: which voice really answers there, from one personas.sends entry. A chosen voice that is gone or
// has no text is answered by yours instead, and it says so.
function voiceHint(e, chosen, nameOf, answers = true) {
  if (!e) return { text: '', title: '', warn: false };
  const who = id => (id === 'me' ? 'you' : nameOf(id));
  if (!answers) return { text: `Not answered (voice: ${who(e.profile)})`, title: `Connor doesn’t answer here, so no voice writes replies. If it did: ${who(e.profile)}.`, warn: false };
  if (e.replaced) return { text: `Answers as ${who(e.profile)}: ${nameOf(chosen)} has no text`, title: 'The chosen profile is gone or has no text, so yours answers instead.', warn: true };
  return { text: `Answers as ${who(e.profile)}`, title: `The voice that writes the replies here: ${who(e.profile)}.`, warn: false };
}

const badge = (b, i, cls = '') => h(`span.badge${cls ? '.' + cls : ''}`, h('b', b), h('i', i));
const errText = (e, what) => (isUnavailable(e) ? `${what} unavailable (core not connected or persona service not running).` : (e && e.message) || String(e));

export default {
  id: 'persona',
  label: 'Discord',

  mount(page, ctx) {
    const { conn, store, toast } = ctx;
    page.classList.add('page-scroll', 'persona');
    const active = () => page.classList.contains('active');

    // ======================================================== answering: the status line, the switch, Pause
    const stLamp = h('span.lamp'), stText = h('b'), stSub = h('span.dim');
    const brLamp = h('span.lamp'), brText = h('span'), brSub = h('div.hint');
    const profileLine = h('div.hint', { dataset: { note: 'profile-built' } });
    const enabledEl = h('input', { type: 'checkbox' });
    const PAUSE_TITLE = 'Stop all auto-replies for now';
    const pauseBtns = [[15, 'Pause 15 min'], [60, 'Pause 1 h'], [0, 'Pause until resumed']].map(([minutes, label]) =>
      h('button.small', { dataset: { pause: String(minutes) }, title: PAUSE_TITLE, onclick: () => pause(minutes) }, label));
    const resumeBtn = h('button.small', { onclick: resume }, 'Resume');
    let status = null;
    // (mounted when the Discord module starts, so settings may already be there: bind after the state above)
    bindSetting(store, enabledEl, 'modules.discord.persona_enabled', { onApply: () => renderStatusLine() });

    function renderStatusLine() {
      const on = store.get('modules.discord.persona_enabled');
      for (const b of pauseBtns) { b.disabled = !on; b.title = on ? PAUSE_TITLE : 'Answering is off already'; }
      if (!status) { stLamp.className = 'lamp'; resumeBtn.disabled = true; return; }
      const paused = status.paused;
      stLamp.className = 'lamp' + (!on ? '' : paused ? ' warn' : ' on');
      stText.textContent = !on ? 'Off' : paused ? 'Paused' : 'On';
      stSub.textContent = !on ? '- no Discord message is answered' : paused
        ? (status.paused_forever ? '- until you resume' : `- until ${fmtDateTime(status.paused_until)}`)
        : '- answering the friends and groups below that have it on';
      resumeBtn.disabled = !paused;
    }

    async function loadStatus() {
      try {
        status = await conn.request('persona.status');
        renderStatusLine();
        const p = status.profile || {};
        profileLine.textContent = `Your texting profile: ${status.building ? 'building…' : p.exists ? `built ${fmtDateTime(p.updated)}` : 'not built yet'}.`;
      } catch (e) {
        status = null;
        stLamp.className = 'lamp err';
        stText.textContent = 'Unavailable';
        stSub.textContent = `- ${errText(e, 'Persona')}`;
        profileLine.textContent = '';
      }
    }

    async function loadBridge() {
      try {
        const b = await conn.request('discord_bridge.status');
        const ok = b.running && b.logged_in;
        const acct = b.account && (b.account.display || b.account.username || (typeof b.account === 'string' ? b.account : ''));
        const on = b.build_label ? ` on ${b.build_label}` : '';
        brLamp.className = 'lamp' + (ok ? ' on' : b.running || b.mode === 'starting' ? ' warn' : b.last_error ? ' err' : '');
        brText.textContent = b.mode === 'starting' ? 'starting…'
          : b.own_client ? b.own_client
          : ok ? `connected${acct ? ` as ${acct}` : ''}${on} (${b.mode === 'visible' ? 'window shown - read-only' : 'hidden'})`
          : b.running ? `running${on}, not logged in - click "Show window" to log in` : 'stopped';
        showBtn.disabled = b.mode === 'starting';
        hideBtn.disabled = b.mode !== 'visible';
        brSub.textContent = [b.watching && `watching: ${Array.isArray(b.watching) ? b.watching.join(', ') || 'nobody' : b.watching}`,
          b.sends_last_hour != null && `${b.sends_last_hour} sent this hour`, b.last_error && b.last_error !== b.own_client && `last error: ${b.last_error}`]
          .filter(Boolean).join(' · ');
      } catch (e) {
        brLamp.className = 'lamp';
        brText.textContent = /unknown command/i.test(e.message || '') ? 'bridge not installed' : 'unknown (core not connected)';
        brSub.textContent = '';
      }
    }

    // ---- background Discord client (bridge) controls
    const bridgeEl = h('input', { type: 'checkbox' });
    store.watch('settings', () => { bridgeEl.checked = store.get('modules.discord.bridge') === 'background'; });
    bridgeEl.addEventListener('change', async () => {
      const on = bridgeEl.checked;
      brText.textContent = on ? 'starting…' : 'stopping…';
      brLamp.className = 'lamp warn';
      try {
        await store.patch('modules.discord.bridge', on ? 'background' : 'off');   // core starts/stops it
        // explicit start/stop too, in case the core predates the live setting hook
        await conn.request(on ? 'discord_bridge.start' : 'discord_bridge.stop', {}, { timeout: 90000 }).catch(() => {});
      } catch (e) { toast(errText(e, 'Bridge'), 'err'); }
      loadBridge();
    });
    async function bridgeCmd(cmd) {
      try { await conn.request(cmd, {}, { timeout: 90000 }); } catch (e) { toast(errText(e, 'Bridge'), 'err'); }
      loadBridge();
    }
    const showBtn = h('button.small', { onclick: () => bridgeCmd('discord_bridge.show'),
      title: 'Bring the background Discord window onto your screen (to log in or check it). Read-only while shown.' }, 'Show window');
    const hideBtn = h('button.small', { onclick: () => bridgeCmd('discord_bridge.start'),
      title: 'Send it back to the hidden desktop' }, 'Hide window');

    // ---- which Discord the background client is
    const buildEl = h('select.bridgebuild', { title: 'Which Discord runs as the background client. Only installed ones are offered.' });
    const buildNote = h('div.hint');
    let builds = [], buildsDrawn = null;
    const savedBuild = () => store.get('modules.discord.bridge_build') || 'stable';
    const BUILD_LABELS = { stable: 'Discord Stable', ptb: 'Discord PTB', canary: 'Discord Canary' };
    function renderBuilds() {
      const saved = savedBuild();
      const drawn = JSON.stringify([builds, saved]);
      if (drawn === buildsDrawn) return;
      buildsDrawn = drawn;
      const rows = builds.filter(b => b.installed || b.id === saved);
      clear(buildEl).append(...rows.map(b => h('option', { value: b.id },
        b.label + (!b.installed ? ' (not installed)' : b.own ? ' (open as your own)' : ''))));
      if (![...buildEl.options].some(o => o.value === saved)) buildEl.append(new Option(BUILD_LABELS[saved] || saved, saved));
      buildEl.value = saved;
      buildNote.textContent = builds.filter(b => !b.installed).map(b => `${b.label} is not installed: get it from discord.com.`).join(' ');
    }
    async function loadBuilds() {
      try { builds = (await conn.request('discord_bridge.builds')).builds || []; } catch { builds = []; }
      renderBuilds();
    }
    bindSetting(store, buildEl, 'modules.discord.bridge_build', { format: v => v || 'stable', onApply: () => renderBuilds() });
    // the core closes the old client when the setting changes, so look again a moment later
    buildEl.addEventListener('change', () => setTimeout(() => { loadBridge(); loadBuilds(); }, 400));
    // keep the status fresh while the tab is open
    setInterval(() => { if (active()) { loadBridge(); loadBuilds(); } }, 5000);

    async function pause(minutes) {
      try {
        const r = await conn.request('persona.pause', minutes ? { minutes } : {});
        toast(minutes ? `Discord answering paused for ${minutes >= 60 ? `${minutes / 60} h` : `${minutes} min`}.` : 'Discord answering paused until you resume.', 'warn', 'Persona');
        if (r && r.cancelled) toast(`Cancelled ${r.cancelled} pending auto-repl${r.cancelled > 1 ? 'ies' : 'y'}.`, 'info', 'Persona');
      } catch (e) { toast(errText(e, 'Pause'), 'err'); }
      loadStatus();
    }
    async function resume() {
      try { await conn.request('persona.resume'); toast('Discord answering resumed.', 'info', 'Persona'); } catch (e) { toast(errText(e, 'Resume'), 'err'); }
      loadStatus();
    }

    const statusBox = h('fieldset', { dataset: { sec: 'status' } }, h('legend', 'Answering on Discord'),
      h('div.row', { style: { marginBottom: '6px' } }, stLamp, h('span', 'Answering on Discord:'), stText, stSub),
      h('label.check', { style: { marginBottom: '6px' }, title: 'The one switch. Off: nothing is answered on Discord, whatever each friend or group below says.' },
        enabledEl, h('b', 'Answer my Discord messages')),
      h('div.row.wrap', { style: { margin: '6px 0 8px' } }, ...pauseBtns, resumeBtn),
      h('div.row', brLamp, h('span', 'Background Discord client:'), brText, showBtn, hideBtn),
      brSub,
      h('div.row.wrap', { style: { margin: '6px 0 2px' } },
        h('label.check', { title: 'Runs the Discord you pick here on a hidden desktop so Connor can read and answer DMs without touching your main Discord or your game. Off: it starts only when something needs it, and asks first.' },
          bridgeEl, 'Start it with Connor'),
        buildEl),
      h('div.hint', 'Pick a Discord you don’t use yourself. Each one has its own login: log in once with Show window.'),
      h('div.hint', { dataset: { note: 'discord-terms' } }, TERMS_NOTE),
      buildNote);

    // ======================================================== profiles, and what each choice of voice sends
    let allProfiles = [];          // every profile, Connor’s own included (Discord can be answered as it)
    let profileList = [];          // the ones a friend or group can have (not Connor’s own)
    let surfaces = {};             // personas.list's cost of what Discord sends
    const voiceLabel = p => (p.id === 'me' ? 'You' : p.name);
    const nameOf = id => { const p = allProfiles.find(x => x.id === id); return p ? voiceLabel(p) : id; };
    async function loadProfiles() {
      try {
        const r = await conn.request('personas.list');
        allProfiles = r.profiles || [];
        surfaces = r.surfaces || {};
        profileList = allProfiles.filter(p => p.id !== 'connor');
        renderPeople();
        fillSurface();
        conn.request('personas.preview', { surface: 'discord' }).then(c => { surfaces.discord = c; fillSurface(); }).catch(() => {});
      } catch { profileList = []; allProfiles = []; }
    }

    // ---- which voice answers: from the core, so this can't drift from what a reply does
    let sends = { friend: {}, group: {} };
    const painters = [];
    async function loadSends() {
      try { sends = await conn.request('personas.sends'); } catch { sends = { friend: {}, group: {} }; }
      for (const paint of painters) paint();
    }
    /** A row's Voice select with its hint (which voice really answers). The table skips a redraw while one of its controls
     *  has focus, so each paints itself as soon as the choice changes. */
    function voiceCells(kind, row, save, answers = () => true) {
      const profile = h('select', { style: { width: '100%' }, title: 'Which voice answers here. Same as Discord: the one chosen under “On Discord, Connor answers as”. How much of a voice is sent is set per voice in the Advanced tab.' },
        h('option', { value: '' }, 'Same as Discord'), profileList.map(p => h('option', { value: p.id }, voiceLabel(p))));
      if (row.profile && ![...profile.options].some(o => o.value === row.profile)) profile.append(new Option(row.profile, row.profile));
      profile.value = row.profile || '';
      const hint = h('div.hint.sendsnote', { dataset: { cell: 'voice-hint' } });
      const paint = () => {
        const e = ((sends[kind] || {})[profile.value] || {}).default;
        const v = voiceHint(e, profile.value || (store.get('modules.discord.surface') || {}).profile, nameOf, answers());
        hint.textContent = v.text;
        hint.title = v.title;
        hint.classList.toggle('edited', v.warn);
      };
      painters.push(paint);
      profile.addEventListener('change', () => { save('profile', profile.value); paint(); });
      paint();
      return { profile, hint, paint };
    }
    let sendsSurface = '';
    store.watch('settings', () => {
      // the core's own copy, not the optimistic one: the question must not reach the core before the change does
      const confirmed = ((((store.confirmed || store.settings || {}).modules || {}).discord || {}).surface) || null;
      const now = JSON.stringify(confirmed);
      if (now === sendsSurface) return;
      sendsSurface = now;
      if (active()) loadSends();
    });

    // ======================================================== people Connor answers: friends and groups in one table
    const friendsList = () => JSON.parse(JSON.stringify(store.get('modules.discord.friends') || []));
    const saveFriends = list => store.patch('modules.discord.friends', list).catch(() => {});
    const groupList = () => JSON.parse(JSON.stringify(store.get('modules.discord.groups') || []));
    const saveGroups = list => store.patch('modules.discord.groups', list).catch(() => {});
    let seenGroups = [];
    const seenName = id => (seenGroups.find(g => g.id === id) || {}).name || '';
    const expanded = new Set();    // the rows whose More is open: kept across a redraw

    function updateFriend(i, key, value) {
      const list = friendsList();
      const f = list[i];
      if (!f) return;
      if (key === 'aliases') f.aliases = String(value).split(',').map(s => s.trim()).filter(Boolean);
      else if (key === 'name') {
        const n = String(value).trim();
        if (!n) { toast('A friend needs a name.', 'warn'); renderPeople(true); return; }
        f.name = n;
      } else if (key === 'prefix' && String(value).trim().startsWith('/')) {
        toast('A prefix can’t start with / because Discord would treat every message as a command.', 'warn');
        renderPeople(true);
        return;
      } else f[key] = typeof value === 'string' ? value.trim() : value;
      saveFriends(list);
    }

    function updateGroup(id, key, value) {
      const list = groupList();
      const g = list.find(x => x.id === id);
      if (!g) return;
      if (key === 'prefix' && String(value).trim().startsWith('/')) {
        toast('A prefix can’t start with / because Discord would treat every message as a command.', 'warn');
        renderPeople(true);
        return;
      }
      g[key] = typeof value === 'string' ? value.trim() : value;
      saveGroups(list);
    }

    const textCell = (row, key, update, attrs = {}) => {
      const el = h('input', { type: 'text', value: key === 'aliases' ? (row.aliases || []).join(', ') : (row[key] || ''), ...attrs });
      el.addEventListener('change', () => update(key, el.value));
      el.addEventListener('keydown', e => { if (e.key === 'Enter') el.blur(); });
      return el;
    };
    const moreButton = key => h('button.small', { dataset: { more: key }, title: 'Aliases and the ID',
      onclick: () => { if (expanded.has(key)) expanded.delete(key); else expanded.add(key); renderPeople(true); } }, expanded.has(key) ? 'Less' : 'More');
    const moreRow = (key, ...fields) => (expanded.has(key)
      ? [h('tr.more', { dataset: { moreFor: key } }, h('td', { colspan: 7 }, h('div.form', ...fields)))] : []);

    function friendRows(f, i) {
      const key = `friend:${String(f.name).toLowerCase()}`;
      const update = (k, v) => updateFriend(i, k, v);
      const auto = h('input', { type: 'checkbox', checked: !!f.auto_reply, title: 'Answer this friend as you. Off: they stay on the list, but their messages get no reply.' });
      const v = voiceCells('friend', f, update, () => auto.checked);
      auto.addEventListener('change', () => { updateFriend(i, 'auto_reply', auto.checked); v.paint(); });
      return [h(`tr.person${f.auto_reply ? '.autorow' : ''}`, { dataset: { kind: 'friend', name: f.name } },
        h('td', textCell(f, 'name', update)),
        h('td', { style: { textAlign: 'center' } }, auto),
        h('td', v.profile, v.hint),
        h('td', textCell(f, 'prefix', update, { maxLength: 40 })),
        h('td', textCell(f, 'notes', update)),
        h('td.actions', moreButton(key)),
        h('td.actions', h('button.small.danger', { onclick: () => {
          if (!confirm(`Remove ${f.name} from the people Connor answers?\n\nTheir DMs will be ignored from now on.`)) return;
          const l = friendsList(); l.splice(i, 1); saveFriends(l);
        } }, 'Remove'))),
      ...moreRow(key,
        h('label', 'Aliases:'), textCell(f, 'aliases', update),
        h('label', 'User ID:'), textCell(f, 'user_id', update, { className: 'mono' }))];
    }

    function groupRows(g) {
      const key = `group:${g.id}`;
      const update = (k, v) => updateGroup(g.id, k, v);
      const mode = h('select', { style: { width: '100%' }, title: GROUP_MODE_TITLE }, GROUP_MODES.map(([v, l]) => h('option', { value: v }, l)));
      mode.value = g.mode || 'off';
      const v = voiceCells('group', g, update, () => mode.value !== 'off');
      mode.addEventListener('change', () => { update('mode', mode.value); v.paint(); });
      return [h(`tr.person${g.mode && g.mode !== 'off' ? '.autorow' : ''}`, { dataset: { kind: 'group', id: g.id } },
        h('td', seenName(g.id) || g.name || h('span.dim', 'unnamed'), ' ', h('span.dim', '(group)')),
        h('td', mode),
        h('td', v.profile, v.hint),
        h('td', textCell(g, 'prefix', update, { maxLength: 40 })),
        h('td', textCell(g, 'notes', update)),
        h('td.actions', moreButton(key)),
        h('td.actions', h('button.small.danger', { onclick: () => {
          if (!confirm(`Stop watching ${seenName(g.id) || g.name || 'this group'}?\n\nIts messages stay in the Discord sub-tab of Chat.`)) return;
          saveGroups(groupList().filter(x => x.id !== g.id));
        } }, 'Remove'))),
      ...moreRow(key,
        h('label', 'Channel ID:'), h('span.mono', g.id))];
    }

    const pBody = h('tbody');
    const pTable = h('table.grid.friends',
      h('colgroup', h('col', { style: { width: '120px' } }), h('col', { style: { width: '130px' } }), h('col', { style: { width: '170px' } }),
        h('col', { style: { width: '80px' } }), h('col'), h('col', { style: { width: '58px' } }), h('col', { style: { width: '68px' } })),
      h('thead', h('tr', h('th', 'Name'),
        h('th', { title: 'A friend: on answers them as you, off lists them without answering. A group: Off, When addressed or Everything.' }, 'Answers'),
        h('th', { title: 'Which voice answers them. Same as Discord is the voice chosen under “On Discord, Connor answers as”; the line under it names the one that really does. Voices are made in the Voices tab.' }, 'Voice'),
        h('th', { title: 'Put at the start of every text Connor sends them, so they can tell it is Connor. Leave blank for none.' }, 'Prefix'),
        h('th', 'Notes'), h('th', ''), h('th', ''))), pBody);

    const seenPick = h('select', { style: { minWidth: '210px' } });
    const groupId = h('input', { type: 'text', style: { width: '170px' }, className: 'mono', title: 'A channel ID, or the link of a group from Discord' });
    function renderPeople(force = false) {
      const have = new Set(groupList().map(g => g.id));
      const open = seenGroups.filter(g => !have.has(g.id));
      clear(seenPick).append(...(open.length ? open.map(g => h('option', { value: g.id }, g.name || g.id))
        : [h('option', { value: '' }, 'Groups appear here after Chat > Discord lists them')]));
      seenPick.disabled = !open.length;
      if (!force && pTable.contains(document.activeElement)) return;   // don't clobber typing
      clear(pBody);
      painters.length = 0;
      const friends = friendsList(), groups = groupList();
      if (!friends.length && !groups.length) pBody.append(h('tr', h('td', { colspan: 7, class: 'dim' }, 'Nobody yet. Only the friends and groups listed here are answered or imported.')));
      friends.forEach((f, i) => pBody.append(...friendRows(f, i)));
      for (const g of groups) pBody.append(...groupRows(g));
    }
    store.watch('settings', () => renderPeople());
    pTable.addEventListener('focusout', e => { if (!pTable.contains(e.relatedTarget)) setTimeout(() => renderPeople(), 0); });
    async function loadGroups() {
      try { seenGroups = (await conn.request('discord_bridge.groups')).groups || []; } catch { seenGroups = []; }
      renderPeople();
    }
    conn.on('discord_bridge.groups', d => { seenGroups = (d && d.groups) || []; renderPeople(); });

    // The notice for the first friend on an install where the persona was never on. It isn't a dialog: it
    // sits above the table until dismissed, and what it says is only said once (friend_notice_seen).
    const noticeBox = h('div.note.warn', { dataset: { note: 'first-friend' }, style: { display: 'none', marginBottom: '6px' } });
    async function showFriendNotice(name) {
      // as the core picks it (service.py reply_model): the persona's own pair only when it has a model, else Fast
      const d = store.get('modules.discord') || {};
      const provider = d.persona_model ? (d.persona_provider || '') : (store.get('llm.fast_provider') || '');
      const model = d.persona_model || store.get('llm.fast_model') || '';
      const [providers, usage] = await Promise.all([loadProviders(conn).catch(() => []), conn.request('usage.summary', { days: 30 }).catch(() => null)]);
      clear(noticeBox).append(
        h('div', h('b', `Connor will answer ${name} from your Discord account.`),
          ' Replies start once you turn on “Answer my Discord messages” above; until then nothing is sent. Turn a friend’s Answers off to stop answering them.'),
        h('div', { style: { marginTop: '4px' } }, TERMS_NOTE),
        h('div', { dataset: { note: 'reply-cost' }, style: { marginTop: '4px' } }, replyCostText(providers, usage, provider, model)),
        h('div.row', { style: { marginTop: '6px' } }, h('button.small', { onclick: () => { noticeBox.style.display = 'none'; } }, 'Got it')));
      noticeBox.style.display = '';
    }
    const newName = h('input', { type: 'text', style: { width: '200px' } });
    const addFriend = () => {
      const n = newName.value.trim().replace(/^@/, '');
      if (!n) return;
      const list = friendsList();
      if (list.some(f => String(f.name).toLowerCase() === n.toLowerCase())) { toast(`${n} is already listed.`, 'warn'); return; }
      list.push({ name: n, user_id: '', aliases: [], notes: '', prefix: '', profile: '', auto_reply: true });
      newName.value = '';
      saveFriends(list);
      if (!store.get('modules.discord.friend_notice_seen')) {
        // the first friend: say it once. Never when the persona has been on already: the owner knows.
        if (!store.get('modules.discord.persona_enabled')) showFriendNotice(n);
        store.patch('modules.discord.friend_notice_seen', true).catch(() => {});
      }
    };
    newName.addEventListener('keydown', e => { if (e.key === 'Enter') addFriend(); });

    function addGroup(id, name) {
      const list = groupList();
      if (list.some(g => g.id === id)) { toast('That group is already listed.', 'warn'); return; }
      // adding a group says it should be answered, so it starts on "when addressed": only its name, an alias or a reply to you
      list.push({ id, name: name || seenName(id), mode: 'addressed', prefix: '', profile: '', notes: '' });
      saveGroups(list);
    }
    const addById = () => {
      const m = CHANNEL_RE.exec(groupId.value.trim());
      if (!m) { toast('That isn’t a channel ID or a link to a group.', 'warn'); return; }
      groupId.value = '';
      addGroup(m[1]);
    };
    groupId.addEventListener('keydown', e => { if (e.key === 'Enter') addById(); });
    const aliases = h('input', { type: 'text', style: { width: '220px' }, title: 'Other names people call you. Your name and account names already count.' });
    bindSetting(store, aliases, 'modules.discord.self_aliases', {
      format: v => (v || []).join(', '), parse: v => v.split(',').map(s => s.trim()).filter(Boolean) });
    const num = (path, min, max, step = 1) => {
      const el = h('input', { type: 'number', min, max, step });
      bindSetting(store, el, path, { parse: v => {
        if (v === '' || !isFinite(+v)) return undefined;
        const n = Math.max(min, Math.min(max, +v));
        return step < 1 ? Math.round(n * 100) / 100 : Math.round(n);
      } });
      return el;
    };

    const peopleBox = h('fieldset', { dataset: { sec: 'people' } }, h('legend', 'People Connor answers'),
      noticeBox,
      h('div.gridwrap', { style: { maxHeight: '340px' } }, pTable),
      h('div.row.wrap', { style: { marginTop: '6px' } }, newName, h('button.small', { onclick: addFriend }, 'Add friend'),
        h('span.hint', 'A new friend is answered as you. Untick Answers on their row to list them without answering.')),
      h('div.row.wrap', { style: { marginTop: '6px' } }, seenPick,
        h('button.small', { onclick: () => { if (seenPick.value) addGroup(seenPick.value); } }, 'Add group'),
        h('span', { style: { marginLeft: '8px' } }, 'or by ID:'), groupId, h('button.small', { onclick: addById }, 'Add')),
      h('div.sub', { style: { marginTop: '10px' } }, 'All groups'),
      h('div.form', { style: { marginTop: '4px' } },
        h('label', 'Also answers to:'), h('div.row', aliases, h('span.dim', 'for “When addressed”')),
        h('label', 'Between replies:'), h('div.row', num('modules.discord.group_min_gap_s', 0, 7200), h('span.dim', 's at least, in one group'))),
      h('div.hint', { style: { marginTop: '8px' } }, 'Auto-reply friends always get an answer: plans and money stay non-committal, and if they sincerely ask “are you a bot?” Connor says it’s Connor. A friend with Answers off stays on the list but isn’t answered.'),
      h('div.hint', { style: { marginTop: '4px' } }, 'In Safe mode, the default, there is one exception: a reply about someone’s safety (self-harm, being in danger, a crisis line or emergency services) is never sent in your name. It is held for you under Held for you below, with an urgent alert and a spoken “send it?” that waits for your yes, and for 30 minutes nothing more on that topic goes out to that friend or group. Ordinary replies carry on. Unfiltered treats dark humour as banter and never holds a reply back: choose it under Persona safety in the Advanced tab. To make Connor forget an earlier part of a chat, use Clear context in the Discord sub-tab of Chat.'),
      h('div.hint', { style: { marginTop: '4px' } }, 'A group listed here is opened whenever it has new messages, which marks it read on all your devices. Others stay unread until you open them in the Discord sub-tab of Chat. A group reply isn’t owed to anyone: it can stay quiet, and no drafts are made. Your own example lines come from your DMs, so a group never gets them, even when that voice is set to send full text and examples.'));

    // ======================================================== the voice that answers on Discord
    // Which voice: here. What it is, its text, its spoken voice and how it is taught are in the Voices tab; how much of it is sent,
    // and the counts and strength for this place, are in the Advanced tab.
    const SURF = 'modules.discord.surface';
    const surfProfile = h('select', { dataset: { sel: 'surface-profile' } });
    const surfCost = h('div.pcost', { dataset: { note: 'voice-cost' } }), surfWarn = h('div.hint.edited');
    // (bound last: binding paints at once, and painting needs the controls above)
    const applySurf = bindSetting(store, surfProfile, `${SURF}.profile`);
    function fillSurface() {
      clear(surfProfile).append(...allProfiles.map(p => h('option', { value: p.id }, voiceLabel(p))));
      applySurf();
      const c = surfaces.discord;
      const row = allProfiles.find(p => p.id === (c || {}).profile);
      if (!c) { clear(surfCost); surfWarn.textContent = ''; return; }
      clear(surfCost).append(`Adds ${c.estimated ? 'about ' : ''}${num0(c.cached)} tokens per message`, c.uncached ? `, plus about ${num0(c.uncached)} not cached` : '');
      surfWarn.textContent = c.fell_back ? 'No short version yet, so this sends the full text. It is made in the Voices tab.'
        : row && row.state === 'out_of_date' ? 'Its short version is out of date. It keeps serving until a new one is made.' : '';
    }
    const voiceBox = h('fieldset', { dataset: { sec: 'discord' } }, h('legend', 'Voice on Discord'),
      h('div.row.wrap', h('b', 'On Discord, Connor answers as'), surfProfile,
        h('button.small', { onclick: () => ctx.switchTab('personas'), title: 'Voices are made, edited and tried in the Voices tab, which also teaches yours how you text' }, 'Open the Voices tab')),
      surfCost, surfWarn, profileLine,
      h('div.hint', { style: { marginTop: '6px' } }, 'It always goes by your name on Discord. Only samples of your messages (friends’ lines as context) go to your smart model. No profiles of your friends are built.'));

    // ======================================================== held for you
    // Friends without auto-reply get no drafts. What is held is a reply that raises someone's safety (Safe mode), a send that
    // failed partway, or a draft you asked Connor for. The box is one dim line until something is held.
    const draftHost = h('div.draftgrid');
    const draftFilter = h('select', ['pending', 'all', 'sent', 'skipped'].map(s => h('option', { value: s }, s[0].toUpperCase() + s.slice(1))));
    const draftCount = h('span.dim');
    const heldNone = h('div.row', h('span.dim', { dataset: { note: 'held-none' } }, 'Nothing is held for you.'),
      h('button.small', { onclick: () => { earlier = true; draftFilter.value = 'all'; loadDrafts(true); } }, 'Show earlier'));
    const heldHead = h('div.row', { style: { marginBottom: '6px' } }, draftFilter, h('button.small', { onclick: () => loadDrafts(true) }, 'Refresh'), draftCount,
      h('span.hint', 'In Safe mode a reply about someone’s safety waits here for you. Ask Connor “draft a reply to tomfox” for one on demand.'));
    let earlier = false;       // the owner asked to see handled ones too, so the list stays open
    heldHead.style.display = draftHost.style.display = 'none';      // until the first look says something is held
    // Keyed: existing cards are kept (they follow their own status events and may be mid-edit);
    // cards that just got sent/skipped stay visible until a manual refresh / filter change.
    const cells = new Map();
    async function loadDrafts(force = false) {
      try {
        const r = await conn.request('persona.drafts.list', { status: draftFilter.value, limit: 40 });
        const list = (r && r.drafts) || [];
        draftCount.textContent = `${list.length} draft${list.length === 1 ? '' : 's'}`;
        if (draftFilter.value === 'pending') earlier = false;
        const ids = new Set(list.map(d => String(d.id)));
        for (const [id, cell] of cells) {
          const st = cell.querySelector('.card') && cell.querySelector('.card').dataset.status;
          if (force || (!ids.has(id) && st === 'pending')) { cell.remove(); cells.delete(id); }
        }
        // open while something is held, while a card you just handled is still showing, or when you asked for the earlier ones
        const open = list.some(d => d.status === 'pending') || earlier || cells.size > 0;
        heldHead.style.display = draftHost.style.display = open ? '' : 'none';
        heldNone.style.display = open ? 'none' : '';
        const order = [];
        for (const d of list) {
          const id = String(d.id);
          let cell = cells.get(id);
          if (!cell) {
            const card = renderCard({ kind: 'discord_draft', card_id: `draft${id}`, data: { ...d, draft_id: d.draft_id ?? d.id } }, { conn });
            cell = h('div.draftcell', h('div.hint', `${fmtDateTime(d.created)}${d.source === 'agent' ? ' · asked for by you' : ''}${d.status !== 'pending' && d.note ? ` · ${d.note}` : ''}`), card);
            cells.set(id, cell);
          }
          order.push(cell);
        }
        for (const cell of cells.values()) if (!order.includes(cell)) order.unshift(cell);   // just-handled cards stay on top
        const current = [...draftHost.children].filter(c => c.classList.contains('draftcell'));
        if (current.length !== order.length || current.some((c, i) => c !== order[i])) {
          clear(draftHost).append(...order);
        }
        if (!order.length) clear(draftHost).append(h('div.dim', draftFilter.value === 'pending' ? 'Nothing is held for you.' : 'Nothing here.'));
      } catch (e) {
        draftCount.textContent = '';
        cells.clear();
        heldHead.style.display = draftHost.style.display = '';
        heldNone.style.display = 'none';
        clear(draftHost).append(h('div.unavailable', errText(e, 'Held replies')));
      }
    }
    draftFilter.addEventListener('change', () => loadDrafts(true));
    const draftsBox = h('fieldset', { dataset: { sec: 'drafts' } }, h('legend', 'Held for you'), heldNone, heldHead, draftHost);

    // ======================================================== log
    const logBody = h('tbody');
    async function loadLog() {
      try {
        const r = await conn.request('persona.log', { limit: 60 });
        const rows = (r && r.log) || [];
        await loadVoices(conn, rows.some(x => x.profile && !hasVoice(x.profile)));     // a profile made since: look again
        clear(logBody);
        if (!rows.length) logBody.append(h('tr', h('td', { colspan: 6, class: 'dim' }, 'Nothing yet.')));
        for (const x of rows) {
          const [b, i, cls] = ACTION_BADGE[x.action] || ['log', x.action || '?', 'off'];
          const msgs = (x.messages || []).join(' / ');
          // which voice wrote it, as the core recorded it then; a row from before that, or with no reply written, shows nothing
          const voice = voiceText(x.profile, x.detail);
          logBody.append(h('tr',
            h('td', { style: { whiteSpace: 'nowrap' } }, fmtDateTime(x.ts)),
            h('td', badge(b, i, cls)),
            h('td', x.friend || ''),
            h('td', { dataset: { cell: 'voice' }, title: voice ? `The voice that wrote this reply: ${voice}.` : '' }, voice),
            h('td', { title: x.incoming ? `They said: ${x.incoming}` : '' }, msgs ? h('span.text-hi', msgs) : h('span.dim', x.incoming ? `“${String(x.incoming).slice(0, 80)}”` : '')),
            h('td.dim', String(x.reason || '').slice(0, 140))));
        }
      } catch (e) {
        clear(logBody).append(h('tr', h('td', { colspan: 6, class: 'unavailable' }, errText(e, 'Log'))));
      }
    }
    const logBox = h('fieldset', { dataset: { sec: 'log' } }, h('legend', 'Recent activity'),
      h('div.row', { style: { marginBottom: '6px' } }, h('button.small', { onclick: loadLog }, 'Refresh')),
      h('div.gridwrap', { style: { maxHeight: '240px' } }, h('table.grid',
        h('thead', h('tr', h('th', 'When'), h('th', 'What'), h('th', 'Friend'),
          h('th', { title: 'The voice that wrote the reply, as recorded when it was written. Older rows have none.' }, 'Voice'),
          h('th', 'Messages'), h('th', 'Why'))), logBody)));

    // ======================================================== layout + live updates
    conn.on('persona.progress', e => { if (e.stage === 'result') loadStatus(); });
    page.append(statusBox, peopleBox, voiceBox, draftsBox, logBox);

    // the voice box follows what is chosen in the Voices tab, and a changed setting
    let voiceTimer = null;
    store.watch('settings', () => {
      if (!active()) return;
      clearTimeout(voiceTimer);
      voiceTimer = setTimeout(() => loadProfiles(), 250);
    });

    let refreshTimer = null;
    const refreshSoon = () => {
      if (!active()) return;
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(() => { loadStatus(); loadDrafts(); loadLog(); }, 300);
    };
    conn.on('persona.draft', refreshSoon);
    conn.on('persona.sent', refreshSoon);
    conn.on('persona.paused', () => { if (active()) loadStatus(); });
    conn.on('card', d => {
      if (d.kind !== 'discord_draft' && d.kind !== 'discord_autoreply') return;
      if (d.kind === 'discord_draft' && !(d.data && d.data.regenerated)) ctx.setTabAlert('persona', true);
      refreshSoon();
    });
    conn.on('hello', () => { if (active()) this._onShow(); });

    this._onShow = () => { loadStatus(); loadBridge(); loadBuilds(); loadProfiles(); loadSends(); loadGroups(); loadDrafts(); loadLog(); };
  },

  show() { if (this._onShow) this._onShow(); },
};
