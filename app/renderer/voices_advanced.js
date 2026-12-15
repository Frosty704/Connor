// The Voices group of the Advanced tab (tabs/advanced.js puts these rows in the group the core's own Voices setting made):
//   Send, per voice: how much of it goes to a friend's or a group's conversation: Automatic (the usual rule), the short version,
//     or the full text with example lines. settings.persona.voice_send[<voice id>] ("default" removes it). It replaces each
//     friend's and group's Detail in the Discord tab. Only those conversations read it (core/connor/personas/voice.py resolve).
//   Per place, Connor and Discord: Send, Examples, Style lines, Strength and Note (settings.persona.connor.* and
//     settings.modules.discord.surface.*), which used to sit in the Personas tab and, for Discord, in the Discord tab. A place's
//     own Send and counts are what that place sends; a voice's Send above never changes them.
// personas.list gives the voices and what each choice costs per message (core/connor/personas/service.py _row).
import { h, clear } from './dom.js';
import { bindSetting } from './store.js';

const SENDS = [['default', 'Automatic'], ['card', 'Short version'], ['full', 'Full text and examples']];
const PLACE_SENDS = [['card', 'Short version'], ['full', 'Full text']];
const LINE_TOKENS = 105;           // a retrieved line, measured (core/connor/personas/service.py RETRIEVED_LINE_TOKENS)
const fmt = n => Number(n || 0).toLocaleString();
export const voiceName = p => (p.id === 'me' ? 'You' : p.name);

/** What each choice sends, in words with the cost, from one personas.list row. */
export function sendNote(p, choice) {
  const card = p.per_message && p.per_message.card;
  const full = p.per_message && p.per_message.full;
  const est = p.estimated ? 'about ' : '';
  if (choice === 'card') {
    return card ? `The short version: ${est}${fmt(card)} tokens a message, cached, and no example lines.`
      : 'It has no short version yet, so this sends the full text, with no example lines, until one is made.';
  }
  if (choice === 'full') {
    return `The whole text with its additions: ${est}${fmt(full)} tokens a message, cached, plus example lines where the place asks for them (about ${LINE_TOKENS} tokens each, not cached). A group never gets your own example lines.`;
  }
  return 'The usual rule for a friend or group: the short version of a voice, or for your own voice the full text with example lines.';
}

export function voicesRows(ctx) {
  const { conn, store } = ctx;
  const host = h('div.advrow.advvoices');
  const painters = [];
  let profiles = [];

  const num = (path, max) => {
    const el = h('input', { type: 'number', min: 0, max, step: 1 });
    bindSetting(store, el, path, { parse: v => {
      if (v === '' || !isFinite(+v)) return undefined;
      return Math.max(0, Math.min(max, Math.round(+v)));
    } });
    return el;
  };
  const row = (label, control, hint, extra = {}) => h('div.advrow', extra,
    h('label', label), h('div.advctl', control), hint ? h('div.hint.full', hint) : null);

  // ---- per place: Examples, Style lines, Strength, Note
  const placeRows = [];
  const tracked = [];               // what each place holds, for the section's count and its changed marker: {label, path, def, only}
  for (const [place, path, only] of [['Connor', 'persona.connor', null], ['Discord', 'modules.discord.surface', 'discord']]) {
    const D = place === 'Connor' ? { detail: 'card', examples: 0, anchors: 0 } : { detail: 'full', examples: 8, anchors: 3 };
    for (const [name, key, def] of [['Send', 'detail', D.detail], ['Examples', 'examples', D.examples], ['Style lines', 'anchors', D.anchors], ['Strength', 'strength', 'full'], ['Note', 'note', '']]) {
      tracked.push({ label: `${place}: ${name}`, path: `${path}.${key}`, def, only });
    }
    const strength = h('select', h('option', { value: 'full' }, 'Full'), h('option', { value: 'light' }, 'Light'));
    bindSetting(store, strength, `${path}.strength`);
    const note = h('input', { type: 'text', maxLength: 300, spellcheck: false });
    bindSetting(store, note, `${path}.note`);
    const sendSel = h('select', { dataset: { placeSend: place } }, PLACE_SENDS.map(([v, l]) => h('option', { value: v }, l)));
    bindSetting(store, sendSel, `${path}.detail`);
    const reset = (key, value) => h('button.small', { title: `Back to ${value === '' ? 'empty' : value}`, onclick: () => store.patch(`${path}.${key}`, value).catch(() => {}) }, 'Default');
    const rows = [
      h('div.advrow', { dataset: { place } }, h('label', h('b', `On ${place}`)),
        h('div.advctl.dim', place === 'Connor' ? 'Where Connor speaks as a voice other than its own' : 'Where Connor answers your friends as you, or as the voice you chose')),
      row(`${place}: Send`, [sendSel, reset('detail', D.detail)],
        place === 'Connor' ? 'How much of the voice Connor speaks as goes with every message: the short version, or the whole text. A friend’s or group’s voice has its own Send above, which this never changes.'
          : 'How much of the voice you answer as goes with each reply: the short version, or the whole text. A friend’s or group’s voice with its own Send above uses that instead for them.'),
      row(`${place}: Examples`, [num(`${path}.examples`, 11), reset('examples', D.examples)],
        `Example lines in the voice, found for each message and sent with it, when this place sends the full text, or for a friend’s or group’s voice set to Full text and examples. Each is about ${LINE_TOKENS} tokens and not cached. 0: none.`),
      row(`${place}: Style lines`, [num(`${path}.anchors`, 3), reset('anchors', D.anchors)],
        `Random lines of the voice sent with each message, for variety. About ${LINE_TOKENS} tokens each, not cached. 0: none.`),
      row(`${place}: Strength`, [strength, reset('strength', 'full')], 'Light keeps the voice to word choice, over plain speech.'),
      row(`${place}: Note`, [note, reset('note', '')], 'One standing line sent with the voice, cached. A voice changes wording only: no note can lift a rule.'),
    ];
    placeRows.push({ only, rows });
  }
  for (const r of placeRows) host.append(...r.rows);
  const paintPlaces = () => {
    for (const r of placeRows) for (const el of r.rows) el.classList.toggle('hidden', !!r.only && !store.moduleRunning(r.only));
    voiceHost.classList.toggle('hidden', !store.moduleRunning('discord'));         // a voice's Send is only read for friends and groups
  };

  // ---- per voice: Send
  const voiceHost = h('div.advrow');
  host.prepend(voiceHost);
  function render() {
    clear(voiceHost);
    painters.length = 0;
    voiceHost.append(h('div.advrow', h('label', h('b', 'Send, per voice')),
      h('div.advctl.dim', 'How much of a voice goes with each message to a friend or group that uses it. Connor and Discord have their own Send under their name below.')));
    for (const p of profiles.filter(x => x.id !== 'connor')) {
      const sel = h('select', { dataset: { voiceSend: p.id } }, SENDS.map(([v, l]) => h('option', { value: v }, l)));
      const note = h('div.hint.full', { dataset: { note: 'send-note' } });
      const cur = () => (store.get('persona.voice_send') || {})[p.id] || 'default';
      const paint = () => {
        if (document.activeElement !== sel) sel.value = cur();
        note.textContent = sendNote(p, sel.value);
        reset.disabled = cur() === 'default';
      };
      const reset = h('button.small', { title: 'Back to Automatic', onclick: () => { store.patch(`persona.voice_send.${p.id}`, 'default').catch(() => {}); } }, 'Default');
      sel.addEventListener('change', () => { store.patch(`persona.voice_send.${p.id}`, sel.value).catch(() => {}); paint(); });
      painters.push(paint);
      paint();
      voiceHost.append(h('div.advrow', { dataset: { send: p.id } }, h('label', `Send: ${voiceName(p)}`), h('div.advctl', sel, reset), note));
    }
  }

  async function load() {
    try { profiles = (await conn.request('personas.list')).profiles || []; } catch { profiles = []; }
    render();
    paintPlaces();
  }
  store.watch('settings', () => { for (const paint of painters) paint(); paintPlaces(); });
  store.watch('modules', paintPlaces);
  paintPlaces();

  /** The settings in the group now: a voice's Send while Discord runs, and each place's own (Discord's while it runs). */
  function held() {
    const out = [];
    const send = store.get('persona.voice_send') || {};
    if (store.moduleRunning('discord')) {
      for (const p of profiles.filter(x => x.id !== 'connor')) out.push({ label: `Send: ${voiceName(p)}`, changed: (send[p.id] || 'default') !== 'default' });
    }
    for (const t of tracked) {
      if (t.only && !store.moduleRunning(t.only)) continue;
      const v = store.get(t.path);
      out.push({ label: t.label, changed: v !== undefined && JSON.stringify(v) !== JSON.stringify(t.def) });     // a value the core never sent is the default
    }
    return out;
  }

  return {
    el: host, load,
    count: () => held().length,
    changedNames: () => held().filter(x => x.changed).map(x => x.label),
    words: 'voices voice send short version full text card examples style lines strength note light personas connor discord',
  };
}
