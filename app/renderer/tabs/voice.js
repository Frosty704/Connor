// Voice tab: STT + TTS settings, talk mode, voice browser, ElevenLabs quota, the shared "Listen to" device.
import { h, clear, fmtDateTime } from '../dom.js';
import { bindSetting, bindRadios, enableWhen } from '../store.js';
import { isUnavailable } from '../ws.js';
import { STT_ENGINES } from '../stt_engines.js';

const LANGS = [['', 'Auto-detect'], ['en', 'English'], ['es', 'Spanish'], ['fr', 'French'], ['de', 'German'],
  ['it', 'Italian'], ['pt', 'Portuguese'], ['nl', 'Dutch'], ['pl', 'Polish'], ['ru', 'Russian'], ['uk', 'Ukrainian'],
  ['ja', 'Japanese'], ['ko', 'Korean'], ['zh', 'Chinese'], ['ar', 'Arabic'], ['hi', 'Hindi'], ['tr', 'Turkish'], ['sv', 'Swedish']];

const opt = (v, l) => h('option', { value: v }, l ?? v);
const select = (opts) => h('select', opts.map(o => (Array.isArray(o) ? opt(o[0], o[1]) : opt(o))));

/** Percent-string slider ("+0%") bound to a setting. */
function pctSlider(store, path, min, max) {
  const range = h('input', { type: 'range', min, max, step: 1 });
  const val = h('span.val');
  const fmt = v => `${v >= 0 ? '+' : ''}${v}%`;
  const parseSetting = s => { const m = /(-?\+?\d+)/.exec(String(s || '0')); return m ? parseInt(m[1], 10) : 0; };
  store.watch('settings', () => {
    const v = parseSetting(store.get(path));
    if (document.activeElement !== range) range.value = v;
    val.textContent = fmt(v);
    range.disabled = false;
  });
  range.disabled = !store.settings;
  range.addEventListener('input', () => { val.textContent = fmt(+range.value); });
  range.addEventListener('change', () => store.patch(path, fmt(+range.value)).catch(() => {}));
  range.addEventListener('dblclick', () => { range.value = 0; store.patch(path, '+0%').catch(() => {}); });
  return h('div.slider-row', range, val);
}

export default {
  id: 'voice',
  label: 'Voice',

  mount(page, ctx) {
    const { conn, store } = ctx;
    page.classList.add('page-scroll');
    let voices = { azure: null, elevenlabs: null, kokoro: null, sapi: null };
    let loadedDevices = false;
    let packs = { voices: [], builtin: [] };            // voicepacks.list: the imported character voices (the Character voices box)
    function packName(id) { const v = [...(packs.builtin || []), ...(packs.voices || [])].find(x => x.id === id); return v ? v.name : ''; }

    // ---------------------------------------------------------- recognition
    const engine = select(STT_ENGINES);
    const wLang = select(LANGS);
    const azLang = h('input', { type: 'text', style: { width: '100px' } });
    const profanity = select([['masked', 'Masked (****)'], ['removed', 'Removed'], ['raw', 'Show as spoken']]);
    bindSetting(store, profanity, 'stt.profanity');
    const inDev = select([['', 'System default']]);
    bindSetting(store, engine, 'stt.engine');
    bindSetting(store, wLang, 'stt.language');
    bindSetting(store, azLang, 'stt.azure_language', { parse: v => v.trim() || 'en-US' });
    bindSetting(store, inDev, 'stt.input_device', { parse: v => v || null, format: v => v || '' });
    const azureRows = [];
    const webRows = [];
    const parakeetRows = [];
    const pgpuRows = [];
    const localRows = [];                     // whisper and both parakeets
    const row = (label, ctl, bucket) => { const l = h('label', label); const c = h('div', ctl); if (bucket) bucket.push(l, c); return [l, c]; };
    store.watch('settings', s => {
      const eng = (s.stt && s.stt.engine) || 'whisper';
      azureRows.forEach(e => e.classList.toggle('hidden', eng !== 'azure' && eng !== 'webspeech'));     // the locale of both cloud engines
      webRows.forEach(e => e.classList.toggle('hidden', eng !== 'webspeech'));
      parakeetRows.forEach(e => e.classList.toggle('hidden', eng !== 'parakeet'));
      pgpuRows.forEach(e => e.classList.toggle('hidden', eng !== 'parakeet_gpu'));
      localRows.forEach(e => e.classList.toggle('hidden', !['whisper', 'parakeet', 'parakeet_gpu'].includes(eng)));
    });

    // Parakeet (local, CPU, English only; core: voice/stt_parakeet.py)
    const pkNote = h('div.hint', { style: { marginTop: '4px' } },
      'Parakeet runs on this PC, on the CPU, and uses no GPU memory. It hears English only: it cannot do Japanese or any other language, and turns that speech '
      + 'into English nonsense, so with another language or Auto-detect set above, Whisper is used instead and a notice says so. '
      + 'Whisper stays better with custom names and in very loud rooms.');
    parakeetRows.push(pkNote);
    const pkLamp = h('span.lamp');
    const pkText = h('span.dim', 'Checking...');
    const pkInstall = h('button.small.hidden', { onclick: () => installParakeet() }, 'Install model');
    const pkGpu = h('div.dim.hidden', { style: { marginTop: '2px' } });
    let pkInfo = null, pkProgress = null;
    function renderParakeet() {
      const st = pkInfo || {};
      const sizes = `about ${st.disk_mb || 630} MB of disk, ${st.gpu_mb || 0} GPU memory`;
      let text, lamp = '';
      if (pkProgress && pkProgress.stage !== 'done' && pkProgress.stage !== 'error') text = `Installing: ${pkProgress.message || ''}`;
      else if (pkProgress && pkProgress.stage === 'error') { text = `Install failed: ${pkProgress.message}`; lamp = ' err'; }
      else if (!pkInfo) text = 'Status unavailable';
      else if (!st.installed) { text = `Model not installed (about ${st.download_mb || 500} MB download, ${sizes}) - Whisper is used until then`; lamp = ' err'; }
      else if (st.error) { text = `Failed: ${st.error} - Whisper is used for now`; lamp = ' err'; }
      else if (!st.english) { text = `Installed (${sizes}), but the language is not English - Whisper is used`; lamp = ' warn'; }
      else if (st.loaded) { text = `Loaded on the CPU, ${st.threads} threads (${sizes})`; lamp = ' on'; }
      else { text = `Installed (${sizes}) - loads when needed`; lamp = ' warn'; }
      pkText.textContent = text;
      pkLamp.className = 'lamp' + lamp;
      const busy = !!(st.installing || (pkProgress && !['done', 'error'].includes(pkProgress.stage)));
      pkInstall.classList.toggle('hidden', !!st.installed && !busy);
      pkInstall.disabled = busy;
      pkInstall.textContent = busy ? 'Installing...' : 'Install model';
      const held = !!(st.selected && st.active && st.whisper_loaded);
      pkGpu.classList.toggle('hidden', !held);
      pkGpu.textContent = held ? 'Whisper is still on the GPU: a running feature in another language needs it (live translation or the chatbox). It leaves when that stops.' : '';
    }
    async function loadParakeet() {
      try { pkInfo = await conn.request('parakeet.status', {}, { timeout: 5000 }); } catch { pkInfo = null; }
      renderParakeet();
    }
    async function installParakeet() {
      pkProgress = { stage: 'check', message: 'starting' };
      renderParakeet();
      try { await conn.request('parakeet.install', {}, { timeout: 10000 }); }
      catch (e) { pkProgress = { stage: 'error', message: String(e && e.message || e) }; renderParakeet(); }
    }
    conn.on('parakeet.status', st => { pkInfo = Object.assign({}, pkInfo || {}, st); renderParakeet(); });
    conn.on('parakeet.install', p => { pkProgress = p; renderParakeet(); if (p && (p.stage === 'done' || p.stage === 'error')) loadParakeet(); });
    store.watch('settings', s => { if (s.stt && s.stt.engine === 'parakeet') loadParakeet(); });

    // Parakeet on the GPU (local, English only, a separate process; core: voice/parakeet_gpu.py)
    const pgNote = h('div.hint', { style: { marginTop: '4px' } },
      'Parakeet GPU runs on this PC in a separate process. Faster, and light on the CPU, which suits VR and games. English only. '
      + 'Weaker in crowded noise, and it has no custom word list: only the spelling correction after recognition uses your words.');
    pgpuRows.push(pgNote);
    const pgLamp = h('span.lamp');
    const pgText = h('span.dim', 'Checking...');
    const pgInstall = h('button.small.hidden', { onclick: () => installParakeetGpu() }, 'Install');
    const pgCost = h('div.dim', { style: { marginTop: '2px' } });
    const pgHeld = h('div.dim.hidden', { style: { marginTop: '2px' } });
    const pgLive = h('input', { type: 'checkbox' });
    bindSetting(store, pgLive, 'stt.parakeet_gpu_preview');
    let pgInfo = null, pgProgress = null;
    function renderParakeetGpu() {
      const st = pgInfo || {};
      const next = st.fallback || 'Whisper';
      let text, lamp = '';
      if (pgProgress && pgProgress.stage !== 'done' && pgProgress.stage !== 'error') text = `Installing: ${pgProgress.message || ''}`;
      else if (pgProgress && pgProgress.stage === 'error') { text = `Install failed: ${pgProgress.message}`; lamp = ' err'; }
      else if (!pgInfo) text = 'Status unavailable';
      else if (!st.installed) { text = `Not installed (about ${((st.download_mb || 3000) / 1000).toFixed(1)} GB download) - ${next} is used until then`; lamp = ' err'; }
      else if (st.error) { text = `Failed: ${st.error} - ${next} is used, and it tries the GPU again every few minutes`; lamp = ' err'; }
      else if (!st.english) { text = 'Installed, but the language is not English - Whisper is used'; lamp = ' warn'; }
      else if (st.loaded) { text = 'Loaded on the GPU'; lamp = ' on'; }
      else if (st.asleep) { text = 'Idle: GPU memory given back, it returns on the next request'; lamp = ' warn'; }
      else { text = 'Installed - loads when needed'; lamp = ' warn'; }
      pgText.textContent = text;
      pgLamp.className = 'lamp' + lamp;
      pgCost.textContent = `About ${((st.disk_mb || 1320) / 1000).toFixed(1)} GB of disk, up to ${((st.gpu_mb || 1700) / 1000).toFixed(1)} GB of GPU memory. A separate process, which reserves 7 to ${st.system_gb || 9} GB of system memory while loaded.`;
      const busy = !!(st.installing || (pgProgress && !['done', 'error'].includes(pgProgress.stage)));
      pgInstall.classList.toggle('hidden', !!st.installed && !busy);
      pgInstall.disabled = busy;
      pgInstall.textContent = busy ? 'Installing...' : 'Install';
      const held = !!(st.selected && st.active && st.whisper_loaded);
      pgHeld.classList.toggle('hidden', !held);
      pgHeld.textContent = held ? 'Whisper is also on the GPU: a running feature in another language needs it (live translation or the chatbox). It leaves when that stops.' : '';
    }
    async function loadParakeetGpu() {
      try { pgInfo = await conn.request('parakeet_gpu.status', {}, { timeout: 5000 }); } catch { pgInfo = null; }
      renderParakeetGpu();
    }
    async function installParakeetGpu() {
      pgProgress = { stage: 'check', message: 'starting' };
      renderParakeetGpu();
      try { await conn.request('parakeet_gpu.install', {}, { timeout: 10000 }); }
      catch (e) { pgProgress = { stage: 'error', message: String(e && e.message || e) }; renderParakeetGpu(); }
    }
    conn.on('parakeet_gpu.status', st => { pgInfo = Object.assign({}, pgInfo || {}, st); renderParakeetGpu(); });
    conn.on('parakeet_gpu.install', p => { pgProgress = p; renderParakeetGpu(); if (p && (p.stage === 'done' || p.stage === 'error')) loadParakeetGpu(); });
    store.watch('settings', s => { if (s.stt && s.stt.engine === 'parakeet_gpu') loadParakeetGpu(); });

    // browser engine (Web Speech API in a hidden Chrome for Testing; core: voice/stt_webspeech.py)
    const wsNote = h('div.hint', { style: { marginTop: '4px' } },
      'Browser speech: a hidden Chrome for Testing recognizes speech with the Web Speech API. It is free, but the audio is processed by the '
      + 'browser vendor\'s cloud service (Google). Connor records the microphone selected below itself and sends only speech: while '
      + 'push-to-talk is held, or when local voice detection hears someone talking (continuous and voice-activated modes).');
    webRows.push(wsNote);
    const wsLamp = h('span.lamp');
    const wsText = h('span.dim', 'Checking...');
    const wsInstall = h('button.small.hidden', { onclick: () => installWebspeech() }, 'Install browser');
    let wsInfo = null, wsProgress = null;
    function renderWebspeech() {
      const st = wsInfo || {};
      let text, lamp = '';
      if (wsProgress && wsProgress.stage !== 'done' && wsProgress.stage !== 'error') text = `Installing: ${wsProgress.message || ''}`;
      else if (!wsInfo) text = 'Status unavailable';
      else if (!st.installed) { text = 'Browser not installed (Chrome for Testing, about 200 MB download, 460 MB on disk) - Whisper is used until then'; lamp = ' err'; }
      else if (st.last_error) { text = `Chrome for Testing ${st.version} - error: ${st.last_error}`; lamp = ' err'; }
      else if (st.running) { text = `Chrome for Testing ${st.version} - running (${st.language || 'en-US'})`; lamp = ' on'; }
      else { text = `Chrome for Testing ${st.version} - starts when needed`; lamp = ' warn'; }
      if (wsProgress && wsProgress.stage === 'error') { text = `Install failed: ${wsProgress.message}`; lamp = ' err'; }
      wsText.textContent = text;
      wsLamp.className = 'lamp' + lamp;
      const busy = !!(st.installing || (wsProgress && !['done', 'error'].includes(wsProgress.stage)));
      wsInstall.classList.toggle('hidden', !!st.installed && !busy);
      wsInstall.disabled = busy;
      wsInstall.textContent = busy ? 'Installing...' : 'Install browser';
    }
    async function loadWebspeech() {
      try { wsInfo = await conn.request('webspeech.status', {}, { timeout: 5000 }); } catch { wsInfo = null; }
      renderWebspeech();
    }
    async function installWebspeech() {
      wsProgress = { stage: 'check', message: 'starting' };
      renderWebspeech();
      try { await conn.request('webspeech.install', {}, { timeout: 10000 }); }
      catch (e) { wsProgress = { stage: 'error', message: String(e && e.message || e) }; renderWebspeech(); }
    }
    conn.on('webspeech.status', st => { wsInfo = Object.assign({}, wsInfo || {}, st); renderWebspeech(); });
    conn.on('webspeech.install', p => { wsProgress = p; renderWebspeech(); if (p && (p.stage === 'done' || p.stage === 'error')) loadWebspeech(); });
    store.watch('settings', s => { if (s.stt && s.stt.engine === 'webspeech' && !wsInfo) loadWebspeech(); });

    const sttBox = h('fieldset', h('legend', 'Speech recognition'),
      h('div.form',
        ...row('Engine:', engine),
        ...row('Language:', wLang, localRows),
        ...row('Locale:', h('div.row', azLang, h('span.dim', 'e.g. en-US, for Azure and the browser')), azureRows),
        ...row('Browser:', h('div.row', wsLamp, wsText, wsInstall), webRows),
        ...row('Parakeet:', h('div.col', { style: { gap: '2px' } }, h('div.row', pkLamp, pkText, pkInstall), pkGpu), parakeetRows),
        ...row('Parakeet GPU:', h('div.col', { style: { gap: '2px' } }, h('div.row', pgLamp, pgText, pgInstall), pgCost, pgHeld), pgpuRows),
        ...row('Live text:', h('div.col', { style: { gap: '2px' } }, h('label.check', pgLive, 'Show words as you talk'),
          h('div.hint', 'It uses extra GPU while you talk, and words may change as you go. What Connor acts on is still the full text when you finish.')), pgpuRows),
        ...row('Profanity:', profanity),
        ...row('Microphone:', h('div.row', inDev, h('button.small', { title: 'Look for newly plugged-in devices', onclick: () => refreshDevices(true) }, 'Refresh')))),
      h('div.hint', { style: { marginTop: '8px' } }, 'Whisper runs on this PC. Azure streams audio to Microsoft and shows words as you speak. The profanity filter applies to Azure only (Whisper is unaffected); a running live translation picks it up on its next start. The Whisper model and device, and the timing of a pause, are in the Advanced tab.'),
      wsNote, pkNote, pgNote);
    store.watch('settings', s => webRows.forEach(e => e.classList.toggle('hidden', !(s.stt && s.stt.engine === 'webspeech'))));
    store.watch('settings', s => {
      const eng = s.stt && s.stt.engine;
      parakeetRows.forEach(e => e.classList.toggle('hidden', eng !== 'parakeet'));
      pgpuRows.forEach(e => e.classList.toggle('hidden', eng !== 'parakeet_gpu'));
      localRows.forEach(e => e.classList.toggle('hidden', !['whisper', 'parakeet', 'parakeet_gpu'].includes(eng)));
    });


    // ---------------------------------------------------------- voice activation (wake word)
    const MODE_LABEL = { hold: 'Push-to-talk (hold)', toggle: 'Toggle (press to start / stop)',
      continuous: 'Continuous (one request per press)', wake: 'Voice activated (wake word)' };
    const MODE_NOTE = { hold: 'Listens while the key or button is held, like a walkie-talkie.',
      toggle: 'Press once to start, again to stop. One question per press.',
      continuous: 'Press once and speak: the pause ends your request, one request per press. Press again to cancel. You can talk over the reply.',
      wake: 'Always listening, but Connor only hears what follows the wake word. The key activates without it.' };
    const wMode = select(Object.entries(MODE_LABEL));
    bindSetting(store, wMode, 'hotkeys.talk_mode');
    const wModeNote = h('div.hint', { style: { marginTop: '2px' } });
    const wWord = h('input', { type: 'text', style: { width: '170px' }, spellcheck: false });
    bindSetting(store, wWord, 'stt.wake_word', { parse: v => String(v).trim() });
    const wPrompt = select([['same', 'Same engine'], ['azure', 'Azure (only after the wake word)']]);
    bindSetting(store, wPrompt, 'stt.wake_prompt_engine');
    const wDetector = select([['transcription', 'Transcription (the speech engine listens)'], ['microwakeword', 'microWakeWord (a small model, no transcription check)']]);
    bindSetting(store, wDetector, 'stt.wake_detector');
    const wDetectorNote = h('div.note.hidden', { style: { marginTop: '4px' } });
    const wDetectorHint = h('div.hint.hidden', { style: { marginTop: '2px' } },
      'microWakeWord wakes by itself. Nothing is transcribed before it fires, it answers about 0.7 s sooner, and it uses about 1 % of a core. '
      + 'Around talking, expect about 5 false wakes an hour, and whatever is said next then goes to Connor as a request, and to Azure if Azure recognizes it. '
      + 'It catches about 6 in 10 of a bare “Connor” and 19 in 20 of “Hey Connor”. '
      + 'The name at the end of a sentence (“what time is it, Connor”) is not caught. '
      + 'It knows only these two, and it was tested on synthetic voices, not yours. The cutoff is in the Advanced tab.');
    const wLamp = h('span.lamp');
    const wState = h('span.dim', '');
    const wNote = h('div.note.err.hidden', { style: { marginTop: '6px' } });
    const wakeRows = [];
    const bargeRows = [];                     // continuous and wake: the other modes never hear you over a reply
    let azureKey = false;
    const wakeWordOf = s => ((s.stt && s.stt.wake_word) || (s.general && s.general.assistant_name) || 'Connor').trim();
    function renderWake() {
      const s = store.settings || {}, st = store.state || {};
      const mode = s.hotkeys && s.hotkeys.talk_mode;
      const on = mode === 'wake';
      wModeNote.textContent = MODE_NOTE[mode] || '';
      wakeRows.forEach(e => e.classList.toggle('hidden', !on));
      bargeRows.forEach(e => e.classList.toggle('hidden', !['continuous', 'wake'].includes(mode)));
      const aOpt = wPrompt.querySelector('option[value="azure"]');
      if (aOpt) { aOpt.disabled = !azureKey; aOpt.textContent = 'Azure (only after the wake word)' + (azureKey ? '' : ' - add a key first'); }
      const ws = st.wake || 'off';
      wLamp.className = 'lamp' + (ws === 'active' ? ' on' : ws === 'waiting' ? ' warn' : ws === 'blocked' ? ' err' : '');
      const picked = on && s.stt && s.stt.wake_detector === 'microwakeword';
      const blocked = on && ws === 'blocked';
      wDetectorHint.classList.toggle('hidden', !picked);
      wDetectorNote.textContent = picked && !blocked ? (st.wake_note || '') : '';
      wDetectorNote.classList.toggle('hidden', !wDetectorNote.textContent);
      const by = st.wake_detector === 'microwakeword' ? ' (microWakeWord)' : '';
      wState.textContent = { waiting: `Waiting for "${wakeWordOf(s)}"${by}`, active: 'Activated - listening to your request',
        blocked: 'Blocked', off: on ? 'Starting.' : 'Off' }[ws] || ws;
      wNote.classList.toggle('hidden', !blocked);
      wNote.textContent = blocked ? (st.wake_note || 'Voice activation can’t run with these settings.') : '';
    }
    store.watch('settings', renderWake);
    store.watch('state', renderWake);
    async function loadSecrets() {
      try { const r = await conn.request('secrets.status'); azureKey = !!(r && r.azure_speech_key && r.azure_speech_key.set && r.azure_speech_region && r.azure_speech_region.set); }
      catch { azureKey = false; }
      renderWake();
    }
    conn.on('secrets', r => { azureKey = !!(r && r.azure_speech_key && r.azure_speech_key.set && r.azure_speech_region && r.azure_speech_region.set); renderWake(); });

    const bargeIn = h('input', { type: 'checkbox' });
    bindSetting(store, bargeIn, 'stt.barge_in');
    const wakeHint = h('div.hint', { style: { marginTop: '8px' } },
      'Voice activated: the microphone stays open, but Connor only receives what you say after the wake word - '
      + 'everything before it stays inside the speech recognizer (never shown, logged, stored or sent anywhere). '
      + 'Say the wake word and your request in one go, or the wake word, a pause, then the request. '
      + 'With Azure for the request, only the audio after the wake word is sent, so Azure time is used per activation. '
      + 'The Talk key / button activates without the wake word.');
    wakeRows.push(wakeHint);
    const wakeBox = h('fieldset', h('legend', 'Listening mode'),
      h('div.form',
        ...row('Mode:', h('div.col', { style: { gap: '2px' } }, wMode, wModeNote)),
        ...row('Wake word:', h('div.row', wWord, h('span.dim', 'empty = the assistant\u2019s name')), wakeRows),
        ...row('Detection method:', h('div.col', { style: { gap: '2px' } }, wDetector, wDetectorNote, wDetectorHint), wakeRows),
        ...row('Recognize the request with:', wPrompt, wakeRows),
        ...row('Status:', h('div.row', wLamp, wState), wakeRows),
        ...row('Barge-in:', h('div.col', { style: { gap: '2px' } }, h('label.check', bargeIn, 'Talking over Connor stops its speech'),
          h('div.hint', 'It may react to Connor’s own voice on speakers; headphones are the most reliable. How easily it triggers is in the Advanced tab.')), bargeRows)),
      wNote,
      h('div.hint', { style: { marginTop: '8px' } }, 'Applies to the hotkey, the Talk button and the VR controller binding. The timing of a pause is in the Advanced tab.'),
      h('div.row', { style: { marginTop: '6px' } },
        h('span.hint', 'Which keys: Advanced tab, Bindings.'),
        h('button.small', { onclick: () => ctx.switchTab('bindings') }, 'Bindings…')),
      wakeHint);

    // ---------------------------------------------------------- custom words (dictionary)
    const wordsTa = h('textarea', { rows: 5, spellcheck: false, style: { width: '100%', resize: 'vertical', font: '12px/1.4 var(--mono)' } });
    bindSetting(store, wordsTa, 'stt.custom_words', {
      parse: v => [...new Set(String(v).split(/\r?\n/).map(s => s.trim()).filter(Boolean))],
      format: v => (Array.isArray(v) ? v.join('\n') : ''),
    });
    const wordsAuto = h('input', { type: 'checkbox' });
    bindSetting(store, wordsAuto, 'stt.custom_words_auto');
    const autoPreview = h('div.dim', { style: { marginTop: '4px', wordBreak: 'break-word' } }, '–');
    const wordsParakeet = h('div.hint.hidden', { style: { marginTop: '6px' } },
      'Parakeet is not biased toward these words. Only the spelling correction after recognition uses them.');
    store.watch('settings', s => wordsParakeet.classList.toggle('hidden', !(s.stt && ['parakeet', 'parakeet_gpu'].includes(s.stt.engine))));
    let wordsTimer = null;
    async function refreshAutoWords() {
      try {
        const r = await conn.request('stt.words', {}, { timeout: 5000 });
        const auto = (r && r.auto) || [];
        autoPreview.textContent = !r.auto_enabled ? 'Automatic names are off.'
          : auto.length ? `Also included: ${auto.join(', ')}` : 'No automatic names yet (set your name / Discord friends).';
      } catch { autoPreview.textContent = 'Automatic names: unavailable (core not connected).'; }
    }
    store.watch('settings', () => { clearTimeout(wordsTimer); wordsTimer = setTimeout(refreshAutoWords, 300); });

    const wordsBox = h('fieldset', h('legend', 'Custom words (names)'),
      wordsTa,
      h('label.check', { style: { marginTop: '6px' } }, wordsAuto, 'Also include my name, the assistant’s name and Discord friends (+ aliases)'),
      autoPreview,
      h('div.hint', { style: { marginTop: '6px' } },
        'One name or word per line. Recognition is biased toward these spellings (Azure phrase list, Whisper hotwords), and near-misses (a name split into two words, one letter off) are corrected to your spelling.'),
      wordsParakeet);

    // ---------------------------------------------------------- output
    const enabled = h('input', { type: 'checkbox' });
    bindSetting(store, enabled, 'tts.enabled');
    const TTS_PROVIDERS = [['azure', 'Azure'], ['elevenlabs', 'ElevenLabs'], ['kokoro', 'Kokoro (free, on this PC)'], ['sapi', 'Windows voices'],
      ['pocket', 'Pocket (free, on this PC)'], ['gptsovits', 'GPT-SoVITS (free, NVIDIA GPU)']];
    const CHARACTER = ['pocket', 'gptsovits'];           // their voices are the imported voice packages: the Character voices box lists them, the browser doesn’t
    const radios = TTS_PROVIDERS.map(([v]) => h('input', { type: 'radio', name: 'tts-provider', value: v }));
    bindRadios(store, radios, 'tts.provider');
    const curVoice = h('span.kbd', { style: { minWidth: '0' } }, '–');
    const styleSel = select([['', '(default)']]);
    bindSetting(store, styleSel, 'tts.azure_style');
    const volume = h('input', { type: 'range', min: 0, max: 150, step: 5 });
    const volVal = h('span.val');
    store.watch('settings', s => {
      const v = Math.round(((s.tts && s.tts.volume) ?? 1) * 100);
      if (document.activeElement !== volume) volume.value = v;
      volVal.textContent = `${v}%`;
      const t = s.tts || {};
      updateCurVoice();
      refreshStyles();
      renderVoices();
    });
    volume.addEventListener('input', () => { volVal.textContent = `${volume.value}%`; });
    volume.addEventListener('change', () => store.patch('tts.volume', +volume.value / 100).catch(() => {}));
    const outDev = select([['', 'System default']]);
    bindSetting(store, outDev, 'tts.output_device', { parse: v => v || null, format: v => v || '' });

    const thinkBox = h('input', { type: 'checkbox' });
    bindSetting(store, thinkBox, 'tts.thinking_sound');
    const thinkChk = h('label.check', { title: 'A soft loop while Connor works on an answer' }, thinkBox, 'Play a soft loop while Connor works on an answer');
    // the thinking loop needs Sounds on too (voice/service.py), so the two sit together
    const sounds = h('input', { type: 'checkbox' });
    bindSetting(store, sounds, 'general.sound_effects');
    const soundsOn = s => !!(s.general && s.general.sound_effects);
    const thinkWhy = enableWhen(store, soundsOn, [thinkBox], 'Off while Sounds is off.');
    const rate = pctSlider(store, 'tts.rate', -50, 50);
    const azureOnly = enableWhen(store, s => !(s.tts && ['elevenlabs', 'pocket', 'gptsovits'].includes(s.tts.provider)),
      [rate.querySelector('input')], 'ElevenLabs, Pocket and GPT-SoVITS have no style or rate.');
    azureOnly.classList.add('full');

    // test line: what the settings above sound like
    const testText = h('input', { type: 'text', value: 'Hello, this is Connor. Testing one, two, three.', style: { flex: '1', minWidth: '0' } });
    const testErr = h('div.note.err.hidden', { style: { marginTop: '6px' } });
    const testRow = h('div.row', testText,
      h('button', { onclick: async () => {
        testErr.classList.add('hidden');
        try { await conn.request('tts.speak', { text: testText.value }, { timeout: 30000 }); }
        catch (e) { testErr.textContent = isUnavailable(e) ? 'Speech is unavailable (voice service not running).' : e.message; testErr.classList.remove('hidden'); }
      } }, 'Speak'),
      h('button', { onclick: () => conn.request('tts.stop').catch(() => {}) }, 'Stop'));

    // who really speaks: the choice may have no key, or not be installed (core: voice/speech.py FALLBACKS)
    const speakingWith = h('span', '–');
    let ttsStatus = null;
    const SAYS = { azure: 'Azure', elevenlabs: 'ElevenLabs', kokoro: 'Kokoro', sapi: 'a Windows voice', pocket: 'Pocket', gptsovits: 'GPT-SoVITS' };
    const WHY = { azure: 'Azure has no key', elevenlabs: 'ElevenLabs has no key or voice', kokoro: 'Kokoro isn’t installed or can’t start',
      sapi: 'the Windows voices aren’t available', pocket: 'Pocket isn’t installed, or its voice can’t be used',
      gptsovits: 'GPT-SoVITS isn’t installed or isn’t ready, its voice can’t be used, or it is turned off while SteamVR is connected' };
    function renderSpeaking() {
      const st = ttsStatus;
      let text = '–';
      if (st) {
        if (st.enabled === false) text = 'Nobody: spoken replies are off';
        else if (!st.speaking_with) text = 'Nobody: nothing can speak, replies stay text';
        else if (st.speaking_with === st.chosen) text = SAYS[st.speaking_with] || st.speaking_with;
        else text = `${SAYS[st.speaking_with] || st.speaking_with}, because ${WHY[st.chosen] || `${st.chosen} can’t speak`}`;
      }
      speakingWith.textContent = text;
    }
    let ttsAsked = 0;
    async function loadTtsStatus() {
      const mine = ++ttsAsked;                    // only the newest answer counts: they can arrive out of order
      let st = null;
      try { st = await conn.request('tts.status', {}, { timeout: 5000 }); } catch { /* shown as unknown */ }
      if (mine !== ttsAsked) return;
      ttsStatus = st;
      renderSpeaking();
    }
    conn.on('tts.status', st => { ttsStatus = st; renderSpeaking(); });
    let ttsKey = '';
    store.watch('settings', s => {                // another provider or muting changes who speaks: ask again
      const t = (s && s.tts) || {};
      const key = `${t.provider}|${t.enabled}`;
      if (key !== ttsKey) { ttsKey = key; loadTtsStatus(); }
    });
    const sapiSel = select([['', 'Windows default']]);
    bindSetting(store, sapiSel, 'tts.sapi_voice');
    const sapiRow = [h('label', 'Windows voice:'), h('div', sapiSel)];
    /** The list of one provider for an inline picker: it doesn't touch the voice browser's table. */
    async function fetchVoices(provider, refresh = false) {
      try {
        const r = await conn.request('voices.list', { provider, refresh }, { timeout: 30000 });
        voices[provider] = (r && r.voices) || [];
        return r || {};
      } catch (e) { return { voices: [], error: isUnavailable(e) ? 'Voice list unavailable (core not connected).' : String(e && e.message || e) }; }
    }
    function fillSapi() {
      const cur = store.get('tts.sapi_voice') || '';
      const list = voices.sapi || [];
      clear(sapiSel).append(opt('', 'Windows default'), ...list.map(v => opt(v.id, v.name)));
      if (cur && !list.some(v => v.id === cur)) sapiSel.append(opt(cur, 'A voice that is no longer installed'));
      sapiSel.value = cur;
    }
    store.watch('settings', s => {
      const on = !!(s.tts && s.tts.provider === 'sapi');
      sapiRow.forEach(e => e.classList.toggle('hidden', !on));
      if (on && !voices.sapi) fetchVoices('sapi').then(fillSapi);
      else if (on) fillSapi();
    });

    const ttsBox = h('fieldset', h('legend', 'Speech output'),
      h('div.form',
        h('label', 'Voice replies:'), h('label.check', enabled, 'Speak answers out loud'),
        h('label', 'Provider:'), h('div.row.wrap', ...TTS_PROVIDERS.map(([, label], i) => h('label.check', radios[i], label))),
        h('label', 'Speaking with:'), speakingWith,
        h('label', 'Current voice:'), curVoice,
        ...sapiRow,
        h('label', 'Style:'), styleSel,
        h('label', 'Rate:'), rate,
        azureOnly,
        h('label', 'Volume:'), h('div.slider-row', volume, volVal),
        h('label', 'Speakers:'), h('div.row', outDev, h('button.small', { title: 'Look for newly plugged-in devices', onclick: () => refreshDevices(true) }, 'Refresh')),
        h('label', 'Sounds:'), h('label.check', sounds, 'Play listening, done and chatbox sound effects'),
        h('label', 'Thinking sound:'), h('div.col', { style: { gap: '2px' } }, thinkChk, thinkWhy),
        h('label', 'Test:'), testRow),
      testErr,
      h('div.hint', { style: { marginTop: '8px' } }, 'Double-click a slider to reset it. Style applies to Azure voices that support it. Rate also sets the speed of Kokoro and the Windows voices. Pitch and when the thinking sound starts are in the Advanced tab. Test uses the current provider, voice, style, rate and output device. If the one you picked can’t speak, the next one does: Kokoro if it is installed, then the Windows voices.'));

    // ---------------------------------------------------------- voice browser
    const vProvider = select(TTS_PROVIDERS.filter(([v]) => !CHARACTER.includes(v)).map(([v, l]) => [v, l.replace(/ \(.*\)$/, '')]));
    const vLocale = select([['', 'All locales']]);
    const vGender = select([['', 'Any gender'], ['Female', 'Female'], ['Male', 'Male'], ['Neutral', 'Neutral']]);
    const vSearch = h('input', { type: 'search', title: 'Name or style', style: { width: '140px' } });
    const vRefresh = h('button.small', { onclick: () => loadVoices(vProvider.value, true) }, 'Refresh');
    const previewText = h('input', { type: 'text', title: 'Optional: what a preview says', style: { flex: '1', minWidth: '160px' } });
    const vCount = h('span.dim');
    const tbody = h('tbody');
    const vTable = h('div.gridwrap.voices-table',
      h('table.grid', h('thead', h('tr', h('th', 'Name'), h('th', 'Locale'), h('th', 'Gender'), h('th', 'Styles'), h('th', ''))), tbody));
    const vStatus = h('div.unavailable.hidden');
    [vLocale, vGender].forEach(e => e.addEventListener('change', renderVoices));
    vSearch.addEventListener('input', renderVoices);
    vProvider.addEventListener('change', () => { vLocale.value = ''; loadVoices(vProvider.value); });

    const browserBox = h('details.fold', h('summary', 'Voice browser'),
      h('div.voices-filter', h('label', 'Provider:'), vProvider, vLocale, vGender, h('label', 'Find:'), vSearch, vRefresh, vCount),
      h('div.voices-filter', h('label', 'Say:'), previewText),
      vStatus, vTable);

    function voiceName(provider, id) {
      const list = voices[provider];
      const v = list && list.find(x => x.id === id);
      return v && v.name;
    }

    // ElevenLabs voices are opaque ids; show the saved / looked-up display name instead.
    let resolving = false;
    function updateCurVoice() {
      const t = (store.settings && store.settings.tts) || {};
      if (t.provider === 'kokoro') { const n = voiceName('kokoro', t.kokoro_voice); curVoice.textContent = n ? `${n} (${t.kokoro_voice})` : (t.kokoro_voice || 'af_heart'); return; }
      if (t.provider === 'sapi') { curVoice.textContent = voiceName('sapi', t.sapi_voice) || (t.sapi_voice ? 'A voice that is no longer installed' : 'Windows default'); return; }
      if (t.provider === 'pocket') { curVoice.textContent = packName(t.pocket_voice || 'builtin:alba') || 'A voice that isn’t imported'; return; }
      if (t.provider === 'gptsovits') { curVoice.textContent = t.gptsovits_voice ? (packName(t.gptsovits_voice) || 'A voice that isn’t imported') : '(none chosen)'; return; }
      if (t.provider !== 'elevenlabs') { curVoice.textContent = t.azure_voice || '–'; return; }
      const id = t.elevenlabs_voice_id;
      if (!id) { curVoice.textContent = '(none chosen)'; return; }
      const name = voiceName('elevenlabs', id) || t.elevenlabs_voice_name;
      curVoice.textContent = name || 'loading voice name…';
      curVoice.title = id;
      if (!voices.elevenlabs && !resolving) resolveNames();
      else if (name && name !== t.elevenlabs_voice_name) store.patch('tts.elevenlabs_voice_name', name).catch(() => {});
    }

    async function resolveNames() {
      resolving = true;
      try {
        const r = await conn.request('voices.list', { provider: 'elevenlabs' }, { timeout: 30000 });
        voices.elevenlabs = (r && r.voices) || [];
      } catch { /* leave as-is; fallback text below */ }
      resolving = false;
      const t = (store.settings && store.settings.tts) || {};
      if (!voiceName('elevenlabs', t.elevenlabs_voice_id) && !t.elevenlabs_voice_name) {
        curVoice.textContent = t.elevenlabs_voice_id || '(none chosen)';
      }
      updateCurVoice();
      if (vProvider.value === 'elevenlabs') { fillLocales(); renderVoices(); }
    }

    async function loadVoices(provider, refresh = false) {
      vStatus.classList.add('hidden');
      if (voices[provider] && !refresh) { fillLocales(); renderVoices(); return; }
      clear(tbody).append(h('tr', h('td', { colspan: 5, class: 'dim' }, 'Loading voices…')));
      try {
        const r = await conn.request('voices.list', { provider, refresh }, { timeout: 30000 });
        voices[provider] = (r && r.voices) || [];
        fillLocales();
        renderVoices();
        refreshStyles();
        updateCurVoice();
        if (r && r.error && !voices[provider].length) { vStatus.classList.remove('hidden'); vStatus.textContent = r.error; }
      } catch (e) {
        clear(tbody);
        vStatus.classList.remove('hidden');
        vStatus.textContent = isUnavailable(e) ? 'Voice list unavailable (core not connected or voice service not running).' : `Could not load voices: ${e.message}`;
        vCount.textContent = '';
      }
    }

    function fillLocales() {
      const list = voices[vProvider.value] || [];
      const cur = vLocale.value;
      const locales = [...new Set(list.map(v => v.locale).filter(Boolean))].sort();
      clear(vLocale).append(opt('', 'All locales'), ...locales.map(l => opt(l)));
      if (locales.includes(cur)) vLocale.value = cur;
      else {
        const pref = (store.settings && store.settings.stt && store.settings.stt.azure_language) || 'en-US';
        if (locales.includes(pref) && list.length > 60) vLocale.value = pref;
      }
    }

    function renderVoices() {
      const provider = vProvider.value;
      const list = voices[provider];
      if (!list) return;
      const q = vSearch.value.trim().toLowerCase();
      const loc = vLocale.value, gen = vGender.value;
      const t = (store.settings && store.settings.tts) || {};
      const current = { azure: t.azure_voice, elevenlabs: t.elevenlabs_voice_id, kokoro: t.kokoro_voice, sapi: t.sapi_voice }[provider];
      const rows = list.filter(v => (!loc || v.locale === loc)
        && (!gen || String(v.gender || '').toLowerCase() === gen.toLowerCase())
        && (!q || `${v.name} ${v.id} ${(v.styles || []).join(' ')}`.toLowerCase().includes(q)));
      const shown = rows.slice(0, 300);
      vCount.textContent = `${rows.length} of ${list.length} voices${rows.length > shown.length ? ' (first 300 shown)' : ''}`;
      clear(tbody);
      if (!shown.length) tbody.append(h('tr', h('td', { colspan: 5, class: 'dim' }, 'No voices match.')));
      for (const v of shown) {
        const styles = v.styles || [];
        tbody.append(h(`tr${v.id === current ? '.current' : ''}`,
          h('td.name', v.name || v.id, v.id === current ? h('span.dim', '  (in use)') : null),
          h('td', v.locale || ''),
          h('td', v.gender || ''),
          h('td.styles', { title: styles.join(', ') }, styles.length ? `${styles.length}: ${styles.slice(0, 4).join(', ')}${styles.length > 4 ? '…' : ''}` : '–'),
          h('td.actions',
            h('button.small', { onclick: e => preview(v, e.currentTarget) }, 'Preview'), ' ',
            h('button.small', { disabled: v.id === current, onclick: () => use(v) }, 'Use'))));
      }
    }

    async function preview(v, btn) {
      btn.disabled = true;
      try {
        const data = { provider: v.provider || vProvider.value, voice_id: v.id };
        if (previewText.value.trim()) data.text = previewText.value.trim();
        if (store.get('tts.azure_style') && (v.styles || []).includes(store.get('tts.azure_style'))) data.style = store.get('tts.azure_style');
        await conn.request('voices.preview', data, { timeout: 30000 });
        vStatus.classList.add('hidden');
      } catch (e) {
        vStatus.classList.remove('hidden');
        vStatus.textContent = isUnavailable(e) ? 'Preview unavailable (voice service not running).' : `Preview failed: ${e.message}`;
      } finally { btn.disabled = false; }
    }

    function use(v) {
      const provider = v.provider || vProvider.value;
      const patch = provider === 'azure' ? { tts: { provider: 'azure', azure_voice: v.id } }
        : provider === 'kokoro' ? { tts: { provider: 'kokoro', kokoro_voice: v.id } }
          : provider === 'sapi' ? { tts: { provider: 'sapi', sapi_voice: v.id } }
            : { tts: { provider: 'elevenlabs', elevenlabs_voice_id: v.id, elevenlabs_voice_name: v.name || '' } };
      if (provider === 'azure' && store.get('tts.azure_style') && !(v.styles || []).includes(store.get('tts.azure_style'))) patch.tts.azure_style = '';
      store.patchMany(patch).catch(() => {});
    }

    function refreshStyles() {
      const id = store.get('tts.azure_voice');
      const v = (voices.azure || []).find(x => x.id === id);
      const cur = store.get('tts.azure_style') || '';
      const styles = (v && v.styles) || [];
      clear(styleSel).append(opt('', '(default)'), ...styles.map(s => opt(s)));
      if (cur && !styles.includes(cur)) styleSel.append(opt(cur));
      styleSel.value = cur;
      styleSel.disabled = !store.settings || store.get('tts.provider') !== 'azure';
    }

    // ---------------------------------------------------------- ElevenLabs
    const maxChars = h('input', { type: 'number', min: 0, max: 5000, step: 20 });
    bindSetting(store, maxChars, 'tts.elevenlabs_max_chars', { parse: v => (isFinite(+v) && +v >= 0 ? Math.round(+v) : undefined) });
    const qMeter = h('div.meter', h('div', { style: { width: '0%' } }));
    const qText = h('span.dim', 'No quota information yet.');
    store.watch('quota', q => {
      if (!q || q.provider && q.provider !== 'elevenlabs') return;
      const used = Number(q.used) || 0, limit = Number(q.limit) || 0;
      const pct = limit ? Math.min(100, (used / limit) * 100) : 0;
      qMeter.firstChild.style.width = `${pct}%`;
      qMeter.className = 'meter' + (pct > 90 ? ' err' : pct > 75 ? ' warn' : '');
      qText.textContent = `${used.toLocaleString()} / ${limit.toLocaleString()} characters${q.resets_at ? ` · resets ${fmtDateTime(q.resets_at)}` : ''}`;
    });

    const elBox = h('fieldset', h('legend', 'ElevenLabs'),
      h('div.form',
        h('label', 'Quota saver:'), h('div.row', h('span', 'Azure speaks replies longer than'), maxChars, h('span.dim', 'characters (0: ElevenLabs speaks every reply)')),
        h('label', 'Usage:'), h('div.col', qMeter, qText)),
      h('div.hint', { style: { marginTop: '6px' } }, 'ElevenLabs bills by the character. When it fails or its quota runs out, Azure speaks instead. The model is in the Advanced tab.'));
    store.watch('settings', s => elBox.classList.toggle('hidden', !(s.tts && s.tts.provider === 'elevenlabs')));

    // ---------------------------------------------------------- Kokoro: a free voice on this PC (core: voice/tts_kokoro.py, kokoro_install.py)
    const kkLamp = h('span.lamp');
    const kkText = h('span.dim', 'Checking...');
    const kkMeter = h('div.meter.hidden', { style: { width: '220px' } }, h('div', { style: { width: '0%' } }));
    const kkInstall = h('button', { onclick: () => askKokoro('install') }, 'Install Kokoro');
    const kkRemove = h('button.small.hidden', { onclick: () => askKokoro('remove') }, 'Remove');
    const kkVoice = select([['af_heart', 'Heart']]);
    bindSetting(store, kkVoice, 'tts.kokoro_voice');
    const kkTry = h('button', { onclick: () => tryKokoro() }, 'Try');
    const kkErr = h('div.note.err.hidden', { style: { marginTop: '6px' } });
    const kkVoiceRow = [h('label', 'Voice:'), h('div.row', kkVoice, kkTry)];
    let kkInfo = null, kkProgress = null, kkJob = '';
    const KK_NO_PYTHON = 'Kokoro doesn’t run on this version of Python yet. Connor’s other voices still work.';
    const mb = n => (n >= 1000 ? `${(n / 1000).toFixed(1)} GB` : `${n} MB`);
    const kkCosts = st => `about ${mb(st.download_mb || 370)} to download, about ${mb(st.disk_mb || 450)} on disk (${mb(st.need_free_mb || 800)} free while it installs), `
      + `the CPU only, no GPU, and about ${mb(st.ram_mb || 1300)} of memory while it speaks`;
    function renderKokoro() {
      const st = kkInfo || {};
      const running = !!(kkProgress && !['done', 'error'].includes(kkProgress.stage));
      const busy = !!(st.busy || running);
      let text, lamp = '';
      if (running) text = `${kkJob === 'remove' ? 'Removing' : 'Installing'}: ${kkProgress.message || ''}`;
      else if (kkProgress && kkProgress.stage === 'error') { text = `${kkJob === 'remove' ? 'Removal' : 'Install'} failed: ${kkProgress.message}`; lamp = ' err'; }
      else if (!kkInfo) text = 'Status unavailable';
      else if (st.busy) text = st.busy === 'remove' ? 'Removing...' : 'Installing...';
      else if (!st.installed && st.supported === false) { text = KK_NO_PYTHON; lamp = ' warn'; }
      else if (!st.installed) { text = `Not installed: ${kkCosts(st)}. Until then Connor speaks with another voice.`; lamp = ' warn'; }
      else if (st.error) { text = `${st.error}`; lamp = ' err'; }
      else if (st.loaded) { text = `Installed and loaded: about ${mb(st.ram_mb || 1300)} of memory in use, on the CPU only (no GPU). It lets go of the memory after 10 minutes of silence.`; lamp = ' on'; }
      else { text = `Installed (about ${mb(st.disk_mb || 450)} on disk, CPU only). It loads when it first speaks, using about ${mb(st.ram_mb || 1300)} of memory, and lets go after 10 minutes of silence.`; lamp = ' on'; }
      kkText.textContent = text;
      kkLamp.className = 'lamp' + lamp;
      const pct = kkProgress && typeof kkProgress.percent === 'number' ? Math.max(0, Math.min(100, kkProgress.percent)) : 0;
      kkMeter.classList.toggle('hidden', !running);
      kkMeter.firstChild.style.width = `${pct}%`;
      const installed = !!st.installed;
      kkInstall.classList.toggle('hidden', installed);
      kkInstall.disabled = busy || (kkInfo && (st.supported === false || st.pinned === false));
      kkInstall.title = kkInfo && st.supported === false ? KK_NO_PYTHON
        : kkInfo && st.pinned === false ? 'This copy of Connor can’t check the Kokoro files yet, so it won’t install them.' : '';
      kkRemove.classList.toggle('hidden', !installed);
      kkRemove.disabled = busy;
      kkVoiceRow.forEach(e => e.classList.toggle('hidden', !installed));
      kkTry.disabled = busy;
    }
    async function loadKokoro() {
      try { kkInfo = await conn.request('kokoro.status', {}, { timeout: 5000 }); } catch { kkInfo = null; }
      renderKokoro();
      if (kkInfo && kkInfo.installed && !voices.kokoro) fillKokoro(await fetchVoices('kokoro'));
    }
    /** The picker: grouped by language, a voice's own name and its gender. */
    function fillKokoro(r) {
      const list = voices.kokoro || [];
      const cur = store.get('tts.kokoro_voice') || 'af_heart';
      const groups = new Map();
      for (const v of list) { if (!groups.has(v.language)) groups.set(v.language, []); groups.get(v.language).push(v); }
      clear(kkVoice).append(...[...groups].map(([lang, vs]) => h('optgroup', { label: lang }, vs.map(v => opt(v.id, `${v.name} (${v.gender})`)))));
      if (!list.some(v => v.id === cur)) kkVoice.append(opt(cur, cur));
      kkVoice.value = cur;
      updateCurVoice();
      if (r && r.error && !list.length) { kkErr.textContent = r.error; kkErr.classList.remove('hidden'); }
    }
    function askKokoro(what) {
      const st = kkInfo || {};
      const ok = what === 'install'
        ? confirm(`Install Kokoro?\n\nSize: ${kkCosts(st)}. Everything goes into the Connor folder.\n\n`
          + 'Licences: the voice model is Kokoro-82M (Apache-2.0) and the code that runs it, kokoro-onnx, is MIT. The install also fetches '
          + 'phonemizer and espeak-ng (both GPL-3.0) from the internet onto this PC. Connor doesn’t ship them.')
        : confirm(`Remove Kokoro?\n\nThis deletes about ${mb(st.disk_mb || 450)} from the Connor folder. Installing it again downloads it again. `
          + 'Until then Connor speaks with another voice.');
      if (ok) runKokoro(what);
    }
    async function runKokoro(what) {
      kkJob = what;
      kkErr.classList.add('hidden');
      kkProgress = { stage: 'check', percent: 0, message: 'starting' };
      renderKokoro();
      try { await conn.request(what === 'install' ? 'kokoro.install' : 'kokoro.remove', {}, { timeout: 10000 }); }
      catch (e) { kkProgress = { stage: 'error', percent: 0, message: isUnavailable(e) ? 'Connor’s voice service isn’t running.' : String(e && e.message || e) }; renderKokoro(); }
    }
    async function tryKokoro() {
      kkErr.classList.add('hidden');
      kkTry.disabled = true;
      kkTry.textContent = 'Loading...';
      try {
        const r = await conn.request('voices.preview', { provider: 'kokoro', voice_id: kkVoice.value }, { timeout: 90000 });
        if (r && r.ok === false) throw new Error(r.error || 'It couldn’t speak.');
      } catch (e) {
        kkErr.textContent = isUnavailable(e) ? 'Speech is unavailable (voice service not running).' : e.message;
        kkErr.classList.remove('hidden');
      } finally { kkTry.disabled = false; kkTry.textContent = 'Try'; }
    }
    /** Installed with nothing else able to speak: it becomes the choice. A working Azure or ElevenLabs stays. */
    function useKokoroIfNothingElse() {
      const st = ttsStatus;
      if (st && st.available && st.chosen !== 'kokoro' && !st.available[st.chosen]) store.patch('tts.provider', 'kokoro').catch(() => {});
    }
    conn.on('kokoro.status', st => {
      const was = kkInfo;
      kkInfo = Object.assign({}, kkInfo || {}, st);
      if (was && was.installed !== kkInfo.installed) voices.kokoro = null;      // another set of files: ask again
      renderKokoro();
      if (kkInfo.installed && !voices.kokoro) fetchVoices('kokoro').then(fillKokoro);
      if (kkJob === 'install' && kkInfo.installed && !kkInfo.busy) { kkJob = ''; useKokoroIfNothingElse(); }
    });
    conn.on('kokoro.install', p => {
      kkProgress = p;
      renderKokoro();
      if (p && (p.stage === 'done' || p.stage === 'error')) loadKokoro();
    });
    store.watch('settings', () => { renderKokoro(); });

    const kkBox = h('fieldset', h('legend', 'Kokoro: a free voice on this PC'),
      h('div.form',
        h('label', 'Status:'), h('div.col', { style: { gap: '4px' } }, h('div.row', kkLamp, kkText), kkMeter),
        h('label', ''), h('div.row', kkInstall, kkRemove),
        ...kkVoiceRow),
      kkErr,
      h('div.hint', { style: { marginTop: '6px' } },
        'A natural-sounding voice that runs on this PC: no account, no key, nothing sent anywhere, no cost per word. Pick Kokoro as the provider above to use it; '
        + 'the Rate slider sets its speed. If it can’t speak, the Windows voices do.'),
      h('div.hint', { style: { marginTop: '6px' } },
        'Licences: the Kokoro-82M voice model is Apache-2.0 and kokoro-onnx, which runs it, is MIT. Installing also downloads phonemizer and espeak-ng '
        + '(both GPL-3.0) from the internet onto this PC. Connor doesn’t ship them.'));

    // ---------------------------------------------------------- Pocket: free character voices on this PC (core: voice/tts_pocket.py, pocket_install.py)
    const ptLamp = h('span.lamp');
    const ptText = h('span.dim', 'Checking...');
    const ptMeter = h('div.meter.hidden', { style: { width: '220px' } }, h('div', { style: { width: '0%' } }));
    const ptInstall = h('button', { onclick: () => askPocket('install') }, 'Install Pocket');
    const ptRemove = h('button.small.hidden', { onclick: () => askPocket('remove') }, 'Remove');
    const ptTry = h('button.hidden', { title: 'Speaks a sentence with the voice chosen for Pocket (the built-in one until you import another)', onclick: () => tryPocket() }, 'Try');
    const ptErr = h('div.note.err.hidden', { style: { marginTop: '6px' } });
    let ptInfo = null, ptProgress = null, ptJob = '';
    const PT_NO_PYTHON = 'Pocket doesn’t run on this version of Python yet (it needs 3.11 to 3.13). Connor’s other voices still work.';
    const PT_NO_PINS = 'This copy of Connor can’t check the Pocket files yet, so it won’t install them.';
    const ptCosts = st => `about ${mb(st.download_mb || 430)} to download (the model, one built-in voice and Pocket’s own Python folder), about ${mb(st.disk_mb || 1200)} on disk (${mb(st.need_free_mb || 2000)} free while it installs), `
      + `the CPU only, no GPU, and about ${mb(st.ram_mb || 1000)} of memory while it is loaded`;
    function renderPocket() {
      const st = ptInfo || {};
      const running = !!(ptProgress && !['done', 'error'].includes(ptProgress.stage));
      const busy = !!(st.busy || running);
      let text, lamp = '';
      if (running) text = `${ptJob === 'remove' ? 'Removing' : 'Installing'}: ${ptProgress.message || ''}`;
      else if (ptProgress && ptProgress.stage === 'error') { text = `${ptJob === 'remove' ? 'Removal' : 'Install'} failed: ${ptProgress.message}`; lamp = ' err'; }
      else if (!ptInfo) text = 'Status unavailable';
      else if (st.busy) text = st.busy === 'remove' ? 'Removing...' : 'Installing...';
      else if (!st.installed && st.supported === false) { text = PT_NO_PYTHON; lamp = ' warn'; }
      else if (!st.installed) { text = `Not installed: ${ptCosts(st)}. Until then Connor speaks with another voice.`; lamp = ' warn'; }
      else if (st.error) { text = `${st.error}`; lamp = ' err'; }
      else if (st.loading) { text = 'Installed. Starting it now: loading takes several seconds.'; lamp = ' warn'; }
      else if (st.loaded) { text = `Installed and loaded: about ${mb(st.ram_mb || 1000)} of memory in use, on the CPU only (no GPU). It lets go of the memory after 10 minutes of silence.`; lamp = ' on'; }
      else { text = `Installed (about ${mb(st.disk_mb || 1200)} on disk, CPU only). It loads when it first speaks, which takes several seconds and about ${mb(st.ram_mb || 1000)} of memory, and lets go after 10 minutes of silence.`; lamp = ' on'; }
      ptText.textContent = text;
      ptLamp.className = 'lamp' + lamp;
      const pct = ptProgress && typeof ptProgress.percent === 'number' ? Math.max(0, Math.min(100, ptProgress.percent)) : 0;
      ptMeter.classList.toggle('hidden', !running);
      ptMeter.firstChild.style.width = `${pct}%`;
      const installed = !!st.installed;
      ptInstall.classList.toggle('hidden', installed);
      ptInstall.disabled = busy || (ptInfo && (st.supported === false || st.pinned === false));
      ptInstall.title = ptInfo && st.supported === false ? PT_NO_PYTHON : ptInfo && st.pinned === false ? PT_NO_PINS : '';
      ptRemove.classList.toggle('hidden', !installed);
      ptRemove.disabled = busy;
      ptTry.classList.toggle('hidden', !installed);
      ptTry.disabled = busy;
    }
    async function loadPocket() {
      try { ptInfo = await conn.request('pocket.status', {}, { timeout: 5000 }); } catch { ptInfo = null; }
      renderPocket();
    }
    function askPocket(what) {
      const st = ptInfo || {};
      const ok = what === 'install'
        ? confirm(`Install Pocket?\n\nSize: ${ptCosts(st)}. Everything goes into the Connor folder.\n\n`
          + 'Pocket TTS is by Kyutai: the code is MIT and the model is CC-BY-4.0, with a notice on the model card that forbids misuse. The install also fetches '
          + 'PyTorch, NumPy and other Python packages (BSD, MIT and similar licences) onto this PC. Connor doesn’t ship them. No account or login is used.\n\n'
          + 'Making a voice is done in the trainer app, not here.')
        : confirm(`Remove Pocket?\n\nThis deletes about ${mb(st.disk_mb || 1200)} from the Connor folder (its model files and its Python folder). Voices you imported stay. `
          + 'Installing it again downloads it again. Until then Connor speaks with another voice.');
      if (ok) runPocket(what);
    }
    async function runPocket(what) {
      ptJob = what;
      ptErr.classList.add('hidden');
      ptProgress = { stage: 'check', percent: 0, message: 'starting' };
      renderPocket();
      try { await conn.request(what === 'install' ? 'pocket.install' : 'pocket.remove', {}, { timeout: 10000 }); }
      catch (e) { ptProgress = { stage: 'error', percent: 0, message: isUnavailable(e) ? 'Connor’s voice service isn’t running.' : String(e && e.message || e) }; renderPocket(); }
    }
    async function tryPocket() {
      ptErr.classList.add('hidden');
      ptTry.disabled = true;
      ptTry.textContent = 'Loading...';
      try {
        const r = await conn.request('voices.preview', { provider: 'pocket', voice_id: store.get('tts.pocket_voice') || 'builtin:alba' }, { timeout: 90000 });
        if (r && r.ok === false) throw new Error(r.error || 'It couldn’t speak.');
      } catch (e) {
        ptErr.textContent = isUnavailable(e) ? 'Speech is unavailable (voice service not running).' : e.message;
        ptErr.classList.remove('hidden');
      } finally { ptTry.disabled = false; ptTry.textContent = 'Try'; }
    }
    conn.on('pocket.status', st => { ptInfo = Object.assign({}, ptInfo || {}, st); renderPocket(); });
    conn.on('pocket.install', p => {
      ptProgress = p;
      renderPocket();
      if (p && (p.stage === 'done' || p.stage === 'error')) loadPocket();
    });
    store.watch('settings', () => { renderPocket(); });

    const ptBox = h('fieldset', h('legend', 'Pocket: character voices on this PC'),
      h('div.form',
        h('label', 'Status:'), h('div.col', { style: { gap: '4px' } }, h('div.row', ptLamp, ptText), ptMeter),
        h('label', ''), h('div.row', ptInstall, ptRemove, ptTry)),
      ptErr,
      h('div.hint', { style: { marginTop: '6px' } },
        'The engine for character voices that run on this PC: no account, no key, nothing sent anywhere, no cost per word. It speaks the voices you import in the Character voices box, '
        + 'and its built-in Alba voice until you choose another. Pick Pocket as the provider above to use it. Rate and pitch don’t apply to it. Making a voice is done in the trainer app, not here. '
        + 'If it can’t speak, Kokoro does, then the Windows voices.'),
      h('div.hint', { style: { marginTop: '6px' } },
        'Pocket TTS by Kyutai: the code is MIT and the model is CC-BY-4.0, with a notice that forbids misuse. Installing also downloads PyTorch, NumPy and other Python packages '
        + 'onto this PC, into a Python folder of its own (Connor’s own Python is never touched). Connor doesn’t ship any of it.'));

    // ---------------------------------------------------------- Character voices: voice packages from the trainer app (core: voice/voicepack.py)
    const ENGINE_NAME = { pocket: 'Pocket', gptsovits: 'GPT-SoVITS' };
    let cvLoaded = false;
    const cvBody = h('tbody');
    const cvTable = h('div.gridwrap', { style: { maxHeight: '190px' } }, h('table.grid',
      h('thead', h('tr', h('th', 'Name'), h('th', 'Engine'), h('th', 'Size'), h('th', 'Status'), h('th', ''))), cvBody));
    const cvPath = h('input', { type: 'text', spellcheck: false, title: 'A folder whose name ends in .connorvoice', style: { flex: '1', minWidth: '160px' }, dataset: { field: 'voice-folder' } });
    const cvChoose = ctx.bridge && ctx.bridge.openFile ? h('button.small', { onclick: async () => {
      const p = await ctx.bridge.openFile([], { title: 'Choose a voice folder (its name ends in .connorvoice)', directory: true });
      if (p) cvPath.value = p;
    } }, 'Choose…') : null;
    const cvImport = h('button', { onclick: () => importPack() }, 'Import');
    const cvMsg = h('div.note.hidden', { style: { marginTop: '6px' }, dataset: { note: 'voice-import' } });
    const cvPocket = select([['builtin:alba', 'Alba (built in)']]);
    const cvGsv = select([['', 'None chosen']]);
    bindSetting(store, cvPocket, 'tts.pocket_voice', { format: v => v || 'builtin:alba', label: () => 'A voice that isn’t imported' });
    bindSetting(store, cvGsv, 'tts.gptsovits_voice', { label: () => 'A voice that isn’t imported' });
    const cvInVr = h('input', { type: 'checkbox', dataset: { field: 'gptsovits-in-vr' } });
    bindSetting(store, cvInVr, 'tts.gptsovits_in_vr');
    const cvTry = which => h('button.small', { onclick: e => tryPack(which, e.currentTarget) }, 'Try');
    const sizeText = v => (v.mb >= 1000 ? `${(v.mb / 1000).toFixed(1)} GB` : `${Math.max(0.1, v.mb).toFixed(1)} MB`);
    function showMsg(text, level = 'err') {
      cvMsg.textContent = text || '';
      cvMsg.className = `note${level === 'err' ? ' err' : ''}${text ? '' : ' hidden'}`;
    }
    function renderPacks() {
      clear(cvBody);
      const list = packs.voices || [];
      if (!list.length) cvBody.append(h('tr', h('td', { colspan: 5, class: 'dim' }, 'No character voices imported yet.')));
      for (const v of list) {
        const status = v.problem || ((v.used_by || []).length ? `Used by ${v.used_by.join(' and ')}` : 'Ready');
        cvBody.append(h('tr', { dataset: { voice: v.id }, class: v.problem ? 'dim' : '' },
          h('td.name', v.name), h('td', ENGINE_NAME[v.engine] || '–'), h('td', sizeText(v)), h(`td${v.problem ? '.dim' : ''}`, status),
          h('td.actions', h('button.small', { onclick: () => removePack(v) }, 'Remove'))));
      }
      const fill = (sel, path, first, engine) => {
        const cur = store.get(path) || first[0][0];
        clear(sel).append(...first.map(([id, name]) => opt(id, name)),
          ...list.filter(v => v.engine === engine).map(v => {
            const o = opt(v.id, v.problem ? `${v.name} (can’t be used: ${v.problem})` : v.name);
            o.disabled = !!v.problem;
            return o;
          }));
        if (cur && ![...sel.options].some(o => o.value === cur)) sel.append(opt(cur, 'A voice that isn’t imported'));
        sel.value = cur;
      };
      fill(cvPocket, 'tts.pocket_voice', [['builtin:alba', 'Alba (built in)']], 'pocket');
      fill(cvGsv, 'tts.gptsovits_voice', [['', 'None chosen']], 'gptsovits');
      updateCurVoice();
    }
    let packsAsked = 0;
    async function loadPacks() {
      const mine = ++packsAsked;                      // only the newest answer counts: they can arrive out of order
      let got;
      try { got = await conn.request('voicepacks.list', {}, { timeout: 10000 }); } catch { got = { voices: [], builtin: [] }; }
      if (mine !== packsAsked) return;
      packs = got;
      cvLoaded = true;
      renderPacks();
    }
    async function importPack() {
      const path = cvPath.value.trim();
      showMsg('');
      if (!path) { showMsg('Choose a voice folder first: its name ends in .connorvoice.'); return; }
      let info;
      try { info = await conn.request('voicepacks.inspect', { path }, { timeout: 20000 }); }
      catch (e) { showMsg(isUnavailable(e) ? 'Importing is unavailable (voice service not running).' : String(e && e.message || e)); return; }
      if (!info || info.ok === false) { showMsg((info && info.error) || 'That isn’t a voice Connor can use.'); return; }
      let q = `Import ${info.name}?\n\nIt is a ${ENGINE_NAME[info.engine] || info.engine} voice. About ${sizeText(info)} is copied into the Connor folder (data\\voices) and checked there. Nothing is sent anywhere.`;
      if (info.exists) q += `\n\nA voice with this id is already imported (${info.exists_name}). Importing replaces it.`;
      if (info.engine === 'gptsovits') q += '\n\nA GPT-SoVITS voice contains model files that can run code. Import only a voice you made or one from someone you trust. Connor checks the files before it keeps them, and refuses any it can’t read as plain model data.';
      q += '\n\nMaking a voice is done in the trainer app, not here.';
      if (!confirm(q)) return;
      cvImport.disabled = true;
      cvImport.textContent = 'Importing...';
      try {
        const r = await conn.request('voicepacks.import', { path, replace: !!info.exists }, { timeout: 300000 });
        if (r && r.ok) { cvPath.value = ''; showMsg(`Imported ${r.voice.name}.`, 'ok'); await loadPacks(); }
        else showMsg((r && r.error) || 'The import failed.');
      } catch (e) { showMsg(isUnavailable(e) ? 'Importing is unavailable (voice service not running).' : String(e && e.message || e)); }
      finally { cvImport.disabled = false; cvImport.textContent = 'Import'; }
    }
    async function removePack(v) {
      const using = (v.used_by || []).length ? `\n\nIt is chosen in ${v.used_by.join(' and ')}. Until another is picked there, the next voice that can speak does.` : '';
      if (!confirm(`Remove ${v.name}?\n\nThis deletes its folder from the Connor folder (${sizeText(v)}). Importing it again needs the original folder.${using}`)) return;
      showMsg('');
      try {
        const r = await conn.request('voicepacks.remove', { id: v.id }, { timeout: 30000 });
        if (r && r.ok === false) showMsg(r.error || 'It couldn’t be removed.');
        else await loadPacks();
      } catch (e) { showMsg(isUnavailable(e) ? 'Removing is unavailable (voice service not running).' : String(e && e.message || e)); }
    }
    async function tryPack(which, btn) {
      const id = which === 'pocket' ? (cvPocket.value || 'builtin:alba') : cvGsv.value;
      showMsg('');
      if (!id) { showMsg('Pick a GPT-SoVITS voice first.'); return; }
      btn.disabled = true;
      try {
        const r = await conn.request('voices.preview', { provider: which, voice_id: id }, { timeout: 90000 });
        if (r && r.ok === false) throw new Error(r.error || 'It couldn’t speak.');
      } catch (e) { showMsg(isUnavailable(e) ? 'Speech is unavailable (voice service not running).' : e.message); }
      finally { btn.disabled = false; }
    }
    conn.on('voicepacks.changed', r => { if (r && r.voices) { packsAsked++; packs = r; cvLoaded = true; renderPacks(); } });
    let cvPicks = '';
    store.watch('settings', () => {           // a pick changed on the Voice tab: the list says where each voice is chosen, so it is asked again
      if (!cvLoaded) return;
      const sure = (store.confirmed && store.confirmed.tts) || {};      // what the core has applied: asked after that, not on the optimistic edit
      const key = `${sure.pocket_voice}|${sure.gptsovits_voice}`;
      if (key !== cvPicks) { cvPicks = key; loadPacks(); } else renderPacks();
    });

    const cvBox = h('fieldset', { dataset: { sec: 'character-voices' } }, h('legend', 'Character voices'),
      h('div.hint', { style: { marginBottom: '6px' } },
        'A character voice is a folder whose name ends in .connorvoice, made by the trainer app: Connor doesn’t make voices. Import one here, then pick it below. '
        + 'It is copied into the Connor folder (data\\voices) and is never part of a release. A Pocket voice is about 20 MB on disk, a GPT-SoVITS voice about 300 MB. '
        + 'The engines are installed in their own boxes: Pocket on the CPU, GPT-SoVITS on an NVIDIA GPU.'),
      cvTable,
      h('div.form', { style: { marginTop: '6px' } },
        h('label', 'Voice folder:'), h('div.row', cvPath, cvChoose, cvImport),
        h('label', 'Pocket voice:'), h('div.row', cvPocket, cvTry('pocket')),
        h('label', 'GPT-SoVITS voice:'), h('div.row', cvGsv, cvTry('gptsovits')),
        h('label', 'In VR:'), h('div.col', { style: { gap: '2px' } },
          h('label.check', cvInVr, 'GPT-SoVITS speaks while SteamVR is connected'),
          h('div.hint', 'On by default. GPT-SoVITS holds about 1.9 GB of video memory while it is loaded, and what it costs in VR frame time hasn’t been measured. '
            + 'Off: while SteamVR is connected, the Pocket voice speaks instead (a Voices tab voice can pick its own under In VR), or the next voice that can.'))),
      cvMsg,
      h('div.hint', { style: { marginTop: '6px' } }, 'Pick Pocket or GPT-SoVITS as the provider above to use these. A voice that fails its checks stays listed, greyed, with the reason, and can’t speak. Rate and pitch don’t apply to either engine.'));

    // ---------------------------------------------------------- GPT-SoVITS: character voices on an NVIDIA GPU (core: voice/tts_gptsovits.py, gptsovits_install.py)
    const gsLamp = h('span.lamp');
    const gsText = h('span.dim', 'Checking...');
    const gsMeter = h('div.meter.hidden', { style: { width: '220px' } }, h('div', { style: { width: '0%' } }));
    const gsInstall = h('button', { onclick: () => askGsv('install') }, 'Install GPT-SoVITS');
    const gsRemove = h('button.small.hidden', { onclick: () => askGsv('remove') }, 'Remove');
    const gsFolder = h('span.dim', { dataset: { field: 'gptsovits-folder' } });
    const gsOwn = h('button.small.hidden', { onclick: () => useGsvFolder('') }, 'Use Connor’s own');
    const gsPath = h('input', { type: 'text', spellcheck: false, title: 'The folder that holds an existing GPT-SoVITS install: it has a .connor-gptsovits.json file',
      style: { flex: '1', minWidth: '160px' }, dataset: { field: 'gptsovits-path' } });
    const gsChoose = ctx.bridge && ctx.bridge.openFile ? h('button.small', { onclick: async () => {
      const p = await ctx.bridge.openFile([], { title: 'Choose the folder that holds the GPT-SoVITS install', directory: true });
      if (p) gsPath.value = p;
    } }, 'Choose…') : null;
    const gsUse = h('button.small', { onclick: () => {
      if (!gsPath.value.trim()) { gsErr.textContent = 'Choose the folder that holds the install first.'; gsErr.classList.remove('hidden'); return; }
      useGsvFolder(gsPath.value.trim());
    } }, 'Use this folder');
    const gsErr = h('div.note.err.hidden', { style: { marginTop: '6px' }, dataset: { note: 'gptsovits' } });
    let gsInfo = null, gsProgress = null, gsJob = '';
    const gbs = n => `${(n / 1000).toFixed(1).replace(/\.0$/, '')} GB`;
    const GS_NO_GPU = 'GPT-SoVITS needs an NVIDIA graphics card, and this PC doesn’t have one Connor can find. Pocket speaks on the CPU instead.';
    const gsCosts = st => `${gbs(st.download_mb || 8185)} to download, ${gbs(st.disk_mb || 14100)} on disk (about ${gbs(st.need_free_mb || 23000)} free while it installs), `
      + `an NVIDIA graphics card, and about ${gbs(st.gpu_mb || 1900)} of video memory while it speaks`;
    function renderGsv() {
      const st = gsInfo || {};
      const running = !!(gsProgress && !['done', 'error'].includes(gsProgress.stage));
      const busy = !!(st.busy || running);
      const own = st.own !== false;
      let text, lamp = '';
      if (running) text = `${gsJob === 'remove' ? 'Removing' : 'Installing'}: ${gsProgress.message || ''}`;
      else if (gsProgress && gsProgress.stage === 'error') { text = `${gsJob === 'remove' ? 'Removal' : 'Install'} failed: ${gsProgress.message}`; lamp = ' err'; }
      else if (!gsInfo) text = 'Status unavailable';
      else if (st.busy) text = st.busy === 'remove' ? 'Removing...' : 'Installing...';
      else if (!st.installed && st.supported === false) { text = st.unsupported || GS_NO_GPU; lamp = ' warn'; }
      else if (!st.installed && !own) { text = 'There is no GPT-SoVITS install in the folder you chose. Choose another folder, or use Connor’s own.'; lamp = ' warn'; }
      else if (!st.installed) { text = `Not installed: ${gsCosts(st)}. Until then Connor speaks with another voice.`; lamp = ' warn'; }
      else if (st.error) { text = st.error; lamp = ' err'; }
      else if (st.vr_blocked) { text = 'Switched off while SteamVR is connected, because In VR (in Character voices) is off. The Pocket voice speaks instead, or the next voice that can.'; lamp = ' warn'; }
      else if (st.loading) { text = 'Loading, which takes about 15 seconds. Another voice speaks until it is ready.'; lamp = ' warn'; }
      else if (st.loaded) { text = `Loaded: about ${gbs(st.gpu_mb || 1900)} of video memory in use. It stops and gives the memory back after 10 minutes without speech.`; lamp = ' on'; }
      else {
        text = `Installed${own ? ` (about ${gbs(st.disk_mb || 14100)} on disk)` : ''}. It loads when GPT-SoVITS is the chosen voice or you start to talk, which takes about 15 seconds `
          + `and uses about ${gbs(st.gpu_mb || 1900)} of video memory, and it stops after 10 minutes without speech.`;
        lamp = ' on';
      }
      gsText.textContent = text;
      gsLamp.className = 'lamp' + lamp;
      const pct = gsProgress && typeof gsProgress.percent === 'number' ? Math.max(0, Math.min(100, gsProgress.percent)) : 0;
      gsMeter.classList.toggle('hidden', !running);
      gsMeter.firstChild.style.width = `${pct}%`;
      const installed = !!st.installed;
      gsInstall.classList.toggle('hidden', installed);
      gsInstall.disabled = busy || (gsInfo && (st.supported === false || st.pinned === false || !own));
      gsInstall.title = !gsInfo ? '' : st.supported === false ? (st.unsupported || GS_NO_GPU)
        : st.pinned === false ? 'This copy of Connor can’t check the GPT-SoVITS files yet, so it won’t install them.'
          : !own ? 'Connor is using a folder you chose. Choose Use Connor’s own first.' : '';
      gsRemove.classList.toggle('hidden', !(installed && own));
      gsRemove.disabled = busy;
      gsFolder.textContent = !gsInfo ? '' : own ? 'Connor’s own, in the Connor folder (tools\\gpt-sovits)' : st.folder;
      gsUse.disabled = busy;
      if (gsChoose) gsChoose.disabled = busy;
      gsOwn.classList.toggle('hidden', own);
      gsOwn.disabled = busy;
    }
    async function loadGsv() {
      try { gsInfo = await conn.request('gptsovits.status', {}, { timeout: 5000 }); } catch { gsInfo = null; }
      renderGsv();
    }
    function askGsv(what) {
      const st = gsInfo || {};
      const ok = what === 'install'
        ? confirm(`Install GPT-SoVITS?\n\nSize: ${gsCosts(st)}. Everything goes into the Connor folder (tools\\gpt-sovits); nothing is installed anywhere else.\n\n`
          + 'It downloads the GPT-SoVITS v2Pro package from Hugging Face and checks it against a fixed checksum before it unpacks it. '
          + 'Licences: GPT-SoVITS is MIT. The package also carries its own Python, PyTorch and pretrained models under their own licences, which Connor hasn’t audited, and Connor doesn’t ship any of it.\n\n'
          + 'Making a voice is done in the trainer app, not here.')
        : confirm(`Remove GPT-SoVITS?\n\nThis deletes about ${gbs(st.disk_mb || 14100)} from the Connor folder (tools\\gpt-sovits). Your imported voices stay. `
          + `Installing it again downloads ${gbs(st.download_mb || 8185)} again. Until then Connor speaks with another voice.`);
      if (ok) runGsv(what);
    }
    async function runGsv(what) {
      gsJob = what;
      gsErr.classList.add('hidden');
      gsProgress = { stage: 'check', percent: 0, message: 'starting' };
      renderGsv();
      try {
        const r = await conn.request(what === 'install' ? 'gptsovits.install' : 'gptsovits.remove', {}, { timeout: 10000 });
        if (r && r.ok === false) { gsProgress = null; gsErr.textContent = r.error || 'It couldn’t start.'; gsErr.classList.remove('hidden'); renderGsv(); }
      } catch (e) { gsProgress = { stage: 'error', percent: 0, message: isUnavailable(e) ? 'Connor’s voice service isn’t running.' : String(e && e.message || e) }; renderGsv(); }
    }
    async function useGsvFolder(path) {
      gsErr.classList.add('hidden');
      try {
        const r = await conn.request('gptsovits.use_existing', { path }, { timeout: 20000 });
        if (r && r.ok === false) { gsErr.textContent = r.error || 'Connor can’t use that folder.'; gsErr.classList.remove('hidden'); return; }
      } catch (e) { gsErr.textContent = isUnavailable(e) ? 'Connor’s voice service isn’t running.' : String(e && e.message || e); gsErr.classList.remove('hidden'); return; }
      gsProgress = null;
      if (path) gsPath.value = '';
      loadGsv();
    }
    conn.on('gptsovits.status', st => { gsInfo = Object.assign({}, gsInfo || {}, st); renderGsv(); });
    conn.on('gptsovits.install', p => {
      gsProgress = p;
      renderGsv();
      if (p && (p.stage === 'done' || p.stage === 'error')) loadGsv();
    });

    const gsBox = h('fieldset', { dataset: { sec: 'gptsovits' } }, h('legend', 'GPT-SoVITS: character voices on an NVIDIA GPU'),
      h('div.form',
        h('label', 'Status:'), h('div.col', { style: { gap: '4px' } }, h('div.row', gsLamp, gsText), gsMeter),
        h('label', ''), h('div.row', gsInstall, gsRemove),
        h('label', 'Install:'), h('div.row', gsFolder, gsOwn),
        h('label', 'Existing install:'), h('div.row', gsPath, gsChoose, gsUse)),
      gsErr,
      h('div.hint', { style: { marginTop: '6px' } },
        'Speaks a character voice made in the trainer app, on this PC’s NVIDIA graphics card. Import a voice and pick GPT-SoVITS as the provider above to use it. '
        + 'It is the heaviest of Connor’s voices: a big install, video memory while it is loaded, and a load of about 15 seconds, during which the Pocket voice (or the next one that can) speaks. '
        + 'It runs only while it is wanted, listens on this PC only, and Connor never opens its web page or a share link. '
        + 'One install serves both apps: whichever of Connor and the trainer app installs it first keeps it, and the other is pointed at it under Existing install. Connor never changes or deletes an install it was pointed at.'),
      h('div.hint', { style: { marginTop: '6px' } },
        'Licences: GPT-SoVITS is MIT (RVC-Boss). The package also carries its own Python, PyTorch and pretrained models under their own licences, which Connor hasn’t audited. '
        + 'Connor doesn’t ship any of it: this PC downloads it from Hugging Face.'));

    // ---------------------------------------------------------- "Listen to" (song_id + live_translation modules)
    const AUTO_LABEL = 'Automatic (default output, else whichever device has audio)';
    const lDev = select([['', AUTO_LABEL]]);
    lDev.style.maxWidth = '420px';
    bindSetting(store, lDev, 'stt.listen_device', { parse: v => v || null, format: v => v || '' });
    const lMeter = h('div.meter', { style: { width: '160px' } }, h('div', { style: { width: '0%' } }));
    const lText = h('span.dim', 'Not tested yet.');
    const lActive = h('div.col.hidden', { style: { marginTop: '6px' } });
    const lErr = h('div.note.err.hidden', { style: { marginTop: '6px' } });
    const lRefresh = h('button.small', { onclick: () => loadListenDevices() }, 'Refresh');
    const lTest = h('button', { onclick: () => testListen() }, 'Test');
    const listenBox = h('fieldset', h('legend', 'Listen to (PC audio for song ID and live translation)'),
      h('div.form',
        h('label', 'Device:'), h('div.row', lDev, lRefresh),
        h('label', 'Level:'), h('div.row', lTest, lMeter, lText)),
      lActive, lErr,
      h('div.hint', { style: { marginTop: '8px' } },
        'What the Song ID and Live translation modules listen to. PC audio devices are captured by loopback (what plays on them). ',
        'With a virtual audio mixer, pick the device your apps play to, or one of the mixer’s output buses under Recording devices. ',
        'Test listens for 2 seconds.'));
    // core capture device shared by modules: shown while one that uses it runs
    const listenUsers = () => ['song_id', 'live_translation'].some(id => store.moduleRunning(id));
    store.watch('modules', () => listenBox.classList.toggle('hidden', !listenUsers()));

    function fillListen(r) {
      const cur = store.get('stt.listen_device') || '';
      const devs = (r && r.devices) || [];
      const group = (label, list) => (list.length ? h('optgroup', { label },
        list.map(d => opt(d.id, d.name + (d.default ? ' (Windows default)' : '')))) : null);
      clear(lDev).append(opt('', AUTO_LABEL),
        ...[group('PC audio (playback device loopback)', devs.filter(d => d.kind === 'loopback')),
          group('Recording devices', devs.filter(d => d.kind === 'input'))].filter(Boolean));
      if (cur && !devs.some(d => d.id === cur)) lDev.append(opt(cur, `${cur} (not found)`));
      lDev.value = cur;
      if (r && r.error) { lErr.textContent = `Could not list audio devices: ${r.error}`; lErr.classList.remove('hidden'); }
    }

    let loadedListen = false;
    async function loadListenDevices() {
      lErr.classList.add('hidden');
      try {
        fillListen(await conn.request('listen.devices', {}, { timeout: 15000 }));
        loadedListen = true;
      } catch (e) {
        lErr.textContent = isUnavailable(e) ? 'Device list unavailable (core not connected).' : `Could not list audio devices: ${e.message}`;
        lErr.classList.remove('hidden');
      }
    }

    function showLevel(r) {
      const pct = r.dbfs == null ? 0 : Math.max(0, Math.min(100, ((r.dbfs + 60) / 60) * 100));
      lMeter.firstChild.style.width = `${pct}%`;
      lMeter.className = `meter${r.hearing ? '' : ' err'}`;
      const where = r.device || 'default output';
      lText.className = r.hearing ? '' : 'dim';
      lText.textContent = r.hearing ? `Hearing audio on ${where} · ${r.dbfs} dBFS`
        : r.status === 'no_audio' ? `No audio data from ${where}` : `Silent on ${where}`;
      clear(lActive).classList.toggle('hidden', !(r.active && r.active.length));
      if (r.active && r.active.length) {
        lActive.append(h('div.dim', 'Audio is playing on:'), ...r.active.map(a => h('div.row',
          h('span', a.name), h('span.dim', a.dbfs == null ? '' : `${a.dbfs} dBFS`),
          h('button.small', { onclick: () => store.patch('stt.listen_device', a.id).catch(() => {}) }, 'Use this device'))));
      }
    }

    async function testListen() {
      lTest.disabled = true;
      lErr.classList.add('hidden');
      lText.className = 'dim';
      lText.textContent = 'Listening for 2 seconds…';
      try {
        const r = await conn.request('listen.test', { device: lDev.value }, { timeout: 20000 });
        if (r && r.ok === false) throw new Error(r.error || 'test failed');
        showLevel(r || {});
      } catch (e) {
        lText.textContent = 'Test failed.';
        lErr.textContent = isUnavailable(e) ? 'Device test unavailable (core not connected).' : e.message;
        lErr.classList.remove('hidden');
      } finally { lTest.disabled = false; }
    }

    page.append(
      h('div.cols', h('div', sttBox, wakeBox, wordsBox), h('div', ttsBox, kkBox, ptBox, cvBox, gsBox, elBox)),
      browserBox,
      listenBox);

    // ---------------------------------------------------------- devices
    // The selection is stored by name, so it survives a re-scan (a missing device shows "(not found)").
    function fillDevices(r) {
      const fill = (sel, list, path) => {
        const cur = store.get(path) || '';
        clear(sel).append(opt('', 'System default'), ...(list || []).map(d => opt(d.name, d.name + (d.default ? ' (default)' : ''))));
        if (cur && ![...sel.options].some(o => o.value === cur)) sel.append(opt(cur, `${cur} (not found)`));
        sel.value = cur;
      };
      fill(inDev, r.inputs, 'stt.input_device');
      fill(outDev, r.outputs, 'tts.output_device');
    }
    async function loadDevices() {
      try { fillDevices(await conn.request('audio.devices')); loadedDevices = true; } catch { /* leave defaults */ }
    }
    /** Re-scan for newly plugged devices (re-initialises the audio layer when it is safe). */
    async function refreshDevices(manual = false) {
      try {
        const r = await conn.request('voice.devices.refresh', {}, { timeout: 20000 });
        if (r && r.inputs) fillDevices(r);
        if (manual && r && r.deferred) toastDeferred(r.reason);
      } catch { await loadDevices(); }
      loadListenDevices();
    }
    function toastDeferred(reason) {
      if (ctx.toast) ctx.toast(`Device re-scan postponed: ${reason}. Try again in a moment.`, 'warn');
    }
    conn.on('audio.devices.changed', r => { if (r && r.inputs) fillDevices(r); loadListenDevices(); });
    // hot-plug: cheap endpoint check every 5 s while this tab is open
    setInterval(async () => {
      if (!page.classList.contains('active') || document.hidden || !conn.isOpen) return;
      try { await conn.request('voice.devices.check', {}, { timeout: 15000 }); } catch { /* older core */ }
    }, 5000);

    this._onShow = () => {
      if (!loadedDevices) loadDevices();
      if (!loadedListen) loadListenDevices();
      loadSecrets();
      loadWebspeech();
      loadTtsStatus();
      loadKokoro();
      loadPocket();
      loadPacks();
      loadGsv();
      if (!voices[vProvider.value]) loadVoices(vProvider.value);
    };
    conn.on('hello', () => {
      loadedDevices = false; loadedListen = false; voices = { azure: null, elevenlabs: null, kokoro: null, sapi: null };
      if (page.classList.contains('active')) this._onShow();
    });
  },

  show() { if (this._onShow) this._onShow(); },
};
