// A model is a provider plus a model id. This is the one control that chooses them, everywhere a
// model is chosen (General, and the Advanced tab for the Discord reply model): provider, then model from that provider's list, or a
// custom ID, and what the choice can't do, in plain words. Both settings change in one patch, so
// nothing is ever sent to the wrong provider in between.
//   llm.providers -> {providers:[...]} ; llm.models {provider, refresh?} -> {models, source, error}
import { h, clear } from './dom.js';

const CUSTOM = '__custom__';

let providersRequest = null;
const lists = new Map();          // provider id -> the last llm.models answer

export function loadProviders(conn, again = false) {
  if (!providersRequest || again) {
    providersRequest = conn.request('llm.providers').then(r => r.providers || []);
    providersRequest.catch(() => { providersRequest = null; });
  }
  return providersRequest;
}

export function forgetProviders() { providersRequest = null; lists.clear(); }

let announced = false;
/** A key was stored or removed (the core's 'secrets' event): the provider rows and model lists, read again.
 *  Every picker hears the same event, so they share one read. */
export function reloadProviders(conn) {
  if (!announced) {
    announced = true;
    queueMicrotask(() => { announced = false; });
    forgetProviders();
  }
  return loadProviders(conn);
}

const usable = p => !p.needs_key || p.key_set;

/** What the provider list offers: the providers that can be used (a key set, or none needed). The saved one
 *  stays in it without its key, marked and not choosable, so what's on screen is what's saved. */
export function providerChoices(providers, saved) {
  const rows = providers || [];
  const out = [];
  for (const p of rows) {
    if (usable(p)) out.push({ id: p.id, label: p.label, disabled: false });
    else if (p.id === saved) out.push({ id: p.id, label: `${p.label} (no key)`, disabled: true });
  }
  if (saved && rows.length && !rows.some(p => p.id === saved)) out.push({ id: saved, label: saved, disabled: false });
  return out;
}

/** The line under a picker about keys, or '' when there is nothing to say. */
export function keyNotice(providers, saved) {
  const rows = providers || [];
  const row = rows.find(p => p.id === saved);
  const anyKey = rows.some(p => p.needs_key && p.key_set);
  if (row && !usable(row)) {
    return `No key is set for ${row.label}. ${anyKey ? 'Add it in the Keys tab, or pick another provider.' : 'Add a key in the Keys tab, or pick a provider that needs none.'}`;
  }
  return '';
}

async function loadModels(conn, provider, refresh = false) {
  if (!refresh && lists.has(provider)) return lists.get(provider);
  const r = await conn.request('llm.models', { provider, refresh });
  lists.set(provider, r);
  return r;
}

/** What this choice can't do, as short phrases. Only what the provider's table or the model's list
 *  entry actually says: an unknown stays quiet. */
export function limitsOf(p, m, id) {
  if (!p) return [];
  const out = [];
  if (m && m.tools === false) out.push('can’t use Connor’s tools');
  if ((m && m.images === false) || (p.no_image_models || []).includes(id)) out.push('no images');
  if (!p.web_search) out.push('no web search');
  if (!p.web_fetch) out.push('no fetching web pages');
  if (p.tool_search === 'none' && !(m && m.tool_search)) {
    // a server on this PC bills nothing per token: what it costs there is context and speed
    out.push(p.url_editable
      ? 'no tool search of its own, so Connor searches its tools itself: one extra round trip when a tool has to be found, far less context per message'
      : 'no tool search of its own, so Connor searches its tools itself: one extra round trip when a tool has to be found, far fewer tokens per message');
  }
  return out;
}

/** After Fast moves to a provider: should Smart move too, and to what? Only when Smart's own provider needs
 *  a key it doesn't have, because then escalation and screenshots would go nowhere. It gets the same provider
 *  and the same model Fast was just given (a model the user chose, from that provider's list), never one picked
 *  for them. null: leave Smart alone. */
export function smartFollowsFast(providers, fastProvider, fastModel, smartProvider) {
  if (!fastProvider || !fastModel || smartProvider === fastProvider) return null;
  const to = (providers || []).find(p => p.id === fastProvider);
  if (to && !usable(to)) return null;             // Fast's own saved provider has no key either: nowhere to move to
  const row = (providers || []).find(p => p.id === smartProvider);
  if (!row || !row.needs_key || row.key_set) return null;
  return { provider: fastProvider, model: fastModel, from: row.label };
}

/** The one settings patch a choice saves: the provider and the model, and the followed pair when it moved.
 *  One patch for all of them, so the two models are never half switched. */
export function savePatch({ providerPath, modelPath, follow }, provider, model, moved) {
  const patch = {};
  const put = (path, value) => {
    const keys = path.split('.');
    let at = patch;
    for (const key of keys.slice(0, -1)) at = at[key] = at[key] || {};
    at[keys[keys.length - 1]] = value;
  };
  put(providerPath, provider);
  put(modelPath, model);
  if (moved && follow) {
    put(follow.providerPath, moved.provider);
    put(follow.modelPath, moved.model);
  }
  return patch;
}

/** opts: providerPath, modelPath, blank (label of an empty "use the default" choice, or null), follow
 *  ({providerPath, modelPath} of a second model that moves along when its provider has no key: Smart for Fast). */
export function modelPicker(ctx, { providerPath, modelPath, blank = null, follow = null }) {
  const { conn, store, toast } = ctx;
  const providerSel = h('select');
  const modelSel = h('select', { style: { maxWidth: '230px' } });
  const custom = h('input.hidden', { type: 'text', spellcheck: false, autocomplete: 'off', title: 'The model ID, exactly as this provider writes it', style: { width: '200px' } });
  const refresh = h('button.small', { title: 'Fetch this provider’s model list again. Free.' }, 'Refresh');
  const note = h('div.hint');
  // a module section's ctx holds the window's under `ctx`
  const openKeys = () => (ctx.switchTab || ctx.ctx.switchTab)('keys');
  const keyText = h('span');
  const keyNote = h('div.hint.hidden', { dataset: { note: 'key' } }, keyText, ' ', h('button.small', { onclick: openKeys }, 'Keys tab…'));
  const root = h('div.modelpick', { dataset: { picker: modelPath } }, h('div.row.wrap', providerSel, modelSel, custom, refresh), keyNote, note);

  let providers = [];
  let token = 0;                 // only the newest list load may draw
  let drawn = '';                // the provider list as last drawn: redrawn only when it changes
  let editing = null;            // the provider whose custom ID is being typed: a redraw leaves it alone

  const current = () => {
    const model = store.get(modelPath) || '';
    return { model, provider: store.get(providerPath) || (blank !== null && !model ? '' : model.startsWith('deepseek') ? 'deepseek' : 'anthropic') };
  };
  const providerRow = id => providers.find(p => p.id === id);

  function drawProviders(saved) {
    const choices = providerChoices(providers, saved);
    if (JSON.stringify(choices) !== drawn) {
      drawn = JSON.stringify(choices);
      clear(providerSel);
      if (blank !== null) providerSel.append(new Option(blank, ''));
      for (const c of choices) {
        const option = new Option(c.label, c.id);
        option.disabled = c.disabled;
        providerSel.append(option);
      }
    }
    providerSel.value = saved;
    keyText.textContent = keyNotice(providers, saved);
    keyNote.classList.toggle('hidden', !keyText.textContent);
  }

  function describe(id, m) {
    const p = providerRow(id);
    const limits = limitsOf(p, m, current().model);
    note.textContent = limits.length ? `With ${p.label}: ${limits.join('; ')}.` : '';
    note.classList.toggle('hidden', !limits.length);
  }

  async function drawModels(id, refreshing = false) {
    const mine = ++token;
    let r;
    try {
      r = await loadModels(conn, id, refreshing);
    } catch (e) {
      r = { models: [], error: e.message };
    }
    if (mine !== token) return;
    const { model } = current();
    clear(modelSel);
    const models = r.models || [];
    for (const m of models) modelSel.append(new Option(m.name && m.name !== m.id ? `${m.name} (${m.id})` : m.id, m.id));
    modelSel.append(new Option('Custom model ID…', CUSTOM));
    const listed = models.find(m => m.id === model);
    if (editing !== id) editing = null;
    modelSel.value = listed && !editing ? model : CUSTOM;
    custom.classList.toggle('hidden', !!listed && !editing);
    if (!editing && document.activeElement !== custom) custom.value = listed ? '' : model;
    describe(id, listed);
    if (refreshing && r.error) toast(r.error, 'warn');
  }

  function apply() {
    if (!store.settings || !providers.length) { [providerSel, modelSel, custom, refresh].forEach(el => { el.disabled = true; }); return; }
    const { provider } = current();
    drawProviders(provider);
    const none = !provider;
    [providerSel, modelSel, custom, refresh].forEach(el => { el.disabled = false; });
    modelSel.classList.toggle('hidden', none);
    refresh.classList.toggle('hidden', none);
    if (none) {
      custom.classList.add('hidden');
      note.classList.add('hidden');
      return;
    }
    drawModels(provider);
  }

  const savedProvider = (pPath, mPath) => {
    const model = store.get(mPath) || '';
    return store.get(pPath) || (model.startsWith('deepseek') ? 'deepseek' : 'anthropic');
  };
  const save = async (provider, model) => {
    // Whether a key is set is read fresh: one removed outside Connor is announced by nothing.
    let moved = null;
    if (follow) {
      let fresh = providers;
      try { fresh = await loadProviders(conn, true); } catch { /* the list we have */ }
      moved = smartFollowsFast(fresh, provider, model, savedProvider(follow.providerPath, follow.modelPath));
    }
    return store.patchMany(savePatch({ providerPath, modelPath, follow }, provider, model, moved)).then(() => {
      if (moved) toast(`The smart model now uses ${(providerRow(provider) || {}).label || provider} too: ${moved.from} has no key.`, 'info');
    }).catch(() => {});
  };

  providerSel.addEventListener('change', async () => {
    const id = providerSel.value;
    editing = null;
    if (!id) { await save('', ''); return; }
    let first = '';
    try {
      const r = await loadModels(conn, id);
      const models = r.models || [];
      first = (models.find(m => m.tools !== false) || models[0] || {}).id || '';
    } catch { /* the custom field is still there */ }
    await save(id, first);
    if (!first) { modelSel.value = CUSTOM; custom.classList.remove('hidden'); custom.focus(); }
  });
  modelSel.addEventListener('change', () => {
    editing = modelSel.value === CUSTOM ? providerSel.value : null;
    if (editing) {
      custom.classList.remove('hidden');
      custom.focus();
      return;
    }
    custom.classList.add('hidden');
    save(providerSel.value, modelSel.value);
  });
  custom.addEventListener('input', () => { editing = providerSel.value; });
  custom.addEventListener('change', () => {
    editing = null;
    const v = custom.value.trim();
    if (v && v !== current().model) save(providerSel.value, v);
  });
  custom.addEventListener('keydown', e => { if (e.key === 'Enter') custom.blur(); });
  custom.addEventListener('blur', e => {
    // Left empty, the custom ID is given up. Not when only the window lost focus: the field still has it then.
    if (custom.value.trim() || document.activeElement === custom) return;
    editing = null;
    // On the way to Refresh or the model list, redrawing now would move them from under the pointer.
    if (e.relatedTarget !== refresh && e.relatedTarget !== modelSel) apply();
  });
  refresh.addEventListener('click', () => { if (providerSel.value) drawModels(providerSel.value, true); });

  const load = async () => {
    try {
      providers = await loadProviders(conn);
      apply();
    } catch { apply(); }
  };
  store.watch('settings', () => { if (providers.length) apply(); else load(); });
  conn.on('hello', () => { forgetProviders(); load(); });
  conn.on('secrets', () => {      // a key added, replaced, cleared or signed in for
    reloadProviders(conn).then(rows => { providers = rows; apply(); }).catch(() => {});
  });
  conn.on('llm.providers', d => {
    if (!d || !d.providers) return;
    providers = d.providers;
    apply();
  });
  return root;
}
