// VRChat module UI: chatbox (OSC) settings, test message, speech to the chatbox. Settings live at
// settings.modules.vrchat.
import { defineModule } from './registry.js';
import { h, fmtDateTime, prettyCombo } from '../dom.js';
import { enableWhen } from '../store.js';
import { isUnavailable } from '../ws.js';
import { STT_ENGINES } from '../stt_engines.js';
import { ENGINE_OPTIONS, enginesTable } from '../translate_engines.js';

const LANGS = [['en', 'English'], ['ja', 'Japanese'], ['ko', 'Korean'], ['zh', 'Chinese'], ['es', 'Spanish'], ['fr', 'French'],
  ['de', 'German'], ['it', 'Italian'], ['pt', 'Portuguese'], ['nl', 'Dutch'], ['pl', 'Polish'], ['ru', 'Russian'],
  ['uk', 'Ukrainian'], ['ar', 'Arabic'], ['hi', 'Hindi'], ['tr', 'Turkish'], ['sv', 'Swedish']];
const TRANSLATE_NOTE = 'While translating this replaces the speech engine above, and it translates from the Language above.';
const MODE_NOTE = {
  hold: 'Listens while the key or button is held. One message per press.',
  toggle: 'Press to start, press again to stop. One message per press.',
  continuous: "Not like Connor's continuous mode: press once and it keeps listening, each pause sends a message, until you press again or nothing is heard for two minutes. A pause ends a message after the Voice tab’s Silence to end (Advanced tab).",
  voice: 'Always listening on this PC, on Parakeet (CPU or GPU) if it is the speech engine for English, otherwise Whisper. Nothing leaves it unless you start a sentence with the wake word, and only the words after it go to the chatbox. The bind skips the wake word for one sentence.',
};
const ENGINE_NOTE = {
  whisper: 'Runs on this PC.',
  azure: 'Azure bills for the audio it hears. Only speech goes there: local voice detection opens the stream when you start talking.',
  webspeech: "Free, but the audio goes to the browser vendor's cloud. Install it in the Voice tab.",
  parakeet: 'Runs on this PC, on the CPU, with no GPU memory. English only: for any other language Whisper is used. Install it in the Voice tab.',
  parakeet_gpu: 'Runs on this PC, on the GPU in a separate process, and barely touches the CPU. English only: for any other language Whisper is used. Weaker in crowded noise. Install it in the Voice tab.',
};
const PARAKEET_TRANSLATE = ' With Parakeet chosen as the speech engine it hears English; when translating from another language Whisper does, because Parakeet would turn that speech into nonsense.';
const STATE_TEXT = { off: 'Off.', ready: 'Ready.', listening: 'Listening.', paused: 'Paused: Connor is listening.', waiting: 'Waiting for the wake word.' };

/** The speech group. Its hotkey is recorded in Advanced, in the Bindings section (`hotkeys` below). */
function speechBox(m) {
  const { conn, store } = m;
  const opt = (v, l) => h('option', { value: v }, l);
  const select = (opts, key) => { const el = h('select', opts.map(o => opt(o[0], o[1]))); m.bind(el, key); return h('div.row', el); };
  const check = (key, label) => { const el = h('input', { type: 'checkbox' }); m.bind(el, key); return h('label.check', el, label); };
  const rowOf = (label, ctl) => { const l = h('label', label); const c = h('div', ctl); return { l, c, show: on => [l, c].forEach(e => e.classList.toggle('hidden', !on)) }; };

  const kbd = h('span.kbd', '(none)');
  const modeNote = h('div.hint');
  const engineNote = h('div.hint');
  const translateNote = h('div.hint');
  const engineRow = rowOf('Speech engine:', h('div.col', { style: { gap: '2px' } }, select(STT_ENGINES, 'speech_engine'), engineNote));
  const wakeWord = h('input', { type: 'text', spellcheck: false, style: { width: '130px' } });
  m.bind(wakeWord, 'speech_wake_word', { parse: v => (v.trim() ? v.trim() : undefined) });
  const wakeRow = rowOf('Wake word:', h('div.row', wakeWord, h('span.dim', 'first thing you say; Latin letters')));
  const tEngineRow = rowOf('Engine:', h('div.col', { style: { gap: '2px' } }, select(ENGINE_OPTIONS, 'translate_engine'), translateNote));
  const tTable = enginesTable(conn);
  const tTableRow = h('div.full', tTable.el);
  const tToRow = rowOf('To:', select(LANGS, 'translate_to'));
  const statusLamp = h('span.lamp');
  const statusText = h('span.dim', 'Turn the module on to use this.');

  function render() {
    const c = store.get('modules.vrchat') || {};
    const mode = c.speech_mode || 'hold', translating = !!c.translate_enabled;
    modeNote.textContent = MODE_NOTE[mode] || '';
    engineNote.textContent = ENGINE_NOTE[c.speech_engine] || '';
    translateNote.textContent = TRANSLATE_NOTE
      + (['parakeet', 'parakeet_gpu'].includes(c.speech_engine) && c.translate_engine !== 'azure' ? PARAKEET_TRANSLATE : '');
    tTable.choose(c.translate_engine);
    tTableRow.classList.toggle('hidden', !translating);
    engineRow.show(mode !== 'voice' && !translating);
    wakeRow.show(mode === 'voice');
    [tEngineRow, tToRow].forEach(r => r.show(translating));
    kbd.textContent = prettyCombo(c.speech_hotkey);
  }
  store.watch('settings', render);

  function showStatus(s) {
    if (!m.isRunning() || !s) { statusLamp.className = 'lamp'; statusText.textContent = 'Turn the module on to use this.'; return; }
    const bits = [s.problem || STATE_TEXT[s.state] || ''];
    if (!s.problem && s.tag) bits.push(`messages end with ${s.tag}`);
    if (s.note) bits.push(s.note);
    if (s.sent) bits.push(`${s.sent} sent`);
    statusText.textContent = bits.filter(Boolean).join(' · ');
    statusLamp.className = `lamp${s.problem ? ' err' : s.state === 'off' ? '' : s.state === 'ready' || s.state === 'waiting' ? ' warn' : ' on'}`;
  }
  conn.on('vrchat.speech', showStatus);

  const box = h('fieldset', h('legend', 'Speech to chatbox'),
    h('div.form',
      h('label', 'Speech:'), check('speech_enabled', 'Send what I say to the chatbox, on its own bind'),
      h('label', 'Hotkey:'), h('div.row', kbd, h('button.small', { title: 'Advanced tab, Bindings section', onclick: () => m.ctx.switchTab('bindings') }, 'Bindings…')),
      h('label', 'Listening:'), h('div.col', { style: { gap: '2px' } },
        select([['hold', 'Hold'], ['toggle', 'Toggle'], ['continuous', 'Continuous (each pause sends)'], ['voice', 'Voice activated']], 'speech_mode'), modeNote),
      engineRow.l, engineRow.c,
      h('label', 'Language:'), select(LANGS, 'speech_language'),
      wakeRow.l, wakeRow.c,
      h('label', 'Translate:'), check('translate_enabled', 'Translate what I say before sending it'),
      tEngineRow.l, tEngineRow.c, tTableRow, tToRow.l, tToRow.c,
      h('label', 'Status:'), h('div.row', statusLamp, statusText)),
    h('div.hint', { style: { marginTop: '6px' } },
      'This never reaches Connor: no reply, nothing in the chat. The hotkey is optional and global, and is set in the Advanced tab under Bindings. In VR, bind ',
      h('i', 'Speak to VRChat chatbox (not Connor)'), ' in ', h('span.path', 'SteamVR → Settings → Controllers → Manage Controller Bindings'),
      '. It has no button until you give it one. While Connor listens for a request, this waits. The talk key still reaches Connor. The sounds when listening starts and ends follow the Sounds switch in the Voice tab.'));
  return { box, showStatus, refreshEngines: tTable.refresh };
}

function section(body, m) {
  const { conn } = m;
  const check = (key, label, title) => { const el = h('input', { type: 'checkbox' }); m.bind(el, key); return h('label.check', { title }, el, label); };
  const num = (key, min, max, step = 1, width = '80px') => {
    const el = h('input', { type: 'number', min, max, step, style: { width } });
    m.bind(el, key, { parse: v => {
      if (v === '' || !isFinite(+v)) return undefined;
      const n = Math.max(min, Math.min(max, +v));
      return step < 1 ? Math.round(n * 100) / 100 : Math.round(n);
    } });
    return el;
  };
  const prefix = h('input', { type: 'text', style: { width: '130px' } });
  m.bind(prefix, 'prefix');
  const typing = check('show_typing', 'Show the typing bubble while Connor is thinking');
  const question = check('include_user', 'Show my question ("Q: …") while Connor thinks');
  const clearAfter = num('clear_after_s', 0, 600, 1);
  const lines = check('chatbox_translations', 'Send each finished live-translation line to the chatbox');
  const input = l => l.querySelector('input');
  const cfg = s => (s.modules && s.modules.vrchat) || {};
  // the chatbox switch stops Connor's replies and translated lines (service.py); speech to the
  // chatbox goes out on its own path, and that path uses the typing bubble too
  const chatbox = s => !!cfg(s).chatbox_enabled;
  const offReply = enableWhen(m.store, chatbox, [input(question), prefix, clearAfter], 'Off while Chatbox is off.');
  const offLines = enableWhen(m.store, chatbox, [input(lines)], 'Off while Chatbox is off.');
  const offBoth = enableWhen(m.store, s => chatbox(s) || !!cfg(s).speech_enabled, [input(typing)],
    'Off while Chatbox and Speech are off.');
  const testText = h('input', { type: 'text', style: { flex: '1', minWidth: '160px' }, title: 'Test message (empty = a standard test line)' });
  const status = h('span.dim', '');
  const speech = speechBox(m);

  async function refresh() {
    if (!m.isRunning()) { status.textContent = 'Turn the module on to send to VRChat.'; speech.showStatus(null); return; }
    try {
      const r = await conn.request('vrchat.status');
      if (!r) return;
      speech.showStatus(r.speech);
      const last = r.last_sent ? `last sent ${fmtDateTime(r.last_sent.ts * 1000)}: “${r.last_sent.text || '(cleared)'}”` : 'nothing sent yet';
      status.textContent = `${r.enabled ? 'On' : 'Off'} · ${r.host}:${r.port} · ${last}${r.queue ? ` · ${r.queue} queued` : ''}${r.error ? ` · ${r.error}` : ''}`;
    } catch (e) {
      status.textContent = isUnavailable(e) ? 'VRChat module not running.' : e.message;
    }
  }
  const test = h('button', {
    onclick: async () => {
      try {
        const r = await conn.request('vrchat.test', { text: testText.value.trim() });
        m.toast(`Sent to VRChat (${r.host}:${r.port})${r.messages > 1 ? ` - scrolling over ${r.messages} messages` : ''}.`, 'info');
        setTimeout(refresh, 300);
      } catch (e) {
        m.toast(isUnavailable(e) ? 'The VRChat module is not running.' : e.message, 'warn');
      }
    },
  }, 'Send test');
  m.onStatus(() => { test.disabled = !m.isRunning(); refresh(); });
  m.onShow(() => { refresh(); speech.refreshEngines(); });

  body.append(
    h('fieldset', h('legend', 'Chatbox (OSC)'),
      h('div.form',
        h('label', 'Chatbox:'), h('div.row', check('chatbox_enabled', "Show Connor's replies in my VRChat chatbox")),
        h('label', 'Typing:'), h('div.row', typing, offBoth),
        h('label', 'Question:'), h('div.row', question, offReply),
        h('label', 'Prefix:'), h('div.row', prefix, h('span.dim', 'put in front of every reply')),
        h('label', 'Clear after:'), h('div.row', clearAfter, h('span.dim', 's (0 = leave the last message up)'))),
      h('div.hint', { style: { marginTop: '6px' } }, 'With Speech to chatbox on, Typing counts for your own messages too.')),
    h('fieldset', h('legend', 'Live translation'),
      h('div.col', h('div.row', lines, offLines)),
      h('div.hint', { style: { marginTop: '6px' } }, 'Needs the Live translation module. Each line is tagged with the target language, for example [EN].')),
    speech.box,
    h('div.row.wrap', testText, test),
    status,
    h('div.hint', 'Enable OSC in VRChat: ', h('span.path', 'Action Menu → Options → OSC → Enabled'),
      '. VRChat listens on 127.0.0.1:9000. Errors are never posted. The OSC target and the scroll speed are in the Advanced tab.'));
}

defineModule({
  id: 'vrchat',
  section,
  hotkeys: [{ key: 'speech_hotkey', label: 'Speak to VRChat chatbox', words: 'vrchat chatbox speech', needs: 'speech_enabled',
    needsText: 'Off while Speech to chatbox is off (VRChat module).' }],
});
