// Keys tab: one section per model provider (key or sign-in, address, Test), then every other
// service's key. Keys live in Windows Credential Manager and are never displayed.
//   llm.providers ; llm.provider.test {provider, live?} ; llm.provider.sign_in {provider}
//   llm.provider.sign_in_cancel {provider} ; event llm.provider.signed_in {provider, ok, error}
//   secrets.status ; secrets.set {name, value} ; settings llm.base_urls
import { h, clear, fmtTime, openExternal } from '../dom.js';
import { isUnavailable } from '../ws.js';
import { limitsOf, forgetProviders } from '../model_picker.js';

const lampClass = t => {
  if (!t) return '';
  if (t.ok === false) return 'err';
  if (t.ok === null || t.ok === undefined || !t.key_checked) return 'warn';
  return 'on';
};

export default {
  id: 'keys',
  label: 'Keys',

  mount(page, ctx) {
    const { conn, store } = ctx;
    page.classList.add('page-scroll');
    const providerBox = h('div.provlist');
    const otherBody = h('tbody');
    const status = h('div.unavailable.hidden');
    let providers = [];
    const signingIn = new Map();     // provider id -> the link, while a sign-in waits for the browser

    async function save(name, value, input) {
      if (value === undefined) return;
      try {
        const st = await conn.request('secrets.set', { name, value: value.trim() });
        if (input) input.value = '';
        store._set('secrets', st);
        ctx.toast(value ? 'Key saved to Windows Credential Manager.' : 'Key removed.', 'info');
        await load();
      } catch (e) {
        ctx.toast(isUnavailable(e) ? 'Could not save - core not connected.' : `Could not save: ${e.message}`, 'err');
      }
    }

    async function test(p, live, btn) {
      if (live && !confirm(`Send one tiny request to ${p.label}? It calls a test tool once and costs a fraction of a cent.`)) return;
      btn.disabled = true;
      try {
        await conn.request('llm.provider.test', { provider: p.id, live: !!live });
        await load();
      } catch (e) {
        ctx.toast(isUnavailable(e) ? 'Could not test - core not connected.' : `Could not test: ${e.message}`, 'err');
      } finally {
        btn.disabled = false;
      }
    }

    async function signIn(p) {
      try {
        const r = await conn.request('llm.provider.sign_in', { provider: p.id });
        signingIn.set(p.id, r.url);
        renderProviders();
      } catch (e) {
        ctx.toast(isUnavailable(e) ? 'Could not sign in - core not connected.' : `Could not sign in: ${e.message}`, 'err');
      }
    }

    async function cancelSignIn(p) {
      signingIn.delete(p.id);
      renderProviders();
      try { await conn.request('llm.provider.sign_in_cancel', { provider: p.id }); } catch { /* it times out by itself */ }
    }

    function keyRows(p) {
      if (!p.key) return [h('label', 'Key:'), h('span.dim', 'No key needed')];
      const input = h('input', { type: 'password', autocomplete: 'off', spellcheck: false, title: p.key_set ? 'Enter a new key to replace this one' : 'Paste the key here', style: { width: '100%' } });
      input.addEventListener('keydown', e => { if (e.key === 'Enter') save(p.key, input.value, input); });
      const set = h('button.small', { onclick: () => save(p.key, input.value, input) }, 'Set');
      const rm = h('button.small.danger', { disabled: !p.key_set, onclick: () => { if (confirm(`Remove the ${p.label} key?`)) save(p.key, '', input); } }, 'Clear');
      const rows = [h('label', 'Key:'), h('div.row', p.key_set ? h('span.badge', h('b', 'set'), h('i', p.key_hint || 'yes')) : h('span.badge.off', h('b', 'set'), h('i', 'no')),
        h('div.grow', input), set, rm)];
      if (p.key_note) rows.push(h('label', ''), h('div.hint', p.key_note));
      return rows;
    }

    function addressRows(p) {
      if (!p.url_editable) return [];
      const input = h('input.mono', { type: 'text', spellcheck: false, value: p.base_url, style: { width: '100%' } });
      const write = async value => {
        await store.patch(`llm.base_urls.${p.id}`, value).catch(() => {});
        forgetProviders();
        await load();
      };
      input.addEventListener('change', () => write(input.value.trim()));
      input.addEventListener('keydown', e => { if (e.key === 'Enter') input.blur(); });
      const dflt = h('button.small', { disabled: p.base_url === p.default_url, onclick: () => write('') }, 'Default');
      return [h('label', 'Address:'), h('div.row', h('div.grow', input), dflt)];
    }

    function section(p) {
      const t = p.last_test;
      const lamp = h(`span.lamp${lampClass(t) ? '.' + lampClass(t) : ''}`);
      const result = h('span.provresult', t ? t.message : 'Not tested yet.');
      if (t && t.ts) result.title = `Tested ${fmtTime(t.ts)}`;
      const freeBtn = h('button.small', { disabled: !p.free_check, title: p.free_check ? 'A free check. No request to a model.' : 'This provider has no free check.' }, 'Test');
      freeBtn.addEventListener('click', () => test(p, false, freeBtn));
      const liveBtn = h('button.small', { title: 'Calls a test tool once. Costs a fraction of a cent.' }, 'Test with a tiny request');
      liveBtn.addEventListener('click', () => test(p, true, liveBtn));
      const buttons = [freeBtn, liveBtn];
      const waiting = signingIn.get(p.id);
      if (p.login === 'oauth_pkce') {
        buttons.push(h('button.small', { disabled: !!waiting, onclick: () => signIn(p) }, `Sign in with ${p.label}`));
      }
      const limits = limitsOf(p, null, '');
      return h('fieldset.provider', { dataset: { provider: p.id } }, h('legend', p.label),
        p.note && h('div.hint', { style: { marginBottom: '6px' } }, p.note),
        h('div.form', ...keyRows(p), ...addressRows(p)),
        waiting && h('div.note', { style: { marginTop: '6px' } }, 'Waiting for your browser. ',
          h('button.small', { onclick: () => openExternal(waiting) }, 'Open the page again'), ' ',
          h('button.small', { onclick: () => cancelSignIn(p) }, 'Cancel')),
        h('div.row.wrap', { style: { marginTop: '6px' } }, ...buttons),
        h('div.row.provstatus', { style: { marginTop: '6px' } }, lamp, result),
        p.where && h('div.hint', { style: { marginTop: '4px' } }, `Where to get a key: ${p.where}.`),
        limits.length ? h('div.hint', { style: { marginTop: '2px' } }, `Connor can’t use here: ${limits.join('; ')}.`) : null);
    }

    function renderProviders() {
      clear(providerBox);
      if (!providers.length) { providerBox.append(h('div.dim', 'No providers reported.')); return; }
      providerBox.append(...providers.map(section));
    }

    function renderOthers(st) {
      clear(otherBody);
      const own = new Set(providers.map(p => p.key).filter(Boolean));
      const entries = Object.entries(st || {}).filter(([name]) => !own.has(name));
      if (!entries.length) { otherBody.append(h('tr', h('td', { colspan: 4, class: 'dim' }, 'No other keys.'))); return; }
      for (const [name, info] of entries) {
        if (info.leftover) {                 // stored, but no server / agent / module uses it any more
          const rm = h('button.small.danger', { onclick: () => { if (confirm(`Remove the unused key ${name}?`)) save(name, '', null); } }, 'Remove');
          otherBody.append(h('tr.leftover',
            h('td', h('div', 'No longer used'), h('div.hint.mono', name)),
            h('td', h('span.badge.warn', h('b', 'set'), h('i', info.hint || 'yes'))),
            h('td.dim', { style: { width: '40%' } }, 'Left behind by a removed server or agent. Nothing reads it.'),
            h('td.actions', rm)));
          continue;
        }
        const input = h('input', { type: 'password', autocomplete: 'off', spellcheck: false, title: info.set ? 'Enter a new value to replace this one' : 'Paste the key here', style: { width: '100%' } });
        const setBtn = h('button.small', { onclick: () => save(name, input.value, input) }, 'Set');
        const clrBtn = h('button.small.danger', { disabled: !info.set, onclick: () => { if (confirm(`Remove ${info.label || name}?`)) save(name, '', input); } }, 'Clear');
        input.addEventListener('keydown', e => { if (e.key === 'Enter') save(name, input.value, input); });
        otherBody.append(h('tr',
          h('td', h('div', info.label || name), h('div.hint.mono', name)),
          h('td', info.set ? h('span.badge', h('b', 'set'), h('i', info.hint || 'yes')) : h('span.badge.off', h('b', 'set'), h('i', 'no'))),
          h('td', { style: { width: '40%' } }, input),
          h('td.actions', setBtn, ' ', clrBtn)));
      }
    }

    async function load() {
      try {
        const [st, r] = await Promise.all([conn.request('secrets.status'), conn.request('llm.providers')]);
        providers = r.providers || [];
        status.classList.add('hidden');
        renderProviders();
        store._set('secrets', st);
      } catch (e) {
        status.classList.remove('hidden');
        status.textContent = isUnavailable(e) ? 'Key status unavailable (core not connected).' : e.message;
      }
    }

    store.watch('secrets', renderOthers);

    page.append(
      h('fieldset', h('legend', 'Model providers'),
        h('div.note', { style: { marginBottom: '8px' } },
          'Pick which provider each model uses in the General tab. Keys are stored in ', h('b', 'Windows Credential Manager'),
          ' (service “Connor”), never in settings files. Connor only shows the last four characters.'),
        status,
        providerBox),
      h('fieldset', { dataset: { sec: 'others' } }, h('legend', 'Other services'),
        h('div.gridwrap', h('table.grid',
          h('thead', h('tr', h('th', 'Service'), h('th', 'Status'), h('th', 'New value'), h('th', ''))), otherBody)),
        h('table.kv', { style: { marginTop: '8px' } }, h('tbody',
          h('tr', h('td', 'Azure Speech'), h('td', 'Azure portal → Speech service → Keys and Endpoint (key + region)')),
          h('tr', h('td', 'ElevenLabs'), h('td', 'elevenlabs.io → Profile → API key (optional)')),
          h('tr', h('td', 'Brave Search'), h('td', 'api.search.brave.com (optional, for image search)'))))),
      h('div.badgerow',
        h('span.badge', h('b', 'keys'), h('i', 'local only')),
        h('span.badge', h('b', 'vault'), h('i', 'win cred')),
        h('span.badge.off', h('b', 'cloud'), h('i', 'no sync'))));

    conn.on('hello', load);
    conn.on('secrets', st => store._set('secrets', st));     // a module added or dropped key slots
    conn.on('llm.providers', d => {
      if (!d || !d.providers) return;
      providers = d.providers;
      renderProviders();
    });
    conn.on('llm.provider.signed_in', d => {
      signingIn.delete(d.provider);
      ctx.toast(d.ok ? 'Signed in. The key is in Windows Credential Manager.' : d.error || 'Sign-in failed.', d.ok ? 'info' : 'err');
      load();
    });
    this._onShow = load;
  },

  show() { if (this._onShow) this._onShow(); },
};
