// Voices tab (id "personas", it was the Personas tab): who Connor sounds like, and the voices themselves (core/connor/personas).
// Top: who Connor speaks as (settings.persona.connor.profile) and, as a line, who answers on Discord (it is chosen in the Discord
// tab). Then the list of voices, and the selected one: its name, one text box for how it talks (the master and its additions
// as one text), its spoken voice, Try a message, and, while the Discord module runs, on You "Teach it how I text" and on every
// other voice but Connor "Teach it from messages" (voices_teach.js). The short version (card) is made by itself
// after an edit; Card, Examples, Additions, How they talk, Check and the lint flags are in a closed Details section. Send short
// or full, and the counts per place, are in the Advanced tab (voices_advanced.js).
// Commands: personas.list, .get, .save {id?, name?, text?, tts?, ...}, .delete, .compile, .check, .try, .import, .preview
// Events: personas.progress {id, stage, pct, text}; the Teach box listens to persona.progress {..., profile?}.
// The tab itself is core.
import { h, append, clear, fmtDateTime } from '../dom.js';
import { bindSetting } from '../store.js';
import { isUnavailable } from '../ws.js';
import { loadProviders } from '../model_picker.js';
import { teachBox } from './voices_teach.js';

const TABS = [['card', 'Card'], ['examples', 'Examples'], ['additions', 'Additions'], ['how', 'How they talk']];
const IMPORT_FILTERS = [
  { name: 'Character cards and text', extensions: ['json', 'png', 'txt', 'md'] },
  { name: 'All files', extensions: ['*'] },
];
const STATES = {
  ready: ['Ready', ''], updating: ['Updating', 'warn'], needs_text: ['Needs text', 'off'], out_of_date: ['Out of date', 'warn'],
};
const STATE_TITLE = {
  ready: 'Its short version is made and matches its text.',
  updating: 'Its short version is being made from the text.',
  needs_text: 'Nothing is written for this voice yet, so nothing shapes how Connor sounds.',
  out_of_date: 'The short version is older than the text, and nothing is making a new one. The old one keeps serving. Details has Update.',
};
const ENGINE_LABEL = { azure: 'Azure', elevenlabs: 'ElevenLabs', kokoro: 'Kokoro (on this PC)', sapi: 'Windows voices',
  pocket: 'Pocket (on this PC)', gptsovits: 'GPT-SoVITS (on this PC, GPU)' };
const SAVE_AFTER_MS = 2000;            // the text is saved, and its short version made, this long after typing stops
const TRY_MAX = 300;
// What a short version costs is worked out from the voice's own size and the Fast model's list price (usage.summary's prices, found
// the way core/connor/usage.py _price and the Discord tab's listPrice find them), never as a fixed figure.
const SHORT_MASTER = 400;            // at or under this many tokens a text is its own short version: no call (core compiler.SHORT_MASTER)
const UPDATE_PROMPT_TOKENS = 350;    // the fixed instructions of an update (core/connor/personas/compiler.py COMPILE_PROMPT)
const CARD_OUT_TOKENS = 250;         // a short version is at most 130 words; used while a voice has none
const PRICED = ['anthropic', 'deepseek'];   // the providers Connor has list prices for; the core sends its own list
export const NEW_COST = 'Making its short version is one call to your Fast model, priced by the size of the text: the voice shows the figure once it exists. A text of about 400 tokens or less is its own short version and costs nothing.';
const CARD_COST = 'One call to your Fast model, priced by the size of the voice’s text: the line under the text says how much.';
const moneyOf = v => (v >= 1 ? `$${v.toFixed(2)}` : v >= 0.01 ? `$${v.toFixed(3)}` : v >= 0.0001 ? `$${v.toFixed(4)}` : v > 0 ? 'under $0.0001' : '$0');

/** The list price of a model from usage.summary's prices: the longest key the model id starts with, else the mid price. */
function listPrice(prices, model) {
  const keys = Object.keys(prices || {}).filter(k => !k.endsWith('@long')).sort((a, b) => b.length - a.length);
  return (prices || {})[keys.find(k => String(model || '').startsWith(k)) || 'claude-sonnet-5-5'] || null;
}

/** What one call to the Fast model costs for `input` tokens in and about `output` out, as the end of a sentence: a figure for a
 *  provider Connor has prices for, otherwise why there is none. `fast` is { provider, model }; `known` is { usage, providers }. */
export function callCost(fast, known, input, output, what = 'this voice') {
  const model = String(fast.model || '');
  const provider = fast.provider || (model.startsWith('claude-') ? 'anthropic' : model.startsWith('deepseek') ? 'deepseek' : '');
  const row = ((known && known.providers) || []).find(p => p.id === provider);
  const label = (row && row.label) || provider || 'your provider';
  if (row && row.url_editable) return `a server on this PC bills nothing per token (${label})`;
  const usage = known && known.usage;
  if (!usage) return 'Connor couldn’t read the price just now';
  if (!(Array.isArray(usage.priced_providers) ? usage.priced_providers : PRICED).includes(provider)) {
    return `Connor has no prices for ${label}, so its own console shows what it costs`;
  }
  const p = listPrice(usage.prices, model);
  if (!p) return 'Connor couldn’t read the price just now';
  return `about ${moneyOf((input * p.input + output * p.output) / 1e6)} for ${what} (${fmt(input)} tokens in and about ${fmt(output)} out, at ${model} list price)`;
}

const fmt = n => Number(n || 0).toLocaleString();
const about = (n, est) => `${est ? 'about ' : ''}${fmt(n)}`;
const errText = (e, what) => (isUnavailable(e) ? `${what} unavailable (core not connected).` : (e && e.message) || String(e));
const engineLabel = id => ENGINE_LABEL[id] || (id ? id[0].toUpperCase() + id.slice(1) : id);
/** What the voice list and the top lines call a voice: yours is "You". */
export const voiceLabel = p => (p.id === 'me' ? 'You' : p.name);

/** The core's "friend X" / "group Y" / "Connor" / "Discord", as the names the rest of the app shows. */
function usedByText(list) {
  return (list || []).map(u => {
    if (u.startsWith('friend ')) return u.slice(7);
    if (u.startsWith('group ')) return `${u.slice(6)} (group)`;
    return u;
  }).join(', ');
}

/** The TTS engines the core knows (settings.tts.provider), so a new one shows here as it does in the Voice tab. */
function enginesOf(schema) {
  try {
    const ref = ((schema.properties || {}).tts || {}).$ref;
    const def = (schema.$defs || {})[ref.split('/').pop()];
    const list = def.properties.provider.enum;
    if (Array.isArray(list) && list.length) return list;
  } catch { /* the demo's schema holds only the Advanced settings */ }
  return ['azure', 'elevenlabs'];
}

export default {
  id: 'personas',
  label: 'Voices',

  mount(page, ctx) {
    const { conn, store, toast } = ctx;
    const bridge = ctx.bridge;
    page.classList.add('page-scroll', 'personas');
    const active = () => page.classList.contains('active');
    let profiles = [];
    let current = null;              // personas.get of the selected voice
    let tab = 'card';
    let dirty = false;               // the text box has edits that aren't saved yet
    let detailsDirty = false;        // so has the box in Details
    let saveTimer = null;
    let saving = null;               // the save in flight
    let known = { usage: null, providers: [] };     // the Fast model's prices and its provider, for the cost lines
    const req = (cmd, data, opts) => conn.request(cmd, data || {}, opts);
    const discordOn = () => store.moduleRunning('discord');
    const nameOf = id => { const p = profiles.find(x => x.id === id); return p ? voiceLabel(p) : id; };

    // ======================================================== top: who speaks where
    const connorSel = h('select', { dataset: { sel: 'connor-profile' } });
    const applyConnor = bindSetting(store, connorSel, 'persona.connor.profile', { onApply: () => paintTop() });
    const connorCost = h('div.pcost', { dataset: { note: 'voice-cost' } });
    const connorWarn = h('div.hint.edited');
    const connorHint = h('div.hint');
    const discordName = h('b', { dataset: { note: 'discord-voice' } });
    const discordLine = h('div.row.wrap', { dataset: { line: 'discord-answers' }, style: { marginTop: '6px' } },
      h('span', 'On Discord, Connor answers as'), discordName,
      h('button.small', { onclick: () => ctx.switchTab('persona'), title: 'It is chosen in the Discord tab, under “On Discord, Connor answers as”.' }, 'Change in the Discord tab'));
    const topBox = h('fieldset', { dataset: { sec: 'speaks' } }, h('legend', 'Who speaks'),
      h('div.row.wrap', h('b', 'Connor speaks as'), connorSel), connorHint, connorCost, connorWarn, discordLine);

    function paintTop() {
      const pid = store.get('persona.connor.profile');
      connorHint.textContent = pid && pid !== 'connor' ? 'A voice other than Connor’s own says its own name here. The wake word and labels stay Connor’s.' : '';
      discordLine.classList.toggle('hidden', !discordOn());
      discordName.textContent = nameOf(store.get('modules.discord.surface.profile') || 'me');
    }
    function fillTop(c) {
      append(clear(connorSel), [profiles.map(p => h('option', { value: p.id }, voiceLabel(p)))]);
      applyConnor();
      paintTop();
      if (!c) { clear(connorCost); connorWarn.textContent = ''; return; }
      const row = profiles.find(p => p.id === c.profile);
      clear(connorCost).append(`Adds ${about(c.cached, c.estimated)} tokens to every message, cached`, c.uncached ? `, plus about ${fmt(c.uncached)} not cached` : '', '.');
      connorWarn.textContent = c.fell_back ? 'No short version yet, so this sends the full text.'
        : row && row.state === 'out_of_date' ? 'Its short version is out of date. It keeps serving until a new one is made.' : '';
    }
    // the Discord module reports it is running (or stops) after the tab was opened: the box on a voice, the Discord line and
    // Try on Discord follow it at once, not at the next voice picked
    store.watch('modules', () => { paintTop(); paintButtons(); if (discordOn() && current) teach.refresh(); });

    // ======================================================== the list
    const listBody = h('tbody');
    // mousedown is stopped so the click doesn't move focus out of the text box: its blur saves the text, which starts an
    // update of a voice about to be deleted.
    const delBtn = h('button.small.danger', { onclick: remove, onmousedown: e => e.preventDefault() }, 'Delete');
    const newName = h('input', { type: 'text', style: { width: '170px' }, dataset: { field: 'new-name' } });
    const newText = h('textarea.profile-md', { rows: 6, spellcheck: false, dataset: { field: 'new-text' } });
    const textPanel = h('div.hidden', { dataset: { panel: 'new-text' }, style: { marginTop: '8px' } },
      h('div.row', h('span', 'Name:'), newName),
      h('div', { style: { margin: '4px 0' } }, 'Paste or write how it talks:'), newText,
      h('div.row', { style: { marginTop: '4px' } }, h('button.default', { onclick: createFromText }, 'Create'),
        h('button', { onclick: () => togglePanel(null) }, 'Cancel'), h('span.dim', NEW_COST)));
    const importPath = h('input', { type: 'text', spellcheck: false, style: { flex: '1' }, dataset: { field: 'new-file' } });
    const importNote = h('div.hint');
    const pickFile = async () => {
      const p = await bridge.openFile(IMPORT_FILTERS, { title: 'Choose a character card or a text file' });
      if (p) importPath.value = p;
    };
    const filePanel = h('div.hidden', { dataset: { panel: 'new-file' }, style: { marginTop: '8px' } },
      h('div.row', h('span', 'File:'), importPath, bridge && bridge.openFile && h('button.small', { onclick: pickFile }, 'Choose…')),
      h('div.row', { style: { marginTop: '4px' } }, h('button.default', { onclick: createFromFile }, 'Import'),
        h('button', { onclick: () => togglePanel(null) }, 'Cancel'), h('span.dim', `A character card (.json or .png) or a text or Markdown file. ${NEW_COST}`)),
      importNote);
    function togglePanel(which) {
      textPanel.classList.toggle('hidden', which !== 'text');
      filePanel.classList.toggle('hidden', which !== 'file');
      if (which === 'text') newName.focus();
      if (which === 'file') importPath.focus();
    }
    const listBox = h('fieldset', { dataset: { sec: 'profiles' } }, h('legend', 'Voices'),
      h('div.gridwrap', { style: { maxHeight: '190px' } }, h('table.grid',
        h('thead', h('tr', h('th', 'Name'), h('th', { title: 'Where this voice speaks: Connor, the Discord surface, and the friends and groups that have it chosen in the Discord tab' }, 'Used by'),
          h('th', 'State'))), listBody)),
      h('div.row.wrap', { style: { marginTop: '6px' } },
        h('button.small', { dataset: { act: 'new-text' }, onclick: () => togglePanel(textPanel.classList.contains('hidden') ? 'text' : null) }, 'New from text…'),
        h('button.small', { dataset: { act: 'new-file' }, onclick: () => togglePanel(filePanel.classList.contains('hidden') ? 'file' : null) }, 'New from file…'),
        h('span.grow'), delBtn),
      textPanel, filePanel);

    const stateBadge = p => {
      const [label, cls] = STATES[p.state] || STATES.ready;
      return h(`span.badge${cls ? '.' + cls : ''}`, { title: STATE_TITLE[p.state] || '' }, h('b', 'voice'), h('i', label));
    };

    function renderList() {
      clear(listBody);
      for (const p of profiles) {
        const on = current && current.id === p.id;
        listBody.append(h(`tr${on ? '.selected' : ''}`, { dataset: { voice: p.id }, onclick: () => select(p.id), style: { cursor: 'pointer' } },
          h('td', voiceLabel(p)),
          h('td', { dataset: { cell: 'used-by' } }, p.used_by.length ? usedByText(p.used_by) : h('span.dim', '-')),
          h('td', { dataset: { cell: 'state' } }, stateBadge(p))));
      }
    }

    async function load(keepTab = true) {
      try {
        const r = await req('personas.list');
        profiles = r.profiles || [];
        fillTop((r.surfaces || {}).connor);
        renderList();
        if (!current) await select(store.get('persona.connor.profile') || 'connor');   // what Connor speaks with
        else if (keepTab && !dirty && !detailsDirty) await select(current.id, true);
        else paintButtons();
        req('personas.preview', { surface: 'connor' }).then(c => fillTop(c)).catch(() => {});
      } catch (e) {
        clear(listBody).append(h('tr', h('td', { colspan: 3, class: 'unavailable' }, errText(e, 'Voices'))));
      }
    }

    async function createFromText() {
      const name = newName.value.trim();
      const body = newText.value.trim();
      if (!name) { newName.focus(); return; }
      if (!body) { newText.focus(); return; }
      try {
        const r = await req('personas.save', { name, master: body }, { timeout: 30000 });
        newName.value = newText.value = '';
        togglePanel(null);
        await flush();
        current = null;
        await select(r.id);
        load();
      } catch (e) { toast(errText(e, 'New voice'), 'err'); }
    }

    async function createFromFile() {
      const path = importPath.value.trim();
      if (!path) { importPath.focus(); return; }
      try {
        const r = await req('personas.import', { path }, { timeout: 60000 });
        importPath.value = '';
        const notes = [];
        if ((r.dropped || []).length) notes.push(`Left out, because they would replace Connor’s own rules: ${r.dropped.join(', ')}.`);
        if ((r.ignored || []).length) notes.push(`Not used: ${r.ignored.join(', ')}.`);
        importNote.textContent = notes.join(' ');
        await flush();
        current = null;
        await select(r.id);
        load();
      } catch (e) { toast(errText(e, 'Import'), 'err'); }
    }

    async function remove() {
      if (!current || current.builtin) return;
      clearTimeout(saveTimer);                         // no save of the text while this is being decided
      if (saving) await saving;
      if (!confirm(`Delete ${current.name}?\n\nIt moves to data/persona/trash.`)) {
        if (dirty) saveTimer = setTimeout(saveText, SAVE_AFTER_MS);       // kept: what was typed still saves
        return;
      }
      const was = [dirty, detailsDirty];
      dirty = detailsDirty = false;                    // what was typed goes with the voice, and nothing saves it first
      clearTimeout(saveTimer);
      try {
        await req('personas.delete', { id: current.id });
        current = null;
        load(false);
      } catch (e) {
        [dirty, detailsDirty] = was;                   // refused (in use): the voice stays, and so do the edits
        toast(errText(e, 'Delete'), 'warn');
      }
    }

    // ======================================================== the selected voice
    const nameIn = h('input', { type: 'text', style: { width: '200px' }, dataset: { field: 'name' } });
    const text = h('textarea.profile-md', { rows: 12, spellcheck: false, dataset: { field: 'text' },
      oninput: () => { dirty = true; paintState(); clearTimeout(saveTimer); saveTimer = setTimeout(saveText, SAVE_AFTER_MS); },
      onblur: () => saveText() });
    const stateLine = h('div.pstate', { dataset: { note: 'voice-state' } });
    const cardAsk = h('div.row.hidden', { dataset: { note: 'card-edited' }, style: { marginTop: '4px' } },
      h('span.edited', 'Short version edited by you. Update it?'),
      h('button.small', { onclick: () => compile(true), title: `It replaces yours, which is kept in backups. ${CARD_COST}` }, 'Update it'));
    const costLine = h('div.hint', { dataset: { note: 'auto-cost' } });
    const provider = h('select', { dataset: { field: 'provider' } }, h('option', { value: '' }, 'Same as the Voice tab'));
    const azureVoice = h('select', { style: { maxWidth: '230px' } }, h('option', { value: '' }, 'Same as the Voice tab'));
    const azureStyle = h('input', { type: 'text', style: { width: '90px' } });
    const rate = h('input', { type: 'text', style: { width: '56px' } });
    const pitch = h('input', { type: 'text', style: { width: '56px' } });
    const elevenId = h('input', { type: 'text', spellcheck: false, style: { width: '180px' } });
    const kokoroSel = h('select', { style: { maxWidth: '230px' }, dataset: { field: 'kokoro-voice' } }, h('option', { value: '' }, 'Same as the Voice tab'));
    const sapiSel = h('select', { style: { maxWidth: '230px' }, dataset: { field: 'sapi-voice' } }, h('option', { value: '' }, 'Same as the Voice tab'));
    const pocketSel = h('select', { style: { maxWidth: '230px' }, dataset: { field: 'pocket-voice' } }, h('option', { value: '' }, 'Same as the Voice tab'));
    const gsvSel = h('select', { style: { maxWidth: '230px' }, dataset: { field: 'gptsovits-voice' } }, h('option', { value: '' }, 'Same as the Voice tab'));
    const engineNote = h('span.dim', { dataset: { note: 'engine-voices' } });
    const azureBits = h('span.row', azureVoice, h('span', 'Style:'), azureStyle);
    const kokoroBits = h('span.row', kokoroSel);
    const sapiBits = h('span.row', sapiSel);
    // Pocket: its voice. GPT-SoVITS: its voice, and In VR, the Pocket voice that speaks while SteamVR is connected and GPT-SoVITS is turned off for VR
    const pocketLabel = h('span', { dataset: { note: 'in-vr-label' }, title: 'The Pocket voice that speaks while SteamVR is connected, when GPT-SoVITS is turned off for VR in the Voice tab' }, 'In VR:');
    const pocketBits = h('span.row', pocketLabel, pocketSel);
    const gsvBits = h('span.row', gsvSel);
    const rateBits = h('span.row', h('span', 'Rate:'), rate);            // Azure, Kokoro and the Windows voices take a rate; Pocket, GPT-SoVITS and ElevenLabs don't
    const pitchBits = h('span.row', h('span', 'Pitch:'), pitch);
    const elevenBits = h('span.row', h('span', 'Voice id:'), elevenId);
    const speech = h('div.row.wrap', { dataset: { sec: 'speech' }, style: { marginTop: '8px' } }, h('b', 'Its spoken voice:'), provider,
      azureBits, kokoroBits, sapiBits, gsvBits, pocketBits, rateBits, pitchBits, elevenBits, engineNote);
    const tryIn = h('input', { type: 'text', maxLength: TRY_MAX, style: { flex: '1' }, onkeydown: e => { if (e.key === 'Enter') sample('connor'); } });
    const tryConnor = h('button.small', { onclick: () => sample('connor') }, 'Try on Connor');
    const tryDiscord = h('button.small', { onclick: () => sample('discord') }, 'Try on Discord');
    const tryOut = h('div.ptry');
    const tryRow = h('div.row', { style: { marginTop: '8px' } }, h('b', 'Try a message:'), tryIn, tryConnor, tryDiscord);
    const tryCost = h('div.hint', 'A try is one call to your Fast model. Nothing is sent, spoken or kept.');

    // ---- Details (closed): Card, Examples, Additions, How they talk, Check, the lint flags
    const ptabs = h('div.ptabs');
    const tabBtns = Object.fromEntries(TABS.map(([id, label]) => [id, h('button.small', { dataset: { ptab: id }, onclick: () => setTab(id) }, label)]));
    ptabs.append(...Object.values(tabBtns));
    const area = () => h('textarea.profile-md', { rows: 9, spellcheck: false, oninput: () => { detailsDirty = true; paintButtons(); } });
    const ed = { card: area(), additions: area(), how: area() };
    const examplesBody = h('tbody');
    const examplesBox = h('div.gridwrap', { style: { maxHeight: '240px' } }, h('table.grid',
      h('thead', h('tr', h('th', 'Said to it'), h('th', 'Line'), h('th', ''))), examplesBody));
    const friendSel = h('select', { onchange: () => { if (current) ed.how.value = (current.friends || {})[friendSel.value] || ''; } });
    const howBar = h('div.row', { style: { marginBottom: '4px' } }, h('span', 'Friend:'), friendSel);
    const panes = { card: ed.card, additions: ed.additions, examples: examplesBox, how: h('div', howBar, ed.how) };
    const paneHost = h('div.ppane', Object.values(panes));
    const saveBtn = h('button.default', { disabled: true, onclick: saveDetails }, 'Save');
    const revertBtn = h('button', { disabled: true, onclick: () => { detailsDirty = false; fillEditors(); paintButtons(); } }, 'Revert');
    const updateBtn = h('button', { dataset: { act: 'update' }, title: CARD_COST, onclick: () => compile(false) }, 'Update the short version');
    const checkBtn = h('button', { dataset: { act: 'check' }, title: CARD_COST, onclick: check }, 'Check');
    const detailsCost = h('div.hint', { dataset: { note: 'details-cost' } });
    const flags = h('div.pflags');
    const progMeter = h('div.meter', { style: { flex: '1' } }, h('div', { style: { width: '0%' } }));
    const progText = h('span.dim');
    const progRow = h('div.row.hidden', { style: { margin: '6px 0' } }, progMeter, progText);
    const statsPre = h('pre.profile-stats');
    const statsBox = h('details', { style: { marginTop: '6px' } }, h('summary', 'Measured habits'), statsPre);
    const details = h('details', { dataset: { sec: 'voice-details' }, style: { marginTop: '10px' } }, h('summary', 'Details'),
      h('div', { style: { marginTop: '6px' } }, ptabs, paneHost,
        h('div.row.wrap', { style: { marginTop: '6px' } }, h('span.grow'), updateBtn, checkBtn, revertBtn, saveBtn),
        detailsCost,
        progRow, flags, statsBox));

    // Teach it how I text (You) / Teach it from messages (every other voice but Connor). A build of a voice reloads that voice's text.
    const smartModel = () => ({ provider: store.get('llm.smart_provider') || '', model: store.get('llm.smart_model') || '' });
    const infoOf = m => {
      const provider = m.provider || (m.model.startsWith('claude-') ? 'anthropic' : m.model.startsWith('deepseek') ? 'deepseek' : '');
      const row = (known.providers || []).find(p => p.id === provider);
      return { model: m.model, label: (row && row.label) || provider };
    };
    const smartInfo = () => infoOf(smartModel());
    const fastInfo = () => infoOf(fastModel());      // (fastModel is defined below, with the short versions' cost)
    const teach = teachBox(ctx, {
      smart: smartInfo, fast: fastInfo,
      // what a call of this size costs at the list price of the Fast or Smart model (a build's Quick, Normal or Thorough)
      price: (input, output, kind, what) => callCost(kind === 'fast' ? fastModel() : smartModel(), known, input, output, what),
      onBuilt: id => { if (active()) { if (current && current.id === id) select(id, true); load(); } },
    });

    const detailLegend = h('legend', 'Voice');
    const nameRow = h('div.row', { dataset: { row: 'name' }, style: { marginBottom: '6px' } }, h('b', 'Name:'), nameIn);
    const voiceBox = h('fieldset', { dataset: { sec: 'voice' } }, detailLegend, nameRow,
      h('div', { style: { marginBottom: '2px' } }, h('b', 'How this voice talks')), text,
      h('div.row.wrap', { style: { marginTop: '4px' } }, stateLine), cardAsk, costLine,
      speech, tryRow, tryCost, tryOut, details);

    function setTab(id) {
      if (detailsDirty && !confirm('Discard unsaved edits?')) return;
      detailsDirty = false;
      tab = id;
      fillEditors();
      paintTabs();
      paintButtons();
    }

    function paintTabs() {
      for (const [id, btn] of Object.entries(tabBtns)) btn.classList.toggle('on', id === tab);
      for (const [id, el] of Object.entries(panes)) el.classList.toggle('hidden', id !== tab);
    }

    function fillEditors() {
      if (!current) return;
      ed.card.value = current.card || '';
      ed.additions.value = current.additions || '';
      append(clear(friendSel), [Object.keys(current.friends || {}).map(f => h('option', { value: f }, f))]);
      ed.how.value = (current.friends || {})[friendSel.value] || '';
      howBar.classList.toggle('hidden', !Object.keys(current.friends || {}).length);
      clear(examplesBody);
      const rows = current.examples || [];
      if (!rows.length) examplesBody.append(h('tr', h('td', { colspan: 3, class: 'dim' }, 'No examples. Quote lists in a text move here when it is saved.')));
      rows.forEach((r, i) => examplesBody.append(h('tr', h('td.dim', r.context || ''), h('td', r.line),
        h('td.actions', h('button.small.danger', { onclick: () => dropExample(i) }, 'Remove')))));
    }

    function paintState() {
      if (!current) return;
      const c = current;
      const row = profiles.find(p => p.id === c.id) || c;
      clear(stateLine);
      if (dirty) stateLine.append(h('span.dim', 'Not saved yet. It saves a moment after you stop typing.'));
      else if (c.id === 'connor') stateLine.append(h('span.dim', 'Connor’s own voice. It goes into the prompt as written, with no short version.'));
      else {
        const [label, cls] = STATES[row.state] || STATES.ready;
        const made = c.meta && c.meta.card && c.meta.card.compiled ? ` Made ${fmtDateTime(c.meta.card.compiled)}.` : '';
        stateLine.append(h(`span${cls ? '.edited' : '.dim'}`, `${label}. `),
          h('span.dim', row.state === 'ready' && c.has_card ? `Short version: ${about(c.card_tokens, c.estimated)} tokens.${made}`
            : row.state === 'ready' ? 'No short version: the whole text is sent as written.' : STATE_TITLE[row.state] || ''));
      }
      cardAsk.classList.toggle('hidden', !(c.card_edited && c.stale));
      const auto = (store.get('persona') || {}).auto_compile !== false;       // (its one control is in the Advanced tab)
      const each = updateCost(c);
      costLine.textContent = c.id === 'connor' ? 'Connor’s own voice costs what it did before: it is sent as written, and nothing is compiled.'
        : c.id === 'me' && !c.has_card ? `Yours has no short version, and none is made unless you ask in Details. ${each}`
        : auto ? `Its short version is made by itself a few seconds after you stop typing: ${each}`
          : `Automatic updates are off (Advanced, Voices). Use Update the short version in Details: ${each}`;
      detailsCost.textContent = c.id === 'connor' ? ''
        : `Update is one call to your Fast model: ${callCost(fastModel(), known, UPDATE_PROMPT_TOKENS + (c.master_tokens || 0), cardTokens(c))}. Check is one more, and smaller. Save writes what is in the box, and it is never sent anywhere.`;
    }

    const fastModel = () => ({ provider: store.get('llm.fast_provider') || '', model: store.get('llm.fast_model') || '' });
    const cardTokens = c => (c.has_card && c.card_tokens) || CARD_OUT_TOKENS;
    /** What one update of this voice costs, in words, from its text's size and the Fast model's price. A text this short is
     *  its own short version, so no call is made. */
    function updateCost(c) {
      if (c.has_master && (c.master_tokens || 0) <= SHORT_MASTER) return `its text is short enough (about ${fmt(SHORT_MASTER)} tokens or less) to be its own short version, so there is no call and it costs nothing.`;
      return `one call to your Fast model each time, ${callCost(fastModel(), known, UPDATE_PROMPT_TOKENS + (c.master_tokens || 0), cardTokens(c))}.`;
    }
    async function loadPrices() {
      const [providers, usage] = await Promise.all([loadProviders(conn).catch(() => []), req('usage.summary', { days: 30 }).catch(() => null)]);
      known = { usage, providers };
      paintState();
    }

    function paintButtons() {
      if (!current) return;
      const c = current;
      const folder = c.id !== 'connor';
      const detailText = tab !== 'examples';
      saveBtn.disabled = revertBtn.disabled = !detailsDirty || !detailText;
      updateBtn.classList.toggle('hidden', !folder);
      updateBtn.textContent = c.has_card ? 'Update the short version' : 'Make the short version';
      checkBtn.classList.toggle('hidden', !folder);
      checkBtn.disabled = !c.has_card;
      details.classList.toggle('hidden', !folder);
      tryDiscord.classList.toggle('hidden', !discordOn());
      delBtn.disabled = c.builtin;
      statsBox.classList.toggle('hidden', !c.stats);
      statsPre.textContent = c.stats || '';
      clear(flags);
      const lint = c.lint || { master: [], card: [] };
      for (const [what, rows] of [['Text', lint.master], ['Short version', lint.card]]) {
        if (rows.length) {
          flags.append(h('div.pflag', h('b', `${what}, check ${rows.length} line${rows.length === 1 ? '' : 's'}: `),
            rows.slice(0, 4).map(r => h('div', `${r.line}: ${r.text}`))));
        }
      }
      const score = c.meta && c.meta.card && c.meta.card.score;
      if (score !== null && score !== undefined) {
        const lost = (c.meta.card.lost || []).join('; ');
        flags.append(h('div.hint', `Check: ${score} of 10.${lost ? ` Could be missing: ${lost}.` : ''}`));
      }
      teach.box.classList.toggle('hidden', !(c.id !== 'connor' && discordOn()));
      paintState();
    }

    async function select(id, quiet = false) {
      if (!quiet && (dirty || detailsDirty)) {
        if (dirty) await flush();
        if (detailsDirty && !confirm('Discard unsaved edits?')) return;
      }
      try {
        const r = await req('personas.get', { id });
        const changed = !current || current.id !== id;
        current = r;
        if (!quiet || changed) detailsDirty = false;
        if (changed) tab = 'card';
        detailLegend.textContent = `Voice: ${voiceLabel(r)}`;
        nameIn.value = voiceLabel(r);
        nameIn.disabled = !!r.builtin;
        nameRow.classList.toggle('hidden', id === 'connor');
        speech.classList.toggle('hidden', id === 'connor');
        const t = (r.meta && r.meta.tts) || {};
        provider.value = t.provider || '';
        if (t.provider && ![...provider.options].some(o => o.value === t.provider)) provider.append(new Option(engineLabel(t.provider), t.provider));
        provider.value = t.provider || '';
        if (t.azure_voice && ![...azureVoice.options].some(o => o.value === t.azure_voice)) azureVoice.append(new Option(t.azure_voice, t.azure_voice));
        azureVoice.value = t.azure_voice || '';
        azureStyle.value = t.azure_style || '';
        rate.value = t.rate || '';
        pitch.value = t.pitch || '';
        elevenId.value = t.elevenlabs_voice_id || '';
        for (const [sel, id, what] of [[kokoroSel, t.kokoro_voice, 'kokoro'], [sapiSel, t.sapi_voice, 'sapi']]) {
          if (id && ![...sel.options].some(o => o.value === id)) sel.append(new Option(what === 'kokoro' ? id : 'The chosen Windows voice', id));
          sel.value = id || '';
        }
        for (const [sel, id] of [[pocketSel, t.pocket_voice], [gsvSel, t.gptsovits_voice]]) {
          if (id && ![...sel.options].some(o => o.value === id)) sel.append(new Option('A voice that isn’t imported', id));
          sel.value = id || '';
        }
        paintEngine();
        if (!dirty) text.value = r.text || '';
        if (!detailsDirty) fillEditors();
        paintTabs();
        paintButtons();
        renderList();
        teach.setVoice({ id: r.id, name: voiceLabel(r) });
      } catch (e) { toast(errText(e, 'Voice'), 'err'); }
    }

    /** Azure's voice and style show for Azure and for "same as the Voice tab"; the Kokoro and Windows voice pickers for those engines;
     *  Rate for every engine but ElevenLabs; Pitch for Azure; ElevenLabs' id for ElevenLabs. */
    function paintEngine() {
      const p = provider.value;
      azureBits.classList.toggle('hidden', !(p === '' || p === 'azure'));
      kokoroBits.classList.toggle('hidden', p !== 'kokoro');
      sapiBits.classList.toggle('hidden', p !== 'sapi');
      rateBits.classList.toggle('hidden', ['elevenlabs', 'pocket', 'gptsovits'].includes(p));
      pitchBits.classList.toggle('hidden', !(p === '' || p === 'azure'));
      elevenBits.classList.toggle('hidden', p !== 'elevenlabs');
      if (p === 'kokoro' || p === 'sapi') loadEngineVoices(p);
      else engineNote.textContent = '';
      pocketBits.classList.toggle('hidden', !(p === 'pocket' || p === 'gptsovits'));
      pocketLabel.classList.toggle('hidden', p !== 'gptsovits');
      gsvBits.classList.toggle('hidden', p !== 'gptsovits');
      if (p === 'pocket' || p === 'gptsovits') loadPacks();
    }

    async function saveMeta() {
      if (!current || current.id === 'connor') return;
      const data = { id: current.id, tts: { provider: provider.value, azure_voice: azureVoice.value, azure_style: azureStyle.value.trim(),
        rate: rate.value.trim(), pitch: pitch.value.trim(), elevenlabs_voice_id: elevenId.value.trim(),
        kokoro_voice: kokoroSel.value, sapi_voice: sapiSel.value, pocket_voice: pocketSel.value, gptsovits_voice: gsvSel.value } };
      const name = nameIn.value.trim();
      // one name: what it is called is what it says. Only when the name itself was changed: a spoken-voice edit leaves speaks_as alone.
      if (!current.builtin && name && name !== current.name) Object.assign(data, { name, speaks_as: name });
      try { await req('personas.save', data); load(); } catch (e) { toast(errText(e, 'Save'), 'err'); }
    }
    for (const el of [nameIn, provider, azureVoice, azureStyle, rate, pitch, elevenId, kokoroSel, sapiSel, pocketSel, gsvSel]) el.addEventListener('change', saveMeta);
    provider.addEventListener('change', paintEngine);

    /** The text box, saved by itself: the core splits it back into the master and its additions and, unless turned off in
     *  Advanced, makes the short version again. */
    async function saveText() {
      clearTimeout(saveTimer);
      if (!current || !dirty) return;
      if (saving) { await saving; if (!dirty) return; }
      const id = current.id;
      const value = text.value;
      saving = (async () => {
        try {
          const r = await req('personas.save', { id, text: value }, { timeout: 30000 });
          if (current && current.id === id && text.value === value) dirty = false;
          if (r.moved_quotes) toast(`Moved ${r.moved_quotes} quotes to Examples.`, 'info', 'Voices');
          if (r.card_kept) toast('Your hand-edited short version was kept. It is out of date until you update it.', 'warn', 'Voices');
          if (current && current.id === id) await select(id, true);
          load();
        } catch (e) { toast(errText(e, 'Save'), 'err'); }
      })();
      try { await saving; } finally { saving = null; }
    }
    async function flush() { await saveText(); }

    async function saveDetails() {
      if (!current) return;
      await flush();
      const data = { id: current.id };
      if (tab === 'card') data.card = ed.card.value;
      else if (tab === 'additions') data.additions = ed.additions.value;
      else if (tab === 'how') { data.friend = friendSel.value; data.notes = ed.how.value; }
      try {
        const r = await req('personas.save', data, { timeout: 30000 });
        detailsDirty = false;
        if (r.moved_quotes) toast(`Moved ${r.moved_quotes} quotes to Examples.`, 'info', 'Voices');
        await select(current.id, true);
        load();
      } catch (e) { toast(errText(e, 'Save'), 'err'); }
    }

    async function dropExample(i) {
      const rows = (current.examples || []).filter((_, n) => n !== i);
      try { await req('personas.save', { id: current.id, examples: rows }); await select(current.id, true); load(); }
      catch (e) { toast(errText(e, 'Save'), 'err'); }
    }

    function progress(pct, label, err = false) {
      progRow.classList.remove('hidden');
      progMeter.firstChild.style.width = `${Math.round(pct * 100)}%`;
      progMeter.className = 'meter' + (err ? ' err' : '');
      progText.textContent = label || '';
    }

    async function compile(force) {
      if (!current) return undefined;
      await flush();
      updateBtn.disabled = true;
      try {
        const r = await req('personas.compile', { id: current.id, force }, { timeout: 90000 });
        if (r.needs_confirm) {
          updateBtn.disabled = false;
          if (confirm('You edited the short version by hand.\n\nReplace it with a new one? Yours is kept in backups.')) return compile(true);
          return undefined;
        }
        if (r.error) {                       // stays on screen: it says what to do next
          flags.append(h('div.note.err', r.error));
          updateBtn.disabled = false;
          return undefined;
        }
        if (r.backup) toast('Your short version was kept in backups.', 'info', 'Voices');
        await select(current.id, true);
        load();
      } catch (e) { toast(errText(e, 'Update'), 'err'); }
      updateBtn.disabled = false;
      return undefined;
    }

    async function check() {
      if (!current) return;
      checkBtn.disabled = true;
      try { await req('personas.check', { id: current.id }, { timeout: 60000 }); await select(current.id, true); load(); }
      catch (e) { toast(errText(e, 'Check'), 'err'); }
      checkBtn.disabled = false;
    }

    async function sample(surface) {
      const msg = tryIn.value.trim();
      if (!current) return;
      if (!msg) { tryIn.focus(); return; }
      await flush();
      clear(tryOut).append(h('div.dim', 'Thinking…'));
      try {
        const r = await req('personas.try', { surface, id: current.id, text: msg }, { timeout: 60000 });
        append(clear(tryOut), [h('div.dim', surface === 'connor' ? 'On Connor:' : 'On Discord, not sent:'),
          (r.messages || []).length ? r.messages.map(m => h('div', m)) : h('div.dim', r.reason || 'No reply.')]);
      } catch (e) { clear(tryOut).append(h('div.note.err', errText(e, 'Try'))); }
    }

    conn.on('personas.progress', e => {
      if (!current || e.id !== current.id) { if (active()) load(); return; }
      progress(Number(e.pct) || 0, e.text || e.stage, e.stage === 'error');
      if (e.stage === 'done' || e.stage === 'error') {
        if (e.stage === 'done') progRow.classList.add('hidden');
        if (active()) { select(current.id, true); load(); }
      } else if (active()) load();
    });

    let settingsTimer = null;
    store.watch('settings', () => {
      if (!active()) return;
      paintState();                      // the cost line follows Advanced's automatic update at once
      clearTimeout(settingsTimer);
      settingsTimer = setTimeout(() => load(), 250);
    });
    conn.on('hello', () => { if (active()) this._onShow(); });

    // The Kokoro and Windows voices, asked of the core the way the Voice tab asks (voices.list), when the voice uses that engine.
    const engineLists = { kokoro: null, sapi: null };
    function fillEngine(which) {
      const sel = which === 'kokoro' ? kokoroSel : sapiSel;
      const list = engineLists[which] || [];
      const keep = sel.value;
      clear(sel).append(h('option', { value: '' }, 'Same as the Voice tab'));
      if (which === 'kokoro') {
        const groups = new Map();
        for (const v of list) { if (!groups.has(v.language)) groups.set(v.language, []); groups.get(v.language).push(v); }
        sel.append(...[...groups].map(([lang, vs]) => h('optgroup', { label: lang }, vs.map(v => h('option', { value: v.id }, `${v.name} (${v.gender})`)))));
      } else {
        sel.append(...list.map(v => h('option', { value: v.id }, v.name)));
      }
      if (keep && !list.some(v => v.id === keep)) sel.append(new Option(which === 'kokoro' ? keep : 'A voice that is no longer installed', keep));
      sel.value = keep;
    }
    async function loadEngineVoices(which) {
      if (engineLists[which]) { engineNote.textContent = ''; return; }
      try {
        const r = await req('voices.list', { provider: which }, { timeout: 30000 });
        if ((r.voices || []).length) { engineLists[which] = r.voices; fillEngine(which); engineNote.textContent = ''; }
        else engineNote.textContent = r.error || (which === 'kokoro' ? 'Kokoro has no voices yet: install it in the Voice tab.' : 'No Windows voices found.');
      } catch (e) { engineNote.textContent = errText(e, 'Voice list'); }
    }

    // The imported character voices (voicepacks.list), for the Pocket and GPT-SoVITS pickers. A voice that fails its checks is listed and can't be picked.
    let packList = null;
    function fillPacks() {
      const voicesOf = engine => ((packList && packList.voices) || []).filter(v => v.engine === engine);
      const fillSel = (sel, extra, engine) => {
        const keep = sel.value;
        clear(sel).append(h('option', { value: '' }, 'Same as the Voice tab'), ...extra.map(b => h('option', { value: b.id }, b.name)),
          ...voicesOf(engine).map(v => {
            const o = h('option', { value: v.id }, v.problem ? `${v.name} (can’t be used: ${v.problem})` : v.name);
            o.disabled = !!v.problem;
            return o;
          }));
        if (keep && ![...sel.options].some(o => o.value === keep)) sel.append(new Option('A voice that isn’t imported', keep));
        sel.value = keep;
      };
      fillSel(pocketSel, ((packList && packList.builtin) || []).filter(b => b.engine === 'pocket'), 'pocket');
      fillSel(gsvSel, [], 'gptsovits');
      engineNote.textContent = provider.value === 'gptsovits' && !voicesOf('gptsovits').length
        ? 'No GPT-SoVITS voices are imported yet: import one in the Voice tab.' : '';
    }
    async function loadPacks() {
      if (!packList) {
        try { packList = await req('voicepacks.list', {}, { timeout: 10000 }); }
        catch (e) { engineNote.textContent = errText(e, 'Voice list'); return; }
      }
      fillPacks();
    }
    conn.on('voicepacks.changed', r => { if (r && r.voices) { packList = r; fillPacks(); } });
    conn.on('hello', () => { packList = null; });

    let speechLoaded = false;
    async function loadSpeech() {
      if (speechLoaded) return;
      try {
        const s = await req('settings.get');
        const keep = provider.value;
        append(clear(provider), [h('option', { value: '' }, 'Same as the Voice tab'), enginesOf(s.schema || {}).map(id => h('option', { value: id }, engineLabel(id)))]);
        provider.value = keep;
        paintEngine();
      } catch { /* the engines it started with stay */ }
      try {
        const r = await req('voices.list', { provider: 'azure' });
        const keepVoice = azureVoice.value;
        append(clear(azureVoice), [h('option', { value: '' }, 'Same as the Voice tab'),
          (r.voices || []).map(v => h('option', { value: v.id }, `${v.name} (${v.locale})`))]);
        azureVoice.value = keepVoice;
        speechLoaded = true;
      } catch { /* the Voice tab shows why */ }
    }

    page.append(topBox, listBox, voiceBox, teach.box);
    paintTabs();
    this._onShow = () => { loadSpeech(); loadPrices(); load(); };
  },

  show() { if (this._onShow) this._onShow(); },
};
