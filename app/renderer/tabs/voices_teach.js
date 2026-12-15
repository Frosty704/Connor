// The teach box of the Voices tab, on every voice but Connor, while the Discord module is running. On You it is "Teach it how I
// text": reading your own message history, importing it (it was the Discord tab's Import box), what was imported, and Build
// from messages, which writes the how-you-text part of your voice from it. On any other voice it is "Teach it from messages":
// the same box for the messages of the person that voice should sound like. Their import goes to THIS voice (its example lines
// and measured habits, never your history), what was imported for it is listed, and Build from messages writes this voice's
// how-they-talk text from those lines, after asking, with its cost and where the messages go. All of it is the module's
// persona service:
//   persona.status {profile?} ; persona.import.preview {path, friend?, me?, owner?, profile?} ; persona.import {...same} ;
//   persona.build {profile?, effort?} ; persona.build.cancel ; persona.effort.set {profile?, effort} ;
//   persona.import.clear {profile} (a voice other than yours: its imported lines and measured habits go, after a confirm with the count)
//   event persona.progress {stage, pct, text, profile?, result?}   (profile is absent for your own build; stage 'cancelled' too)
// Reading and importing cost nothing. Build has three levels, chosen in Effort next to it and remembered per voice (You in its
// own setting): Quick is one call to the Fast model with a third of the samples, Normal one call to the Smart model with about
// 45,000 characters of samples (docs/discord-persona.md, 2), Thorough reads up to four times as many in four parts and then
// writes the text from its notes. What each level sends comes from the core (persona.status: voice.efforts / efforts), which
// is what the cost line prices.
import { h, clear, fmtDateTime } from '../dom.js';
import { isUnavailable } from '../ws.js';

const IMPORT_FILTERS = [
  { name: 'Message logs & data packages', extensions: ['zip', 'json', 'jsonl', 'ndjson', 'txt', 'csv', 'tsv', 'log', 'md'] },
  { name: 'All files', extensions: ['*'] },
];
export const BUILD_COST = 'Build is one call to your Smart model: about 11,000 tokens of samples in (45,000 characters of your messages, with a few lines of context each) and up to 4,000 tokens back. Reading and importing cost nothing.';
export const TITLE_ME = 'Teach it how I text';
export const TITLE_OTHER = 'Teach it from messages';
export const LEVELS = [['quick', 'Quick'], ['normal', 'Normal'], ['thorough', 'Thorough']];
const LEVEL_HINT = {
  quick: 'Quick: one call to your Fast model with about a third of the messages, at low effort. Cheapest, and the roughest.',
  normal: 'Normal: one call to your Smart model with about 45,000 characters of messages. The build as it has always been.',
  thorough: 'Thorough: your Smart model reads up to four times as many messages, in four parts, taking notes, then writes the text from the notes. Slowest and the dearest. A part that comes back cut off is asked once more, so it can be up to twice the calls shown.',
};
const KIND_NAME = { fast: 'Fast', smart: 'Smart' };

const badge = (b, i, cls = '') => h(`span.badge${cls ? '.' + cls : ''}`, h('b', b), h('i', i));
const fmt = n => Number(n || 0).toLocaleString();
// the core sends a refusal as "ValueError: <plain sentence>"
const plain = s => String(s || '').replace(/^\w*(Error|Exception): /, '');
const errText = (e, what) => (isUnavailable(e) ? `${what} unavailable (core not connected or the Discord module is not running).` : plain((e && e.message) || String(e)));

/** The box. `setVoice({ id, name })` says which voice the tab has selected; `onBuilt(id)` runs after a build of that voice
 *  finished, so the tab can load its new text. `smart()` and `fast()` are the Smart and Fast models ({ model, label } of their
 *  provider) and `price(input, output, kind, what)` what a call of that size to the 'fast' or 'smart' model costs, as the end of
 *  a sentence: all are the tab's, which knows the prices. */
export function teachBox(ctx, { onBuilt = () => {}, smart = () => ({ model: '', label: '' }), fast = null, price = () => '' } = {}) {
  const { conn, store, toast, bridge } = ctx;
  const fastInfo = fast || smart;
  let cur = { id: 'me', name: 'You' };
  const mine = () => cur.id === 'me';
  const who = () => cur.name || 'this voice';

  // ---- what was built and what was imported
  const profileLine = h('div.hint', { dataset: { note: 'profile-built' } });
  const countsHead = h('thead');
  const countsBody = h('tbody');
  const costNote = h('div.hint', { dataset: { note: 'build-cost' } }, BUILD_COST);
  let status = null;

  // ---- Effort: how much work a build puts in. Remembered per voice (its own file; You in its setting), and its cost is
  // worked out from what the core says that level would send.
  const effortSel = h('select', { dataset: { sel: 'effort' }, onfocus: () => ensurePlan(true), onchange: () => setEffort(effortSel.value) },
    LEVELS.map(([v, t]) => h('option', { value: v, title: LEVEL_HINT[v] }, t)));
  const level = () => effortSel.value || 'normal';
  const levels = () => (mine() ? plan : status && status.voice && status.voice.efforts) || null;
  // What each level would send on You. The core works it out from your whole history, which takes seconds on a big one, so it
  // is asked for only when the Effort select or Build is used (or the level left on is not Normal), and then kept until an
  // import or a build changes the history.
  let plan = null, planAsk = null;
  async function ensurePlan(force = false) {
    if (!mine() || (plan && !force)) return;
    if (!planAsk) {
      planAsk = conn.request('persona.status', { plan: true }).then(got => { if (got && got.efforts) plan = got.efforts; })
        .catch(() => {}).finally(() => { planAsk = null; });
    }
    const ask = planAsk;
    await ask;
    if (mine()) paintCost();
  }

  /** What a build at this level costs and where the messages go, from the size the core says it would send. */
  function describe(e, subject, what) {
    const m = e.model === 'fast' ? fastInfo() : smart();
    const kind = KIND_NAME[e.model] || 'Smart';
    const money = price(e.tokens || 0, e.max_out || 0, e.model || 'smart', what);
    const lead = e.calls > 1
      ? `Thorough build: ${fmt(e.calls)} calls to your ${kind} model (${fmt(e.parts)} parts of up to 45,000 characters, read one after the other, then one that writes the text)`
      : `Build is one call to your ${kind} model`;
    const tail = `Reading and importing cost nothing. ${mine() ? 'Your' : `${who()}’s`} messages are sent to ${m.label || `the provider of your ${kind} model`}, the provider of your ${kind} model${m.model ? ` (${m.model})` : ''}.`;
    return `${lead}: about ${fmt(e.tokens)} tokens in (${fmt(e.chars)} characters of ${subject}) and up to ${fmt(e.max_out)} tokens back${money ? `, ${money}` : ''}. ${e.note ? `${e.note} ` : ''}${tail}`;
  }
  /** The cost line of the level chosen, for You or for the voice shown. */
  function costNow() {
    const e = (levels() || {})[level()];
    if (mine()) return e && e.tokens ? describe(e, 'your messages, each with a few lines of context', 'your profile') : BUILD_COST;
    const v = status && status.voice;
    if (!v || !v.examples) return `Build is one call to your Smart model, priced by the size of what was imported for ${who()}. Reading and importing cost nothing.`;
    return costText(v);
  }
  /** The cost line, the Build button's hint and the Effort hint, for the level chosen. */
  function paintCost() {
    const t = costNow();
    costNote.textContent = t;
    buildBtn.title = t;
    effortSel.title = LEVEL_HINT[level()];
  }
  /** After the status came: the level this voice was left on. */
  function paintEffort() {
    const saved = mine() ? status && status.effort : status && status.voice && status.voice.effort;
    effortSel.value = LEVELS.some(([v]) => v === saved) ? saved : 'normal';
    paintCost();
    if (mine() && !plan && level() !== 'normal') ensurePlan();       // the line for the level left on needs it; Normal's reads fine without
  }
  /** A choice: the cost line follows at once; the core remembers it (the voice's own file, or your setting). */
  async function setEffort(v) {
    paintCost();
    ensurePlan(true);
    const id = cur.id;
    if (cur.id === id && status) {
      if (mine()) status.effort = v; else if (status.voice) status.voice.effort = v;
    }
    try { await conn.request('persona.effort.set', mine() ? { effort: v } : { profile: id, effort: v }); } catch (e) { toast(errText(e, 'Effort'), 'warn', 'Voices'); }
  }

  function paintCounts() {
    if (mine()) {
      clear(countsHead).append(h('tr', h('th', 'Imported with'), h('th', 'Yours'), h('th', 'Theirs'), h('th', 'Range')));
    } else {
      clear(countsHead).append(h('tr', h('th', 'Imported'), h('th', 'Whose'), h('th', 'Lines added'), h('th', 'When')));
    }
    paintCost();
  }

  async function refresh() {
    const id = cur.id;
    paintCounts();
    try {
      const got = await conn.request('persona.status', mine() ? {} : { profile: id });     // never the plan: ensurePlan asks for it
      if (cur.id !== id) return;                        // another voice was picked while this was asked
      status = got;
      if (status && status.ok === false) throw new Error(status.error || 'No answer.');
      clear(countsBody);
      paintEffort();
      if (mine()) {
        const p = status.profile || {};
        profileLine.textContent = `Your texting profile: ${status.building ? 'building…' : p.exists ? `built ${fmtDateTime(p.updated)}` : 'not built yet'}.`;
        buildBtn.disabled = !!status.building;
        cancelBtn.classList.toggle('hidden', !(status.building && !status.building_profile));
        clearBtn.classList.add('hidden');
        const msgs = status.messages || {};
        const names = Object.keys(msgs);
        if (!names.length) countsBody.append(h('tr', h('td', { colspan: 4, class: 'dim' }, 'Nothing imported yet. Import a message log above.')));
        for (const n of names) {
          const m = msgs[n];
          countsBody.append(h('tr', h('td', n || h('span.dim', '(unknown)')), h('td.num', String(m.me || 0)), h('td.num', String(m.them || 0)),
            h('td', { style: { whiteSpace: 'nowrap' } }, m.first ? `${fmtDateTime(m.first)} – ${fmtDateTime(m.last)}` : '')));
        }
      } else {
        const v = status.voice || {};
        const building = !!status.building && status.building_profile === id;
        profileLine.textContent = `${who()}’s text: ${building ? 'building…' : v.built ? `built from messages ${fmtDateTime(v.built.ts)}` : 'not built from messages yet'}. ${fmt(v.examples)} line${v.examples === 1 ? '' : 's'} imported for ${who()}.`;
        buildBtn.disabled = !!status.building || !v.examples;
        cancelBtn.classList.toggle('hidden', !building);
        clearBtn.classList.toggle('hidden', !v.examples);
        paintCounts();
        if (!v.examples) buildBtn.title = `Nothing is imported for ${who()} yet.`;
        const list = [...(v.imports || [])].reverse();
        if (!list.length) countsBody.append(h('tr', h('td', { colspan: 4, class: 'dim' }, `Nothing imported for ${who()} yet. Import a message log above.`)));
        for (const i of list) {
          countsBody.append(h('tr', h('td', i.source || h('span.dim', '(unknown)')), h('td', i.who || '-'), h('td.num', String(i.added || 0)),
            h('td', { style: { whiteSpace: 'nowrap' } }, i.ts ? fmtDateTime(i.ts) : '')));
        }
      }
    } catch (e) {
      if (cur.id !== id) return;
      status = null;
      clearBtn.classList.add('hidden');
      profileLine.textContent = '';
      clear(countsBody).append(h('tr', h('td', { colspan: 4, class: 'unavailable' }, errText(e, mine() ? 'Your message history' : `${who()}’s messages`))));
    }
  }

  // ---- import
  const pathIn = h('input.pv-path', { type: 'text', placeholder: 'Data package .zip, a folder, or a .json / .txt / .csv log', style: { flex: '1' } });
  const friendList = h('datalist#voices-friends');
  store.watch('settings', () => { clear(friendList).append(...(store.get('modules.discord.friends') || []).map(f => h('option', { value: f.name }))); });
  const friendIn = h('input', { type: 'text', list: 'voices-friends', placeholder: 'auto-detect', style: { width: '110px' } });
  const friendLabel = h('span', 'Friend:');
  const ownerSel = h('select', { dataset: { sel: 'owner' } });
  const pvBox = h('div.pv');
  const importBtn = h('button.default', { disabled: true, onclick: doImport }, 'Import');
  const previewBtn = h('button', { onclick: () => preview() }, 'Preview');
  let pv = null, pvPath = '';
  let meChecks = [];

  /** Whose messages: on You, Detect / Mine / A friend’s (as ever); on another voice it is someone else’s unless you say it is yours. */
  function fillOwner() {
    clear(ownerSel);
    if (mine()) {
      ownerSel.append(h('option', { value: 'auto' }, 'Detect'), h('option', { value: 'me' }, 'Mine'), h('option', { value: 'them' }, 'A friend’s'));
      ownerSel.title = '';
    } else {
      ownerSel.append(h('option', { value: 'them' }, 'Someone else’s'), h('option', { value: 'me' }, 'Mine'));
      ownerSel.title = 'For a Discord data package: whose it is. A voice learns from someone else’s messages, never yours unless you choose Mine.';
    }
    ownerSel.value = mine() ? 'auto' : 'them';
  }

  const importArgs = () => {
    const a = { path: pathIn.value.trim(), owner: ownerSel.value };
    if (friendIn.value.trim()) a.friend = friendIn.value.trim();
    if (!mine()) a.profile = cur.id;
    return a;
  };
  const chosenMe = () => meChecks.filter(c => c.checked).map(c => c.value);

  async function preview(me) {
    const args = importArgs();
    if (!args.path) { pathIn.focus(); return; }
    previewBtn.disabled = true;
    importBtn.disabled = true;
    clear(pvBox).append(h('div.dim', 'Reading…'));
    try {
      pv = await conn.request('persona.import.preview', me ? { ...args, me } : args, { timeout: 120000 });
      pvPath = args.path;
      renderPreview(me);
      importBtn.disabled = !pv.messages;
    } catch (e) {
      pv = null;
      clear(pvBox).append(h('div.note.err', errText(e, 'Preview')));
    } finally { previewBtn.disabled = false; }
  }

  function renderPreview(keepMe) {
    clear(pvBox);
    const authors = Object.entries(pv.authors || {});
    const meSet = new Set(keepMe || pv.me || []);
    meChecks = [];
    const mapping = Object.entries(pv.mapping || {}).map(([k, v]) => h('tr', h('td', k.replace(/_/g, ' ')),
      h('td.mono', typeof v === 'object' ? Object.entries(v).map(([a, b]) => `${a}=${typeof b === 'object' ? JSON.stringify(b) : b}`).join('  ') : String(v))));
    pvBox.append(
      h('div.row.wrap', { style: { margin: '6px 0' } }, badge('format', String(pv.format).replace(/_/g, ' ')),
        h('span', `${pv.messages} messages`),
        h('span.dim', mine() ? `· ${pv.mine} yours · ${pv.theirs} theirs` : `· ${pv.mine} by ${who()} · ${pv.theirs} by others`),
        (pv.files || []).length > 1 ? h('span.dim', `· ${pv.files.length} files`) : null,
        (pv.friends || []).length ? h('span.dim', `· with ${pv.friends.join(', ')}`) : null),
      ...(mapping.length ? [h('table.kv', { style: { marginBottom: '6px' } }, h('tbody', mapping))] : []));
    if (pv.format === 'discord_package') {
      const s = pv.summary || {};
      pvBox.append(h('div.note', `Discord data package - whose: ${s.owner === 'me' ? 'yours' : s.owner === 'them' ? (mine() ? 'a friend’s' : 'someone else’s') : '?'} (${s.owner_method || 'detected'}).` +
        ' Every message in a package belongs to its owner.'));
    } else if (authors.length) {
      const tbody = h('tbody', authors.map(([name, n]) => {
        const c = h('input', { type: 'checkbox', value: name, checked: meSet.has(name), onchange: () => preview(chosenMe()) });
        meChecks.push(c);
        return h('tr', h('td', { style: { textAlign: 'center' } }, c), h('td', name), h('td.num', String(n)));
      }));
      const allYou = !mine() && pv.me_guessed && !(pv.me || []).length;
      pvBox.append(
        allYou ? h('div.note.warn', { style: { marginBottom: '4px' } }, `Every author in this file looks like you. Tick the author ${who()} should learn from.`)
          : pv.me_guessed ? h('div.note.warn', { style: { marginBottom: '4px' } }, mine() ? `I guessed which author is you (${pv.me_method}). Tick every name that is you.`
            : `I guessed which author is ${who()} (${pv.me_method}). Tick every name that is ${who()}.`)
            : h('div.hint', { style: { marginBottom: '4px' } }, `${mine() ? 'You' : who()}: ${(pv.me || []).join(', ') || '?'} (${pv.me_method}).`),
        h('div.gridwrap', { style: { maxHeight: '150px' } }, h('table.grid',
          h('thead', h('tr', h('th', { style: { width: '40px' } }, mine() ? 'Me' : 'Is'), h('th', 'Author'), h('th', 'Messages'))), tbody)));
    } else {
      pvBox.append(h('div.hint', mine() ? 'No authors in this file - every message counts as yours (fine for style; fewer reply examples).'
        : `No authors in this file - every message counts as ${who()}’s (fine for style; fewer reply examples).`));
    }
    if ((pv.samples || []).length) {
      pvBox.append(h('div.sub', { style: { marginTop: '6px' } }, 'Sample lines'),
        h('div.pv-samples', pv.samples.map(s => h('div',
          h(`span.${s.author === 'me' ? 'me' : 'them'}`, s.author === 'me' ? (mine() ? 'you' : who()) : (s.friend || 'them')), ': ', s.text))));
    }
    for (const n of pv.notes || []) pvBox.append(h('div.hint', `• ${n}`));
  }

  async function doImport() {
    const args = importArgs();
    if (!args.path) return;
    if (pv && pvPath === args.path && meChecks.length) {
      const me = chosenMe();
      if (!me.length && mine() && !confirm('No author is ticked as you - import everything as your friends’ messages?')) return;
      if (!me.length && !mine()) {
        pvBox.prepend(h('div.note.err', `Tick the author ${who()} should learn from, then import.`));
        return;
      }
      if (me.length) args.me = me;
    }
    importBtn.disabled = true;
    importBtn.textContent = 'Importing…';
    const id = cur.id;
    try {
      const r = await conn.request('persona.import', args, { timeout: 300000 });
      if (cur.id !== id) return;                // another voice was picked meanwhile: it was still saved to the first
      clear(pvBox).append(r.profile
        ? h('div.note', `Added ${fmt(r.added)} new example line${r.added === 1 ? '' : 's'} to ${who()} (${fmt(r.examples)} in all), and its measured habits. Nothing went to your own history.`)
        : h('div.note', `Imported ${r.inserted} new message${r.inserted === 1 ? '' : 's'}` +
          `${r.updated ? `, corrected ${r.updated}` : ''}${r.duplicates ? `, ${r.duplicates} already known` : ''} - ${r.mine} yours, ${r.theirs} theirs` +
          `${(r.friends || []).length ? ` (with ${r.friends.join(', ')})` : ''}.`),
        h('div.hint', { style: { marginTop: '4px' } }, 'Next: Build from messages, below.'),
        ...(r.notes || []).map(n => h('div.hint', `• ${n}`)));
      toast(r.profile ? 'Imported.' : `Imported ${r.inserted} messages.`, 'info', 'Voices');
      pv = null;
      if (!r.profile) plan = null;                   // more of your history: what a build would send is asked for anew
      refresh();
    } catch (e) {
      if (cur.id === id) pvBox.prepend(h('div.note.err', errText(e, 'Import')));
    } finally {
      importBtn.textContent = 'Import';
      importBtn.disabled = !pv;
    }
  }

  /** Take every imported line and the habits measured from them off this voice, so its messages can be imported again from nothing.
   *  Lines an older version saved carry no file name, so a second import cannot replace them; this is how they go. */
  const clearBtn = h('button.small.hidden', { dataset: { act: 'clear-imports' }, onclick: clearImports,
    title: 'Remove every example line imported for this voice, and the habits measured from them. Its text and your own messages are not touched.' },
  'Clear this voice’s imported messages');
  async function clearImports() {
    const v = status && status.voice;
    if (mine() || !v || !v.examples) return;
    const n = v.examples;
    if (!confirm(`Remove all ${fmt(n)} imported example line${n === 1 ? '' : 's'} of ${who()}, and the habits measured from them?\n\n` +
      `${who()}’s text and your own messages are not touched. A copy of the lines is kept in the voice’s folder, and nothing is sent anywhere. ` +
      'Then import the messages again.')) return;
    const id = cur.id;
    clearBtn.disabled = true;
    try {
      const r = await conn.request('persona.import.clear', { profile: id });
      if (r && r.ok === false) throw new Error(r.error || 'Nothing was cleared.');
      if (cur.id !== id) return;
      pv = null;
      importBtn.disabled = true;
      clear(pvBox).append(h('div.note', `Removed ${fmt(r.cleared)} example line${r.cleared === 1 ? '' : 's'} from ${who()}. Import its messages again, then Build.`));
      toast('Cleared.', 'info', 'Voices');
      refresh();
    } catch (e) {
      toast(errText(e, 'Clear'), 'warn', 'Voices');
    } finally { clearBtn.disabled = false; }
  }

  pathIn.addEventListener('keydown', e => { if (e.key === 'Enter') preview(); });
  pathIn.addEventListener('input', () => { importBtn.disabled = true; });
  const pick = async directory => {
    const p = await bridge.openFile(IMPORT_FILTERS, directory ? { directory: true, title: 'Choose an extracted data package or folder' }
      : { title: 'Choose a message log or Discord data package' });
    if (p) { pathIn.value = p; preview(); }
  };

  // ---- build
  /** What a build of this voice costs at the level chosen, from the size the core says that level would send, and where the
   *  messages go. Normal is worded as it always was. */
  function costText(v) {
    const e = (v.efforts || {})[level()];
    if (e && e.tokens && level() !== 'normal') return describe(e, `${who()}’s messages, each with the line it answered when there was one`, 'this voice');
    const s = (level() === 'normal' && v.efforts && v.efforts.normal) || v.sample || {};
    const m = smart();
    const money = price(s.tokens || 0, s.max_out || 0, 'smart');
    return `Build is one call to your Smart model: about ${fmt(s.tokens)} tokens in (${fmt(s.chars)} characters of ${who()}’s messages, each with the line it answered when there was one) and up to ${fmt(s.max_out)} tokens back` +
      `${money ? `, ${money}` : ''}. Reading and importing cost nothing. ${who()}’s messages are sent to ${m.label || 'the provider of your Smart model'}, the provider of your Smart model${m.model ? ` (${m.model})` : ''}.`;
  }

  const buildBtn = h('button', { dataset: { act: 'build' }, title: BUILD_COST, onclick: build }, 'Build from messages');
  const cancelBtn = h('button.small.hidden', { dataset: { act: 'cancel-build' }, title: 'Stop the build. Nothing is written, and what was already sent is paid for.', onclick: cancelBuild }, 'Cancel');
  const progMeter = h('div.meter', { style: { flex: '1' } }, h('div', { style: { width: '0%' } }));
  const progText = h('span.dim');
  const progRow = h('div.row.hidden', { style: { margin: '6px 0' } }, progMeter, progText);
  function progress(pct, text, err = false) {
    progRow.classList.remove('hidden');
    progMeter.firstChild.style.width = `${Math.round(pct * 100)}%`;
    progMeter.className = 'meter' + (err ? ' err' : '');
    progText.textContent = text || '';
  }
  async function build() {
    const args = { effort: level() };
    if (!mine()) {
      const v = status && status.voice;
      if (!v || !v.examples) { toast(`Nothing is imported for ${who()} yet. Import their messages first.`, 'info', 'Voices'); return; }
      const keep = v.has_text ? `\n\n${who()}’s current text is kept in a backup, and any section it has that the build does not write stays in its Additions.` : '';
      if (!confirm(`Build ${who()}’s text from messages?\n\n${costText(v)}${keep}`)) return;
      args.profile = cur.id;
    } else if (level() === 'thorough') {
      await ensurePlan(true);                        // the cost it states is worked out from your history as it is now
      if (!confirm(`Build your texting profile from messages, Thorough?\n\n${costNow()}`)) return;     // the one build of yours that asks: it makes five calls
    }
    try {
      const r = await conn.request('persona.build', args);
      if (r && r.error) { toast(plain(r.error), 'warn', 'Voices'); return; }
      if (r && r.started === false) toast('A build is already running.', 'info', 'Voices');
      buildBtn.disabled = true;
      cancelBtn.classList.toggle('hidden', !(r && r.started));
    } catch (e) { toast(errText(e, 'Build'), 'err'); }
  }
  async function cancelBuild() {
    cancelBtn.disabled = true;
    try { await conn.request('persona.build.cancel', {}); } catch (e) { toast(errText(e, 'Cancel'), 'err'); } finally { cancelBtn.disabled = false; }
  }
  conn.on('persona.progress', e => {
    if (!e.profile && e.stage === 'result') plan = null;       // your history was measured again: what a build would send is asked for anew
    if ((e.profile || 'me') !== cur.id) {              // another voice's build: its own box shows it
      if (['result', 'error', 'cancelled'].includes(e.stage)) refresh();     // but it ending frees Build on the voice shown here
      return;
    }
    progress(Number(e.pct) || 0, e.text || e.stage, e.stage === 'error');
    const over = ['result', 'error', 'done', 'cancelled'].includes(e.stage);
    buildBtn.disabled = !over;
    cancelBtn.classList.toggle('hidden', over);
    if (e.stage === 'cancelled') refresh();
    if (e.stage === 'result') {
      const r = e.result || {};
      const kept = r.additions ? `, ${r.additions} section${r.additions === 1 ? '' : 's'} kept in the voice’s text` : '';
      const backed = (r.backups || []).length ? `, ${mine() ? 'your' : 'its earlier'} edits backed up (${r.backups.length})` : '';
      const note = r.note ? ` ${r.note}` : '';
      progText.textContent = r.profile_written
        ? (mine() ? `Done - ${r.samples || 0} samples, ${(r.friends || []).length} friend note(s)${backed}${kept}.${note}`
          : `Done - ${who()}’s text was written from ${r.samples || 0} samples${backed}${kept}. Its short version follows by itself.${note}`)
        : (mine() ? `Stats saved, no profile: ${r.error || 'unknown reason'}` : `Nothing was written: ${r.error || 'unknown reason'}`);
      refresh();
      onBuilt(cur.id);
    } else if (e.stage === 'error') {
      toast(`${mine() ? 'Profile' : 'Voice'} build failed: ${e.text}`, 'err', 'Voices');
    }
  });

  const legend = h('legend', TITLE_ME);
  const intro = h('div.hint', { style: { marginBottom: '6px' } });
  const box = h('fieldset', { dataset: { sec: 'teach' } }, legend, intro,
    h('div.row', pathIn,
      bridge && bridge.openFile && h('button.small', { onclick: () => pick(false) }, 'File…'),
      bridge && bridge.openFile && h('button.small', { onclick: () => pick(true) }, 'Folder…')),
    h('div.row.wrap', { style: { marginTop: '6px' } },
      friendLabel, friendIn, friendList,
      h('span', { style: { marginLeft: '8px' } }, 'Whose messages:'), ownerSel,
      h('span.grow'), h('div.row', previewBtn, importBtn)),
    pvBox,
    h('div.gridwrap', { style: { maxHeight: '130px', marginTop: '8px' } }, h('table.grid', countsHead, countsBody)),
    h('div.row', { style: { marginTop: '4px' } }, clearBtn),
    h('div.hint', { style: { marginTop: '6px' } }, 'Discord: Settings → Data & Privacy → Request Data (Messages) - can take up to 30 days. Any JSON/TXT export or copy-paste works too, and a DiscordChatExporter .txt or .json is read as it is (a .json that was cut off keeps its complete messages and says so). Preview writes nothing; importing again with a corrected “me” fixes authors. On a voice, importing the same file again replaces what it added before.'),
    h('div.row.wrap', { style: { marginTop: '8px' } }, buildBtn, h('span', 'Effort:'), effortSel, cancelBtn, profileLine),
    costNote,
    progRow);

  /** The voice the tab has selected. A different one starts clean: its own title, its own import target, its own list. */
  function paintTitles() {
    legend.textContent = mine() ? TITLE_ME : TITLE_OTHER;
    intro.textContent = mine() ? 'Your Discord messages show how you write: length, slang, laughter, emoji. Import them, then build.'
      : `The messages of the person ${who()} should sound like. Import them, then build ${who()}’s text from them. They become ${who()}’s example lines and measured habits, and never go into your own history.`;
    friendLabel.textContent = mine() ? 'Friend:' : 'Their name:';
  }
  function setVoice(v) {
    const changed = cur.id !== v.id;
    cur = { id: v.id, name: v.name };
    paintTitles();
    if (changed) {
      fillOwner();
      pv = null;
      meChecks = [];
      clear(pvBox);
      pathIn.value = '';
      importBtn.disabled = true;
      progRow.classList.add('hidden');
      status = null;
    }
    refresh();
  }
  paintTitles();
  fillOwner();

  return { box, refresh, setVoice };
}
