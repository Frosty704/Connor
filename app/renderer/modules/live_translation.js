// Live translation module UI: the "live_translation" card (a live subtitle box per session), the
// module section (interpreter controls + VR subtitle settings) and a VR-panel hook that shows the
// latest line in the panel's subtitle strip.
import { defineModule } from './registry.js';
import { cardKit } from '../cards.js';
import { h, clear } from '../dom.js';
import { isUnavailable } from '../ws.js';
import { ENGINE_OPTIONS, enginesTable, isLocalEngine } from '../translate_engines.js';

const { str, num } = cardKit;
const LANGS = [['', 'Auto-detect'], ['en', 'English'], ['es', 'Spanish'], ['fr', 'French'], ['de', 'German'],
  ['it', 'Italian'], ['pt', 'Portuguese'], ['nl', 'Dutch'], ['pl', 'Polish'], ['ru', 'Russian'], ['uk', 'Ukrainian'],
  ['ja', 'Japanese'], ['ko', 'Korean'], ['zh', 'Chinese'], ['ar', 'Arabic'], ['hi', 'Hindi'], ['tr', 'Turkish'], ['sv', 'Swedish']];
const opt = (v, l) => h('option', { value: v }, l ?? v);
const select = opts => h('select', opts.map(o => (Array.isArray(o) ? opt(o[0], o[1]) : opt(o))));

// ------------------------------------------------------------------ live translation card
const LT_SHOW = 80;          // transcript lines kept in the DOM
const LT_REASON = { user: 'stopped', voice: 'stopped by voice', switched: 'switched languages', error: 'stopped (error)', shutdown: 'Connor closed' };

/** Live subtitles for one interpreter session: follows interpreter.subtitle / interpreter.state
 *  for its session_id; a replayed (persisted) card shows the final transcript. */
function renderLiveTranslation(d, opts) {
  const conn = opts.conn || null;
  const sid = str(d.session_id);
  const lines = Array.isArray(d.lines) ? d.lines.map(l => ({ original: str(l && l.original), translated: str(l && l.translated) })) : [];
  const st = { running: !!d.running, lines, partial: null, busy: false, error: '',
    reason: str(d.stop_reason), earlier: (num(d.dropped) || 0) };
  const langs = `${str(d.from_lang) === 'auto' || !d.from_name ? 'Auto-detect' : str(d.from_name)} → ${str(d.to_name) || str(d.to_lang)}`;
  const where = str(d.device) || 'Listen-to device';
  const root = h('div.ltrans');
  const log = h('div.ltlog');
  const head = h('div.lthead');
  const foot = h('div.ltfoot');
  root.append(head, log, foot);
  let cardEl = null;

  const atBottom = () => log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  const line = (l, partial) => h(`div.ltline${partial ? '.ltpart' : ''}`,
    l.original ? h('div.ltorig', l.original) : null, h('div.lttr', l.translated || (partial ? '…' : '')));

  function renderHead() {
    clear(head).append(
      h(`span.lamp${st.running ? '.on' : ''}`),
      h(`span.stamp${st.running ? '.up' : ''}`, st.running ? 'Live' : 'Stopped'),
      h('span.ltlangs', langs),
      h('span.sub.ltwhere', st.running ? where : (LT_REASON[st.reason] || '')));
  }
  function renderLog() {
    const stick = atBottom();
    clear(log);
    const shown = st.lines.slice(-LT_SHOW);
    const hidden = st.earlier + st.lines.length - shown.length;
    if (hidden > 0) log.append(h('div.sub.ltmore', `${hidden} earlier line${hidden === 1 ? '' : 's'}`));
    shown.forEach(l => log.append(line(l, false)));
    if (st.running && st.partial) log.append(line(st.partial, true));
    if (!shown.length && !(st.running && st.partial)) {
      log.append(h('div.sub.ltempty', st.running ? 'Listening… subtitles appear here.' : 'Nothing was translated.'));
    }
    if (stick) log.scrollTop = log.scrollHeight;
  }
  function renderFoot() {
    clear(foot);
    if (st.error) foot.append(h('div.derr', st.error));
    if (st.running && conn) {
      foot.append(h('div.dbtns', h('button.small.danger', { disabled: st.busy, onclick: stop }, st.busy ? 'Stopping…' : 'Stop translating')));
    }
    if (cardEl) cardEl.dataset.status = st.running ? 'live' : 'stopped';
  }
  function render() { renderHead(); renderLog(); renderFoot(); }
  function markStopped(reason) {
    if (!st.running) return;
    st.running = false; st.partial = null;
    if (reason) st.reason = reason;
    render();
  }
  function stop() {
    if (!conn || st.busy) return;
    st.busy = true; st.error = ''; renderFoot();
    conn.request('interpreter.stop', {}, { timeout: 15000 })
      .catch(e => { st.error = e && e.message ? e.message : String(e); })
      .finally(() => { st.busy = false; renderFoot(); });
  }
  render();

  root._bindCard = el => {
    cardEl = el;
    el.dataset.status = st.running ? 'live' : 'stopped';
    if (!conn || !st.running) return;
    let seen = false;
    const offs = [];
    const gone = () => {
      if (el.isConnected) { seen = true; return false; }
      if (seen) { offs.forEach(f => f()); return true; }
      return false;
    };
    offs.push(conn.on('interpreter.subtitle', e => {
      if (gone() || !st.running || str(e.session_id) !== sid) return;
      const l = { original: str(e.original), translated: str(e.translated) };
      if (e.final === false) st.partial = l;
      else {
        st.partial = null;
        const last = st.lines[st.lines.length - 1];
        if (!last || last.original !== l.original || last.translated !== l.translated) st.lines.push(l);
        if (st.lines.length > 400) { st.earlier += st.lines.length - 300; st.lines.splice(0, st.lines.length - 300); }
      }
      renderLog();
    }));
    let stateEvents = 0;
    offs.push(conn.on('interpreter.state', e => {
      if (gone()) return;
      stateEvents++;
      if (!e.running && (str(e.stopped_session_id) === sid || !e.stopped_session_id)) markStopped(str(e.stop_reason));
      else if (e.running && str(e.session_id) !== sid) markStopped('switched');
    }));
    // replayed while the session is gone (restart / crash): show it as stopped. A state event
    // that arrives before this reply is newer and wins.
    Promise.resolve(conn.request('interpreter.status', {}, { timeout: 8000 })).then(s => {
      if (!stateEvents && s && (!s.running || str(s.session_id) !== sid)) markStopped(st.reason || 'shutdown');
    }).catch(() => {});
  };

  return { title: `Live translation · ${langs}`, body: root, dataset: sid ? { session: sid } : null };
}


// ------------------------------------------------------------------ module section
function section(body, m) {
  const { conn } = m;
  // ---------------------------------------------------------- live interpreter (backup controls)
  // Same session as "translate … for me" by voice: follows interpreter.state from any entry
  // point; Start while running switches languages; Stop works for either.
  const iFrom = select([['', 'Auto-detect'], ...LANGS.slice(1)]);
  const iTo = select(LANGS.slice(1));
  iTo.value = 'en';
  const iErr = h('div.note.err.hidden', { style: { marginTop: '6px' } });
  const iLamp = h('span.lamp');
  const iState = h('span.dim', 'Not running.');
  const iOrig = h('div.dim', '–');
  const iTrans = h('div', { style: { fontSize: '16px', color: 'var(--text-hi)', minHeight: '22px' } });
  let iRunning = null;          // current interpreter.state when running
  const ensureOpt = (sel, v, label) => { if (v && ![...sel.options].some(o => o.value === v)) sel.append(opt(v, label || v)); };

  function applyInterpState(s) {
    iRunning = s && s.running ? s : null;
    iLamp.className = `lamp${iRunning ? ' on' : ''}`;
    if (iRunning) {
      const from = iRunning.from_lang === 'auto' ? 'Auto-detect' : (iRunning.from_name || iRunning.from_lang);
      const by = iRunning.origin === 'voice' ? ' · started by voice' : iRunning.origin === 'vr' ? ' · started in VR' : '';
      iState.className = '';
      iState.textContent = `Running: ${from} → ${iRunning.to_name || iRunning.to_lang}${by}${iRunning.device ? ` · ${iRunning.device}` : ''}`;
      ensureOpt(iFrom, iRunning.from_lang === 'auto' ? '' : iRunning.from_lang, iRunning.from_name);
      ensureOpt(iTo, iRunning.to_lang, iRunning.to_name);
      iFrom.value = iRunning.from_lang === 'auto' ? '' : iRunning.from_lang;
      iTo.value = iRunning.to_lang;
    } else {
      iState.className = 'dim';
      iState.textContent = 'Not running.';
    }
    iStart.textContent = iRunning ? 'Switch' : 'Start';
    iStart.title = iRunning ? 'Restart with these languages' : '';
    iStop.disabled = !iRunning;
  }

  const iStart = h('button', { onclick: async () => {
    iErr.classList.add('hidden');
    iStart.disabled = true;
    iOrig.textContent = 'Starting…';
    try {
      const r = await conn.request('interpreter.start', { from_lang: iFrom.value, to_lang: iTo.value }, { timeout: 100000 });
      if (r && r.ok === false) throw new Error(r.error || 'could not start');
      iOrig.textContent = `Listening to ${(r && r.device) || 'the Listen-to device'}…`;
      iTrans.textContent = '';
      if (r && r.running) applyInterpState(r);
    } catch (e) {
      iOrig.textContent = '–';
      iErr.textContent = isUnavailable(e) ? 'The Live translation module is not running.' : e.message;
      iErr.classList.remove('hidden');
    } finally { iStart.disabled = false; }
  } }, 'Start');
  const iStop = h('button', { disabled: true, onclick: async () => {
    iStop.disabled = true;
    await conn.request('interpreter.stop').catch(() => {});
  } }, 'Stop');
  let stateEpoch = 0;          // bumps on every interpreter.state event
  conn.on('interpreter.state', s => { stateEpoch++; applyInterpState(s); });
  conn.on('interpreter.subtitle', d => {
    if (iRunning && d.session_id && d.session_id !== iRunning.session_id) return;
    iOrig.textContent = d.original || '';
    iTrans.textContent = d.translated || '';
    iTrans.style.fontStyle = d.final === false ? 'italic' : 'normal';
  });
  async function loadInterpState() {
    const epoch = stateEpoch;
    try {
      const s = await conn.request('interpreter.status', {}, { timeout: 8000 });
      if (epoch === stateEpoch) applyInterpState(s);      // a newer state event wins over this reply
    } catch { /* core not up */ }
  }

  const interpBox = h('fieldset', h('legend', 'Interpreter'),
    h('div.row.wrap', h('label', 'From:'), iFrom, h('label', 'To:'), iTo, iStart, iStop),
    h('div.row', { style: { marginTop: '6px', gap: '8px' } }, iLamp, iState),
    iErr,
    h('div.well', { style: { marginTop: '8px', background: 'var(--field)', boxShadow: 'var(--sunken)', padding: '8px 10px' } }, iOrig, iTrans),
    h('div.hint', { style: { marginTop: '6px' } },
      'Same session as asking Connor (“translate Japanese to English”, “stop translating”). Each session opens a live box in the Chat tab and on the VR panel; ',
      'final lines also go to the VRChat chatbox when the VRChat module is on. Translates the “Listen to” device (Voice tab) with the engine below.'));

  // ---------------------------------------------------------- engine (core: connor/translate)
  const ENGINE = 'modules.live_translation.engine';
  const AUTO = 'modules.live_translation.auto_languages';
  const ENGINE_NOTE = {
    azure: 'Shows translated words while someone is still talking.',
    local: 'Nothing leaves this PC. Shows the original words first, and the translation when the line ends.',
    whisper_claude: 'Whisper runs on this PC, then each line takes about a second. Shows the original words first.',
  };
  const eSel = select(ENGINE_OPTIONS);
  eSel.addEventListener('change', () => m.store.patch(ENGINE, eSel.value).catch(() => {}));
  const eAuto = h('input', { type: 'text', spellcheck: false, style: { width: '120px' }, title: 'Language codes, separated by commas' });
  eAuto.addEventListener('change', () => {
    const codes = eAuto.value.split(/[\s,]+/).map(c => c.trim().toLowerCase()).filter(Boolean);
    m.store.patch(AUTO, codes).catch(() => {});
  });
  const eAutoRow = h('div.row', eAuto, h('span.dim', 'plus the target language, when From is Auto-detect'));
  const eAutoLabel = h('label', 'Auto-detect:');
  const eNote = h('div.hint', { style: { marginTop: '8px' } });
  const eTable = enginesTable(conn);

  function renderEngine() {
    const engine = m.store.get(ENGINE) || 'azure';
    if (document.activeElement !== eSel) eSel.value = engine;
    if (document.activeElement !== eAuto) eAuto.value = (m.store.get(AUTO) || []).join(', ');
    const local = engine !== 'azure';
    [eAutoLabel, eAutoRow].forEach(e => e.classList.toggle('hidden', !local));
    eTable.choose(engine);
    eNote.textContent = (ENGINE_NOTE[isLocalEngine(engine) ? 'local' : engine] || '') + (local && ['parakeet', 'parakeet_gpu'].includes(m.store.get('stt.engine'))
      ? ' Parakeet is your speech engine, so it does the listening when From is English. For other languages and Auto-detect it can’t, so Whisper loads for the session, and uses the GPU until it stops.' : '');
  }
  m.store.watch('settings', renderEngine);

  const engineBox = h('fieldset', h('legend', 'Translation engine'),
    h('div.form',
      h('label', 'Engine:'), h('div.row', eSel),
      eAutoLabel, eAutoRow),
    eNote,
    h('div', { style: { marginTop: '8px' } }, eTable.el));


  const subsOn = h('input', { type: 'checkbox' });
  m.bind(subsOn, 'vr_subtitles');
  const SIZE = 'modules.live_translation.vr_subtitle_size';
  const subSizes = ['small', 'medium', 'large'].map(v => h('input', { type: 'radio', name: 'lt-subsize', value: v }));
  m.store.watch('settings', () => {
    const cur = m.store.get(SIZE) || 'medium';
    subSizes.forEach(r => { r.checked = r.value === cur; });
  });
  subSizes.forEach(r => r.addEventListener('change', () => { if (r.checked) m.store.patch(SIZE, r.value).catch(() => {}); }));
  const subsBox = h('fieldset', h('legend', 'VR subtitles'),
    h('div.form',
      h('label', 'Subtitles:'), h('label.check', subsOn, 'Show live subtitles in front of me in VR'),
      h('label', 'Size:'), h('div.row',
        h('label.check', subSizes[0], 'Small'), h('label.check', subSizes[1], 'Medium'), h('label.check', subSizes[2], 'Large'))),
    h('div.hint', { style: { marginTop: '8px' } }, 'Shown while the interpreter runs; fades after a few seconds of silence. How far away they float is in the Advanced tab.'));

  m.onStatus(() => {
    iStart.disabled = !m.isRunning();
    if (!m.isRunning()) applyInterpState(null);
    else loadInterpState();
  });
  m.onShow(() => { loadInterpState(); eTable.refresh(); });
  body.append(interpBox, engineBox, subsBox);
}

// ------------------------------------------------------------------ VR panel: subtitle strip
function panel(conn, { $ }) {
  let timer = null;
  const strip = () => $('subs');
  conn.on('interpreter.subtitle', d => {
    if (!strip()) return;
    strip().classList.remove('hidden');
    $('sorig').textContent = d.original || '';
    $('strans').textContent = d.translated || '';
    $('strans').classList.toggle('partial-sub', d.final === false);
    clearTimeout(timer);
    timer = setTimeout(() => strip().classList.add('hidden'), 20000);
  });
  conn.on('interpreter.stopped', () => { if (strip()) strip().classList.add('hidden'); });
  conn.on('interpreter.state', d => {
    if (d && d.running === false && strip()) { clearTimeout(timer); strip().classList.add('hidden'); }
  });
}

defineModule({
  id: 'live_translation',
  section,
  panel,
  cards: { live_translation: renderLiveTranslation },
  cardOpts: { live_translation: { label: 'live' } },
});
