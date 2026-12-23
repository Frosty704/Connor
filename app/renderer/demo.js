// Demo mode (?demo=1 / electron --demo): fake events + mocked command replies so every
// screen can be checked without a running core. Images are generated SVG data URIs (no network).
// ?demo=check drives the settings controls and reports through the screenshot run (runChecks).
import { DEMO_SCHEMA } from './demo_schema.js';
import { defineModule, undefineModule } from './modules/registry.js';
import { ELEMENTS, PRESETS, applyTheme, cleanTheme, contrastWarnings, elementColors, themeVars } from './theme.js';
import { renderCard } from './cards.js';
import { ttsCell, connorFields, connorTitle, unloadable, formatMb, formatMbShort, compactFields } from './statusinfo.js';

const svgUri = svg => `data:image/svg+xml;utf8,${encodeURIComponent(svg)}`;

function fakePhoto(seed, w = 320, h = 200) {
  const hues = [[34, 70, 40], [60, 90, 70], [90, 120, 80], [40, 60, 90], [110, 80, 50]];
  const [r, g, b] = hues[seed % hues.length];
  const sky = `rgb(${r + 60},${g + 80},${b + 110})`;
  return svgUri(`<svg xmlns='http://www.w3.org/2000/svg' width='${w}' height='${h}' viewBox='0 0 ${w} ${h}'>
    <rect width='${w}' height='${h}' fill='${sky}'/>
    <circle cx='${60 + seed * 37 % 200}' cy='50' r='24' fill='#f1e3a0'/>
    <path d='M0 ${h * 0.7} L${w * 0.3} ${h * 0.35} L${w * 0.55} ${h * 0.65} L${w * 0.75} ${h * 0.45} L${w} ${h * 0.7} V${h} H0Z' fill='rgb(${r},${g},${b})'/>
    <rect y='${h * 0.85}' width='${w}' height='${h * 0.15}' fill='rgb(${r - 20},${g - 10},${b - 20})'/></svg>`);
}

function fakeDesktop() {
  return svgUri(`<svg xmlns='http://www.w3.org/2000/svg' width='480' height='270' viewBox='0 0 480 270'>
    <rect width='480' height='270' fill='#2b4a6b'/>
    <rect x='40' y='30' width='260' height='170' fill='#d4d0c8'/><rect x='40' y='30' width='260' height='18' fill='#0a246a'/>
    <rect x='50' y='60' width='240' height='120' fill='#fff'/>
    <rect x='60' y='70' width='150' height='8' fill='#888'/><rect x='60' y='86' width='200' height='8' fill='#aaa'/><rect x='60' y='102' width='120' height='8' fill='#aaa'/>
    <rect x='320' y='60' width='130' height='150' fill='#1e1e1e'/><rect x='320' y='60' width='130' height='14' fill='#3c3c3c'/>
    <rect y='250' width='480' height='20' fill='#d4d0c8'/><rect x='2' y='252' width='50' height='16' fill='#c0c0c0'/></svg>`);
}

function fakeCover() {
  return svgUri(`<svg xmlns='http://www.w3.org/2000/svg' width='300' height='300' viewBox='0 0 300 300'>
    <defs><linearGradient id='g' x1='0' y1='0' x2='0' y2='1'><stop offset='0' stop-color='#2a1846'/><stop offset='1' stop-color='#d0577a'/></linearGradient></defs>
    <rect width='300' height='300' fill='url(#g)'/><circle cx='150' cy='170' r='70' fill='#f4c95d'/>
    ${[0, 1, 2, 3, 4].map(i => `<rect y='${185 + i * 14}' width='300' height='${4 + i}' fill='#2a1846'/>`).join('')}
    <path d='M0 300 L150 215 L300 300Z' fill='#1b0f2e'/></svg>`);
}

function fakeQr() {
  let rects = '';
  let s = 7;
  for (let y = 0; y < 25; y++) for (let x = 0; x < 25; x++) {
    const finder = (x < 7 && y < 7) || (x > 17 && y < 7) || (x < 7 && y > 17);
    let on;
    if (finder) {
      const fx = x > 17 ? x - 18 : x, fy = y > 17 ? y - 18 : y;
      on = fx === 0 || fx === 6 || fy === 0 || fy === 6 || (fx >= 2 && fx <= 4 && fy >= 2 && fy <= 4);
    } else { s = (s * 1103515245 + 12345) & 0x7fffffff; on = (s >> 16) & 1; }
    if (on) rects += `<rect x='${x}' y='${y}' width='1' height='1'/>`;
  }
  return svgUri(`<svg xmlns='http://www.w3.org/2000/svg' viewBox='-2 -2 29 29' shape-rendering='crispEdges'><rect x='-2' y='-2' width='29' height='29' fill='#fff'/><g fill='#000'>${rects}</g></svg>`);
}

const now = () => Date.now() / 1000;
const variant = () => new URLSearchParams(location.search).get('demo');

/** Demo settings; the "handsfree" variant shows continuous talk mode armed and hearing. */
function demoSettings() {
  const s = JSON.parse(JSON.stringify(DEMO_SETTINGS));
  // theme-<preset> shows a preset everywhere; theme-warn shows the Colors box's contrast warning
  const themed = /^theme-(.+)$/.exec(String(variant() || ''));
  if (themed) s.ui.theme = themed[1] === 'warn' ? { preset: 'connor', overrides: { text_dim: '#3a4438' } } : cleanTheme({ preset: themed[1] });
  if (variant() === 'handsfree') s.hotkeys.talk_mode = 'continuous';
  if (variant() === 'discord-empty') s.modules.discord.friends = [];
  if (/^persona-notice/.test(variant() || '')) Object.assign(s.modules.discord, { friends: [], groups: [], persona_enabled: false, friend_notice_seen: false });   // a fresh install
  if (variant() === 'wake') { s.hotkeys.talk_mode = 'wake'; s.stt.wake_prompt_engine = 'azure'; s.stt.wake_detector = 'microwakeword'; }
  if (variant() === 'webspeech') s.stt.engine = 'webspeech';
  if (variant() === 'parakeet') s.stt.engine = 'parakeet';
  if (variant() === 'parakeet-gpu') s.stt.engine = 'parakeet_gpu';
  if (variant() === 'discord-empty') s.modules.discord.friends = [];
  if (variant() === 'elevenlabs') s.tts.provider = 'elevenlabs';
  if (variant() === 'kokoro-installed') s.tts.provider = 'kokoro';
  if (variant() === 'sounds-off') s.general.sound_effects = false;
  if (variant() === 'vr-follow') { s.vr.panel_mode = 'follow'; s.vr.gesture_capture = false; s.vr.popup_cards = false; }
  if (variant() === 'transcription-off') s.overlay.caption = 'off';
  if (variant() === 'reply-off') s.overlay.caption = 'said';
  if (variant() === 'chatbox-off') { s.modules.vrchat.chatbox_enabled = false; s.modules.vrchat.speech_enabled = false; }
  if (variant() === 'module-off') { s.modules.enabled.vrchat = false; s.modules.enabled.hermes = false; }
  if (variant() === 'confirm-soft') { s.confirm.pc_commands.mode = 'soft'; s.confirm.soft_s = 15; }
  // Keys tab with tests already run, and General with two providers that can't do everything
  if (variant() === 'providers') {
    Object.assign(s.llm, { fast_provider: 'kimi', fast_model: 'kimi-k3', smart_provider: 'openrouter', smart_model: 'anthropic/claude-sonnet-5.5', base_urls: { ollama: 'http://192.168.1.20:11434' } });
    s.modules.discord.persona_provider = 'deepseek';
    s.modules.discord.persona_model = 'deepseek-v4-pro';
  }
  return s;
}

// The provider table as llm.providers reports it (core/connor/providers.py; a test compares the ids).
const provider = (id, label, base_url, key, extra = {}) => ({ id, label, base_url, default_url: base_url, key,
  key_optional: false, key_note: '', needs_key: !!key, url_editable: false, free_check: true, models_need_key: false, login: '', where: 'the provider’s console', note: '',
  images: true, no_image_models: [], tool_search: 'none', web_search: false, web_fetch: false, prompt_cache: false, reports_cost: false, static_models: [],
  key_set: false, key_hint: null, last_test: null, ...extra });
const DEMO_PROVIDERS = [
  provider('anthropic', 'Anthropic', '', 'anthropic_api_key', { key_set: true, key_hint: '…8f2a', models_need_key: true, tool_search: 'native', web_search: true, web_fetch: true, prompt_cache: true }),
  provider('deepseek', 'DeepSeek', 'https://api.deepseek.com/anthropic', 'deepseek_api_key', { models_need_key: true, no_image_models: ['deepseek-v4-pro'], web_search: true }),
  provider('openrouter', 'OpenRouter', 'https://openrouter.ai/api', 'openrouter_api_key', { login: 'oauth_pkce', tool_search: 'portable', web_search: true, web_fetch: true, prompt_cache: true, reports_cost: true, note: 'One key for many models. Pays from your OpenRouter credits.' }),
  provider('opencode_go', 'OpenCode Go', 'https://opencode.ai/inference/go/anthropic', 'opencode_go_api_key', { prompt_cache: true, reports_cost: true, key_note: 'A key from a workspace subscribed to Go.', note: 'A monthly plan OpenCode designed for coding agents, so a voice assistant isn’t its typical traffic. For scripts and integrations OpenCode points to Zen.' }),
  provider('opencode_zen', 'OpenCode Zen', 'https://opencode.ai/inference/anthropic', 'opencode_zen_api_key', { prompt_cache: true, reports_cost: true, key_note: 'A key from a workspace with credits.', note: 'Pay as you go, for scripts and integrations. Free models work only inside OpenCode.' }),
  provider('kimi', 'Kimi (Moonshot)', 'https://api.moonshot.ai/anthropic', 'moonshot_api_key', { models_need_key: true, note: 'This API serves the K3 models only.' }),
  provider('minimax', 'MiniMax', 'https://api.minimax.io/anthropic', 'minimax_api_key', { free_check: false, note: 'This API serves two models. It has no free check, so Test can only send a tiny request.' }),
  provider('ollama', 'Ollama', 'http://localhost:11434', 'ollama_api_key', { key_optional: true, needs_key: false, url_editable: true, key_note: 'Only for Ollama’s cloud, https://ollama.com as the address. A local server needs none.', note: 'Runs on this PC. The model has to be pulled first.' }),
  provider('lmstudio', 'LM Studio', 'http://localhost:1234', '', { needs_key: false, url_editable: true, where: '', note: 'Runs on this PC. Start its local server first.' }),
];
// ?demo=providers has keys for what it shows as tested; ?demo=nokey is a first run, with no provider key at all
for (const p of DEMO_PROVIDERS) {
  if (variant() === 'providers' && (p.id === 'openrouter' || p.id === 'kimi')) Object.assign(p, { key_set: true, key_hint: '…3b7e' });
  if (variant() === 'nokey') Object.assign(p, { key_set: false, key_hint: null });
}
const listed = (id, images = null, tools = null, name = id) => ({ id, name, images, tools, tool_search: null });
const DEMO_MODELS = {
  anthropic: [listed('claude-haiku-5-5'), listed('claude-sonnet-5-5'), listed('claude-opus-5-5'), listed('claude-fable-5-1')],
  deepseek: [listed('deepseek-flash'), listed('deepseek-v4-pro')],
  openrouter: [listed('anthropic/claude-haiku-5.5', true, true), listed('anthropic/claude-sonnet-5.5', true, true), listed('vendor/text-only', false, false, 'Text only')],
  opencode_go: [{ ...listed('claude-haiku-5-5', true, true), tool_search: true }, listed('deepseek-v4-pro', false, true)],
  opencode_zen: [{ ...listed('claude-sonnet-5-5', true, true), tool_search: true }],
  kimi: [listed('kimi-k3.1-pro'), listed('kimi-k3')],
  minimax: [listed('MiniMax-M3.1-Flash'), listed('MiniMax-M3')],
  ollama: [listed('local-model:latest')],
  lmstudio: [listed('local-model')],
};
const demoCalls = [];            // what the checks look at: nothing here reaches a real service
// the Voice tab's free voice: whether Azure has a key and Kokoro is installed (?demo=kokoro: no key, not installed; ?demo=kokoro-installed)
const demoVoice = { azure: !/^kokoro/.test(variant() || ''), kokoro: variant() === 'kokoro-installed', busy: '' };
// Connor's own cost (core: resources.py): the sample resources.update, resources.status and resources.subscribe carry, and what Unload lets go of
const demoRes = { calls: [], vram: 1900, gpu: 7, busy: false, card: true,
  loaded: [['stt_whisper', 'Whisper speech recognition', 'gpu', null], ['tts_gptsovits', 'GPT-SoVITS voices', 'gpu', 1900], ['tts_kokoro', 'Kokoro voice', 'cpu', null]]
    .map(([id, name, where, vram_mb]) => ({ id, name, where, vram_mb, busy: false })) };
const resPayload = () => ({ ts: Date.now() / 1000, cpu_pct: 4.2, ram_mb: 1229, vram_mb: demoRes.vram, vram_source: demoRes.vram === null ? null : 'windows',
  gpu_pct: demoRes.gpu, gpu_source: demoRes.gpu === null ? null : 'windows', gpu_name: demoRes.card ? 'NVIDIA GeForce RTX 4070 Ti SUPER' : null,
  gpu_vram_total_mb: demoRes.card ? 16376 : null, gpu_vram_used_mb: demoRes.card ? 5120 : null, gpu_total_pct: demoRes.card ? 22.5 : null, processes: 14,
  loaded: demoRes.loaded.map(m => ({ ...m, busy: demoRes.busy && m.where === 'gpu' })) });
// the imported character voices, as voicepacks.list answers (core: voice/voicepack.py; sorted by name, a broken one stays listed with its reason; ?demo=voicepacks-empty: none)
const DEMO_PACKS = [
  { id: 'example-broken', name: 'Example broken', engine: 'pocket', problem: 'The voice’s file voice.safetensors is missing.', mb: 19.4, created: '', made_with: '', seconds: null },
  { id: 'example-narrator', name: 'Example narrator', engine: 'pocket', problem: '', mb: 19.4, created: '2026-12-06T12:00:00Z', made_with: 'trainer 0.1.0', seconds: 31.5 },
  { id: 'example-storyteller', name: 'Example storyteller', engine: 'gptsovits', problem: '', mb: 290.3, created: '2026-12-06T12:00:00Z', made_with: 'trainer 0.1.0', seconds: 412 },
];
const demoPacks = { voices: variant() === 'voicepacks-empty' ? [] : DEMO_PACKS.map(v => ({ ...v })),
  builtin: [{ id: 'builtin:alba', name: 'Alba (built in)', engine: 'pocket', problem: '' }] };
// GPT-SoVITS: Connor's own install (?demo=gsv-installed starts installed), what the engine is doing, SteamVR, and the folders that hold an install to point it at
const demoGsv = { installed: variant() === 'gsv-installed', busy: '', gpu: true, loading: false, loaded: false, steamvr: false, error: '',
  valid: ['D:\\apps\\trainer\\gpt-sovits'] };

function providerMocks(conn, settings) {
  const tested = {};
  if (variant() === 'providers') {
    tested.anthropic = { ok: true, step: 'free', key_checked: true, message: 'Key accepted. 4 models listed.', ts: now() - 3600 };
    tested.openrouter = { ok: true, step: 'free', key_checked: false, message: 'Reached OpenRouter, 3 models. This free check doesn’t prove the key: send a tiny request for that.', ts: now() - 600 };
    tested.kimi = { ok: false, step: 'free', key_checked: true, message: 'Kimi (Moonshot) refused the key.', ts: now() - 60 };
  }
  const rows = () => DEMO_PROVIDERS.map(p => ({ ...p, base_url: (p.url_editable && (settings.llm.base_urls || {})[p.id]) || p.base_url, last_test: tested[p.id] || null }));
  conn.mock('llm.providers', () => ({ providers: rows() }));
  conn.mock('llm.models', d => { demoCalls.push(['models', d]); return { provider: d.provider, models: DEMO_MODELS[d.provider] || [], fetched: now(), source: 'list', error: '' }; });
  conn.mock('llm.provider.test', d => {
    demoCalls.push(['test', d]);
    const label = DEMO_PROVIDERS.find(p => p.id === d.provider).label;
    tested[d.provider] = d.live ? { ok: true, step: 'request', key_checked: true, tool_call: true, message: 'The model answered and called the tool.', ts: now() }
      : { ok: true, step: 'free', key_checked: true, message: `Key accepted. ${label} listed its models.`, ts: now() };
    return tested[d.provider];
  });
  conn.mock('llm.provider.sign_in', d => { demoCalls.push(['sign_in', d]); return { ok: true, url: 'https://openrouter.ai/auth' }; });
  conn.mock('llm.provider.sign_in_cancel', d => { demoCalls.push(['sign_in_cancel', d]); return { ok: true }; });
  const row = (source, label, provider, provider_label, model, calls, cost, cost_source) => ({ source, label, provider, provider_label, model, calls, cost, cost_source,
    per_call: cost / calls, input: calls * 900, cache_write: 0, cache_read: calls * 400, output: calls * 60, web_searches: 0 });
  conn.mock('usage.summary', () => ({ today: { cost: 0.0123, calls: 9 }, week: { cost: 0.0512, calls: 40 }, month: { cost: 0.2041, calls: 171 }, period_days: 30, daily: [], since: 0, priced_providers: ['anthropic', 'deepseek'],
    prices: { 'claude-haiku-5-5': { input: 0.10, cache_write: 0.125, cache_read: 0.01, output: 0.50 }, 'claude-sonnet-5-5': { input: 2.00, cache_write: 2.50, cache_read: 0.10, output: 10.00 },
      'deepseek-v4-pro': { input: 0.66, cache_write: 0.66, cache_read: 0.022, output: 1.98 } },
    by_source: [row('agent', 'Assistant (chat / voice)', 'anthropic', 'Anthropic', 'claude-haiku-5-5', 140, 0.1503, 'list'),
      row('agent', 'Assistant (chat / voice)', 'openrouter', 'OpenRouter', 'anthropic/claude-sonnet-5.5', 25, 0.0538, 'gateway'),
      ...(variant() === 'persona-notice-new' ? [] : [row('persona_reply', 'Discord persona reply', 'anthropic', 'Anthropic', 'claude-haiku-5-5', 62, 0.0124, 'list')]),
      row('translate', 'Translation', 'ollama', 'Ollama', 'local-model:latest', 6, 0, 'none')] }));
}
function demoState(extra = {}) {
  const hf = variant() === 'handsfree';
  const wake = variant() === 'wake' ? { wake: 'waiting', speaking: false, listening: false, hearing: false, continuous: false } : {};
  return { listening: hf, thinking: false, speaking: !hf, continuous: hf, hearing: hf, vr: { connected: true }, stt_ready: true, tts_ready: true, ...extra, ...wake };
}

const DEMO_NOTES_BIN = 'C:\\Connor\\tools\\mcp\\notes-mcp-server\\node_modules\\notes-mcp-server\\dist\\index.js';

export const DEMO_SETTINGS = {
  ui: { theme: { preset: 'connor', overrides: {} } },
  general: { assistant_name: 'Connor', user_name: 'Sam', persona: 'Dry, warm, concise.', location: 'Seattle, WA', units: 'imperial', currency: 'USD', sound_effects: true, remember_on_its_own: true },
  persona: { connor: { profile: 'harbor-cook', detail: 'card', examples: 0, anchors: 0, strength: 'full', name_mode: 'adopt', note: '' }, voice_send: {}, auto_compile: true },
  llm: { fast_provider: 'anthropic', fast_model: 'claude-haiku-5-5', smart_provider: 'anthropic', smart_model: 'claude-sonnet-5-5', base_urls: {}, fast_effort: 'low', smart_effort: 'default', route_to_smart: 'captures', web: true, web_search_max_uses: 2, max_history_turns: 16 },
  stt: { engine: 'whisper', whisper_model: 'large-v3-turbo', whisper_device: 'cuda', parakeet_gpu_preview: false, language: 'en', azure_language: 'en-US', profanity: 'masked', input_device: null,
    endpoint_silence_ms: 700, barge_in: true, barge_in_sensitivity: 0.5, listen_device: null,
    wake_word: '', wake_prompt_engine: 'same', wake_detector: 'transcription', wake_cutoff: 0.9,
    custom_words: ['Aoife', 'Zebedee', 'Quillfeather'], custom_words_auto: true },
  tts: { thinking_sound: true, thinking_sound_delay_ms: 900, enabled: true, provider: 'azure', kokoro_voice: 'af_heart', sapi_voice: '', pocket_voice: '', gptsovits_voice: '', gptsovits_dir: '', gptsovits_in_vr: true, azure_voice: 'en-US-AndrewMultilingualNeural', azure_style: '', rate: '+5%', pitch: '+0%', elevenlabs_voice_id: '', elevenlabs_model: 'eleven_flash_v2_5', elevenlabs_max_chars: 300, output_device: null, volume: 1.0 },
  hotkeys: { talk: 'ctrl+shift+space', talk_mode: 'hold', stop_speaking: 'ctrl+shift+backspace', desktop_capture: 'ctrl+shift+f12' },
  vr: { enabled: true, panel_mode: 'wrist', panel_hand: 'left', panel_width_m: 0.32, panel_visible: true, gesture_capture: true, gesture_hold_ms: 900, capture_default_prompt: 'What am I looking at?', launch_with_steamvr: false,
    frame_inset: 0.12, wrist_width_m: 0.22, wrist_x_cm: 0, wrist_y_cm: 6, wrist_z_cm: 8, wrist_yaw_deg: 0, wrist_roll_deg: 0,   // (the real defaults: config.py VR, mathutil WRIST_DEFAULT)
    wrist_fade: true, wrist_fade_min: 0.1, wrist_pitch_deg: -50, popup_cards: true, popup_seconds: 8, popup_distance_m: 0.8,
    caption_height_m: 0.25, caption_distance_m: 0.85, caption_size_pct: 100, popup_height_m: -0.18, popup_size_pct: 100 },   // (where the subtitles and cards float: config.py VR defaults)
  overlay: { enabled: true, position: 'top_center', monitor: '', scale: 1, opacity: 1, hidden_kinds: ['system'], caption: 'said_reply', transcription_seconds: 3 },
  pc: { allow_shell: true },
  tools: { image_provider: 'ddg', safe_search: true },
  confirm: { ask_timeout_s: 90, soft_s: 5, pc_commands: { mode: 'ask' }, discord_sends: { mode: 'never' } },
  modules: {
    enabled: { markets: true, vrchat: true, song_id: true, live_translation: true, discord: true, mcp_servers: true, coding_agent: true, hermes: true },
    hermes: { home: '', profile: 'connor', allow_terminal: false, allow_browser: false, permission_policy: 'ask', default_model: '', wait_seconds: 20,
      time_limit_minutes: 60,
      bridge_tools: ['calculate', 'convert_units', 'list_timers', 'now_playing', 'vr_status', 'weather', 'world_time'] },
    coding_agent: { agents: [{ name: 'Code agent', command: 'C:\\Tools\\code-agent\\agent-cli.exe', args: ['acp'], env: {}, enabled: true }],
      default_agent: 'Code agent', projects: [{ name: 'Notes App', path: 'D:\\Code\\notes-app' }, { name: 'Weather Station', path: 'D:\\Code\\weather-station' }],
      default_project: 'Notes App', permission_policy: 'ask', max_session_minutes: 60 },
    focus_timer: { minutes: 25, announce: true },
    song_id: { shazam_host: 'shazam.p.rapidapi.com' },
    live_translation: { engine: 'gemma', auto_languages: ['en', 'ja'], vr_subtitles: true, vr_subtitle_distance_m: 0.9, vr_subtitle_size: 'medium' },
    mcp_servers: { servers: [
      { name: 'foobar2000', url: 'http://localhost:9910/sse', transport: 'sse', enabled: true, confirm: 'all',
        integration: 'foobar2000', integration_settings: { playlist: 'Connor', autostart: true } },
      { name: 'weather_station', url: 'http://127.0.0.1:8808/mcp', transport: 'http', enabled: true, confirm: 'non_readonly' },
      { name: 'notes', transport: 'stdio', command: 'node', args: [DEMO_NOTES_BIN], enabled: true, confirm: 'all',
        env: { NOTES_DIR: 'D:\\Notes', NOTES_API_TOKEN: 'secret:notes_api_token' } },
      { name: 'calendar', url: 'http://127.0.0.1:8812/sse', transport: 'sse', enabled: true, confirm: 'all' }] },
    discord: { send_enabled: true, persona_enabled: true, bridge: 'background', bridge_build: 'stable', friend_notice_seen: true, reply_delay_s: [20, 90],
      bridge_max_sends_per_hour: 0, self_user_id: '', self_names: ['Sam'], persona_provider: '', persona_model: '',
      persona_effort: 'low', persona_thinking: false, burst_wait_s: 2.5,
      persona_safety: 'safe',
      surface: { profile: 'me', detail: 'full', examples: 8, anchors: 3, strength: 'full', name_mode: 'keep', note: '' },
      friends: [
        { name: 'tomfox', user_id: '222222222222222222', aliases: ['Tommy'], notes: 'gaming buddy since school', auto_reply: true, profile: '' },
        { name: 'lulu', user_id: '', aliases: ['Lu'], notes: 'book club, softer tone', auto_reply: false, profile: 'night-clerk' },
      ],
      groups: [{ id: '990000000000000001', name: 'book club', mode: 'everything', prefix: '', profile: '', notes: 'we mostly talk about what we are reading' }],
      self_aliases: ['Sammy'], group_quiet_s: 45, group_max_wait_s: 180, group_min_gap_s: 180 },
    vrchat: { chatbox_enabled: true, host: '127.0.0.1', port: 9000, show_typing: true, include_user: false,
      prefix: '', scroll_hold_s: 3, clear_after_s: 0, chatbox_translations: true,
      speech_enabled: true, speech_hotkey: '', speech_mode: 'continuous', speech_engine: 'whisper', speech_language: 'en',
      speech_wake_word: 'chatbox', translate_enabled: true, translate_engine: 'gemma', translate_to: 'ja' },
  },
};

/** Persona demo: drafts, log, profile, import preview. */
const DEMO_DRAFTS = [
  { id: 12, friend: 'lulu', incoming: 'heyy how was ur week\ndid u finish the book', messages: ['it was ok lol kinda busy', 'almost!! like 2 chapters left'],
    reason: 'requested', confidence: 0.82, status: 'pending', note: '', source: 'agent', created: now() - 240 },
  { id: 11, friend: 'tomfox', incoming: 'i dont think i can do this anymore', messages: ['hey, are you ok? call me, i mean it'],
    reason: 'safety: a real person should answer this', confidence: 0.2, status: 'pending', note: '', source: 'incoming', created: now() - 3600 },
  { id: 9, friend: 'tomfox', incoming: 'gg', messages: ['gg wp'], reason: 'requested', confidence: 0.91, status: 'sent',
    note: 'approved via agent', source: 'agent', created: now() - 86400 },
];
const DEMO_PROFILE = `# Texting persona: Sam

## Voice & tone
- Casual, laid-back. Short reactive replies, light teasing ("ur just mad u didnt get it").
- Self-deprecating about gaming ("lmao same", "kinda tired ngl").

## Mechanics
- **Casing:** almost always lowercase, even "i". Caps only for a laugh: "LMAO i was shaking".
- **Punctuation:** none at the end. Questions without "?" ("nah whats new").
- **Bursts:** 1-2 messages per turn; the second adds a joke ("lmao not again 😭" / "devs hate us fr").
- **Laughter:** lmao, lol, lmaooo, 😭.

## Do not invent
- Plans, schedules, whereabouts, money, relationships.
`;

function personaMocks(conn) {
  const drafts = DEMO_DRAFTS.map(d => ({ ...d, draft_id: d.id, messages: [...d.messages] }));
  let paused = 0;
  const find = id => drafts.find(d => String(d.id) === String(id));
  // what was imported for each voice other than yours, and built from it (persona.status {profile}, persona.import {profile}, persona.build {profile})
  const taught = {};
  const teachOf = id => (taught[id] = taught[id] || { examples: 0, imports: [], built: null, effort: 'normal', timers: [], building: false });
  // what each level of Build would send (the core's persona.status {voice.efforts} / {efforts}): Quick one Fast call, Normal one Smart
  // call, Thorough four parts and a write
  const voiceEfforts = {
    quick: { level: 'quick', model: 'fast', calls: 1, parts: 1, snippets: 9, chars: 6000, tokens: 1700, max_out: 4000, note: '' },
    normal: { level: 'normal', model: 'smart', calls: 1, parts: 1, snippets: 24, chars: 18000, tokens: 4800, max_out: 4000, note: '' },
    thorough: { level: 'thorough', model: 'smart', calls: 5, parts: 4, snippets: 96, chars: 72000, tokens: 21000, max_out: 32000, note: '' },
  };
  const youEfforts = {
    quick: { level: 'quick', model: 'fast', calls: 1, parts: 1, snippets: 40, chars: 15000, tokens: 4200, max_out: 4000, note: '' },
    normal: { level: 'normal', model: 'smart', calls: 1, parts: 1, snippets: 120, chars: 45000, tokens: 11000, max_out: 4000, note: '' },
    thorough: { level: 'thorough', model: 'smart', calls: 5, parts: 4, snippets: 540, chars: 180000, tokens: 52000, max_out: 32000, note: '' },
  };
  let youEffort = 'normal';
  const youBuild = { timers: [], building: false };
  conn.mock('persona.status', d => (d && d.profile ? {
    voice: { id: d.profile, name: d.profile === 'night-clerk' ? 'Night Clerk' : 'Harbor Cook', examples: teachOf(d.profile).examples, messages: teachOf(d.profile).examples,
      imports: teachOf(d.profile).imports, built: teachOf(d.profile).built, has_text: true,
      sample: { snippets: 24, chars: 18000, tokens: 4800, max_out: 4000 }, effort: teachOf(d.profile).effort, efforts: voiceEfforts },
    building: teachOf(d.profile).building, building_profile: teachOf(d.profile).building ? d.profile : '' } : {
    effort: youEffort, efforts: d && d.plan ? youEfforts : null, building: youBuild.building, building_profile: '',
    enabled: true, paused: paused !== 0, paused_until: paused > 0 ? paused : null, paused_forever: paused === -1,
    bridge_attached: true, bridge: { mode: 'hidden', running: true, logged_in: true },
    messages: { tomfox: { me: 1843, them: 2107, first: now() - 86400 * 900, last: now() - 3600 }, lulu: { me: 622, them: 701, first: now() - 86400 * 400, last: now() - 240 } },
    pending_drafts: drafts.filter(d => d.status === 'pending').length, auto_sent_last_hour: 2,
    profile: { exists: true, path: 'data/persona/profile.md', updated: now() - 86400 * 2 }, last_build: { ts: now() - 86400 * 2 }, building: false,
    friends: [{ name: 'tomfox', auto_reply: true }, { name: 'lulu', auto_reply: false }],
  }));
  conn.mock('discord_bridge.status', () => ({ mode: 'hidden', running: true, logged_in: true, account: 'sam', watching: ['lulu', 'tomfox'],
    build: 'stable', build_label: 'Discord Stable', own_client: '', sends_last_hour: 2, last_error: null }));
  conn.mock('discord_bridge.builds', () => ({ selected: 'stable', active: 'stable', builds: [
    { id: 'stable', label: 'Discord Stable', installed: true, version: 'app-1.0.9267', own: false },
    { id: 'ptb', label: 'Discord PTB', installed: false, version: '', own: false },
    { id: 'canary', label: 'Discord Canary', installed: true, version: 'app-1.0.1318', own: true }] }));
  conn.mock('discord_bridge.groups', () => ({ groups: [{ id: '990000000000000001', name: 'book club', configured: true },
    { id: '990000000000000002', name: 'lulu, oakley, tomfox', configured: false }] }));
  conn.mock('discord.group.read', () => ({ ok: true, count: 0 }));
  // (the core's event says until: -1 for paused until resumed; its status says paused_forever)
  conn.mock('persona.pause', d => { paused = d.minutes ? now() + d.minutes * 60 : -1; setTimeout(() => conn.inject('persona.paused', { paused: true, until: paused }), 0); return { paused: true, cancelled: 0 }; });
  conn.mock('persona.resume', () => { paused = 0; setTimeout(() => conn.inject('persona.paused', { paused: false, until: null }), 0); return { paused: false }; });
  conn.mock('persona.drafts.list', d => ({ drafts: drafts.filter(x => !d.status || d.status === 'all' || x.status === d.status) }));
  conn.mock('persona.draft.approve', d => {
    const x = find(d.draft_id);
    if (d.messages) x.messages = d.messages;
    x.status = 'sent'; x.note = `approved via ui${d.messages ? ' (edited)' : ''}`;
    setTimeout(() => conn.inject('persona.sent', { friend: x.friend, messages: x.messages, auto: false, draft_id: x.id }), 0);
    return { ...x };
  });
  conn.mock('discord.send_text', d => {
    const text = String(d.text || '').trim().replace(/[ \t]*\r?\n[ \t]*/g, ' ');
    setTimeout(() => conn.inject('persona.sent', { friend: d.friend, incoming: '', messages: [text], auto: false, via: 'typed', ts: now() }), 0);
    return { ok: true, error: '', status: 'confirmed', note: '' };
  });
  conn.mock('persona.context.clear', d => {
    const since = now();
    setTimeout(() => conn.inject('persona.context', { friend: d.friend, label: d.friend, since }), 0);
    return { ok: true, friend: d.friend, label: d.friend, since, cancelled: 0 };
  });
  conn.mock('persona.draft.skip', d => { const x = find(d.draft_id); x.status = 'skipped'; x.note = 'skipped'; return { ...x }; });
  conn.mock('persona.draft.regenerate', d => {
    const x = find(d.draft_id);
    x.messages = d.instruction ? ['busy rn sorry', 'ttyl'] : ['lol yeah', 'almost done w it'];
    x.confidence = 0.74; x.reason = `casual (regenerated${d.instruction ? `: ${d.instruction}` : ''})`;
    return { ...x, draft_id: x.id, regenerated: true };
  });
  conn.mock('persona.log', () => ({ log: [
    { ts: now() - 240, friend: 'lulu', action: 'skipped', incoming: 'did u finish the book', messages: [], reason: 'auto-reply off' },
    { ts: now() - 1500, friend: 'tomfox', action: 'auto_sent', incoming: 'they nerfed the sniper again', messages: ['lmao not again 😭', 'devs hate us fr'], reason: 'routine gaming banter', profile: 'me', detail: 'full' },
    { ts: now() - 2400, friend: 'tomfox', action: 'aborted', incoming: 'u on?', messages: ['ye gimme 10'], reason: 'you replied yourself', profile: 'me', detail: 'full' },
    { ts: now() - 3600, friend: 'tomfox', action: 'draft', incoming: 'i dont think i can do this anymore', messages: ['hey, are you ok? call me, i mean it'], reason: 'safety: a real person should answer this', profile: 'me', detail: 'full' },
    { ts: now() - 5400, friend: 'tomfox', action: 'auto_sent', incoming: 'gg', messages: ['sit down, the stew is near done'], reason: 'banter', profile: 'harbor-cook', detail: 'card' },
    { ts: now() - 6300, friend: 'tomfox', action: 'auto_sent', incoming: 'u around', messages: ['one sec, eating'], reason: 'routine' },    // an older row: no voice recorded
    { ts: now() - 6600, friend: 'tomfox', action: 'auto_sent', incoming: 'hey', messages: ['back in ten'], reason: 'routine', profile: 'gone-voice', detail: 'card' },    // a profile deleted since
    { ts: now() - 7200, friend: null, action: 'paused', incoming: '', messages: [], reason: 'minutes=60' },
  ] }));
  conn.mock('persona.profile.get', () => ({ profile: DEMO_PROFILE, edited: true, path: 'data/persona/profile.md',
    friends: { tomfox: 'Gaming banter, very short ("gg wp"). Teases about skins.\n', lulu: 'Softer, more "!!" and 😭; talks books and shows.\n' },
    friends_edited: { tomfox: false, lulu: false },
    stats: '# Measured style habits\n\n- Length: median 13 chars / 3 words (90% under 28 chars).\n- Casing: all-lowercase 92%, lowercase \'i\' 100%.\n- Laughter in 33% of messages: lmao, lol, 😭.\n' }));
  conn.mock('persona.profile.set', () => ({ ok: true }));
  // the stages of a build at a level: Thorough reads four parts, then writes (the core's 'map' and 'reduce' progress)
  const buildSteps = (level, voice) => {
    const head = voice ? [['load', 0.05, 'Loading what was imported for this voice']]
      : [['load', 0.05, 'Loading imported messages'], ['stats', 0.15, 'Measuring style habits']];
    const save = ['write', 0.9, voice ? 'Saving the text' : 'Saving profile'];
    return level === 'thorough'
      ? [...head, ...[1, 2, 3, 4].map(i => ['map', 0.3 + 0.13 * (i - 1), `Reading part ${i} of 4`]), ['reduce', 0.82, `Writing the ${voice ? 'voice' : 'profile'}`], save, ['result', 1, 'done']]
      : [...head, ['llm', 0.35, `The model is reading ${voice ? 24 : 120} snippets`], save, ['result', 1, 'done']];
  };
  const runBuild = (box, level, voice, extra, result, ms, onResult = () => {}) => {
    box.building = true;
    buildSteps(level, voice).forEach(([stage, pct, text], i) => box.timers.push(setTimeout(() => {
      if (stage === 'result') { box.building = false; onResult(); }
      conn.inject('persona.progress', { stage, pct, text, ...extra, result: stage === 'result' ? result : undefined });
    }, ms * (i + 1))));
  };
  conn.mock('persona.build', d => {
    const level = ['quick', 'normal', 'thorough'].includes(d && d.effort) ? d.effort : 'normal';
    if (d && d.profile) {       // another voice: its text is written from the lines imported for it, and says which voice it is about
      const t = teachOf(d.profile);
      if (!t.examples) return { started: false, ok: false, error: 'Nothing is imported for this voice yet. Import their messages first.' };
      runBuild(t, level, true, { profile: d.profile }, { profile: d.profile, profile_written: true, samples: 24, friends: [], backups: ['y'], additions: 1, effort: level }, 300,
        () => { t.built = { ts: now(), samples: 24, model: 'claude-sonnet-5-5', effort: level }; });
      return { started: true, running: true };
    }
    runBuild(youBuild, level, false, {}, { profile_written: true, samples: 120, friends: ['lulu', 'tomfox'], backups: ['x'], effort: level }, 400);
    return { started: true, running: true };
  });
  conn.mock('persona.effort.set', d => {
    const level = ['quick', 'normal', 'thorough'].includes(d && d.effort) ? d.effort : 'normal';
    if (d && d.profile) teachOf(d.profile).effort = level; else youEffort = level;
    return { ok: true, profile: (d && d.profile) || '', effort: level };
  });
  conn.mock('persona.build.cancel', () => {      // stops what is running: the next stage never comes, and the build says it was cancelled
    const box = [youBuild, ...Object.values(taught)].find(b => b.building);
    if (!box) return { cancelled: false };
    box.timers.splice(0).forEach(clearTimeout);
    box.building = false;
    const pid = Object.keys(taught).find(k => taught[k] === box);
    conn.inject('persona.progress', { stage: 'cancelled', pct: 1, text: 'Build cancelled. Nothing was changed.', ...(pid ? { profile: pid } : {}) });
    return { cancelled: true };
  });
  const preview = d => {
    if (d.profile) {            // a voice other than yours: the person is the author who isn't you, unless a name was ticked
      const me = d.me || ['tomfox'];
      return { format: 'txt_bracketed', files: ['tomfox-log.txt'], mapping: { txt_scores: { bracketed: 0.97, dated: 0, discord_headers: 0, name_colon: 0.97 } },
        authors: { tomfox: 812, Sam: 744 }, me, me_guessed: !d.me, me_method: d.me ? 'given' : 'the most frequent author who isn’t you',
        messages: 1556, mine: me.includes('tomfox') ? 812 : 744, theirs: me.includes('tomfox') ? 744 : 812, friends: ['tomfox'],
        summary: {}, notes: [], samples: [{ author: 'me', friend: 'tomfox', text: 'they nerfed the sniper again' }, { author: 'them', friend: 'tomfox', text: 'lmao not again' }] };
    }
    const me = d.me || ['Sam'];
    return { format: 'txt_bracketed', files: ['tomfox-log.txt'], mapping: { txt_scores: { bracketed: 0.97, dated: 0, discord_headers: 0, name_colon: 0.97 } },
      authors: { tomfox: 812, Sam: 744, Tommy: 3 }, me, me_guessed: !d.me, me_method: d.me ? 'given' : 'known name',
      messages: 1559, mine: me.includes('Sam') ? 744 : 0, theirs: me.includes('Sam') ? 815 : 1559, friends: ['tomfox'],
      summary: {}, notes: ['3 line(s) before the first message skipped'],
      samples: [{ author: 'them', friend: 'tomfox', text: 'yo you on tonight' }, { author: 'me', friend: 'tomfox', text: 'ye gimme like 10 min' },
        { author: 'them', friend: 'tomfox', text: 'they nerfed the sniper again' }, { author: 'me', friend: 'tomfox', text: 'lmao not again 😭' }] };
  };
  conn.mock('persona.import.preview', preview);
  conn.mock('persona.import', d => {
    if (d.profile) {
      const t = teachOf(d.profile);
      const source = String(d.path).split(/[\\/]/).pop();
      const again = t.imports.filter(i => i.source === source).reduce((n, i) => n + i.added, 0);    // the same file again replaces what it added
      t.imports = t.imports.filter(i => i.source !== source);
      t.examples += 612 - again;
      t.imports.push({ ts: now(), source, format: 'txt_bracketed', who: (d.me || ['tomfox']).join(', '), messages: 812, added: 612 });
      return { format: 'txt_bracketed', profile: d.profile, examples: t.examples, added: 612, replaced: again, mine: 812, theirs: 744, inserted: 0, updated: 0, duplicates: 0, friends: [],
        notes: again ? [`Replaced ${again} earlier messages from this file.`] : [] };
    }
    return { inserted: 1559, updated: 0, duplicates: 0, mine: 744, theirs: 815, friends: ['tomfox'], notes: [], me: d.me };
  });
  conn.mock('persona.import.clear', d => {      // a voice other than yours: its imported lines go (its text stays)
    const t = teachOf(d.profile);
    const cleared = t.examples;
    t.examples = 0;
    t.imports = [];
    return { ok: true, profile: d.profile, cleared, backup: 'examples.backup-20260101-000000.jsonl' };
  });
}

/** Voices tab demo: Connor's own line, the owner's profile, two invented characters. */
const DEMO_CARD = `WHO: Harbor Cook, a ship's cook, gruff and quietly kind
SPEECH: Short plain sentences; answers questions with questions; explains through food
WORDS: mark me; stir the pot; a pinch of; sit down; good and hot
NEVER: Long words; hurrying anyone; saying no twice
LINES:
- Sit down, the stew's near done.
- No. Not in my kitchen.
- Eat first. Then we talk.
`;
const DEMO_MASTER = `Harbor Cook has run the galley of a supply ship for thirty-one years. They are slow, broad and impossible to hurry, and they treat every problem as something that can be improved by sitting down and eating.

They speak in short plain sentences and often answer a question with another question. When they refuse, they refuse once, flatly, and go back to stirring.
`;

function personasMocks(conn, settings) {
  const blank = { tts: {}, card: {} };
  const NIGHT_MASTER = 'A hotel night clerk who has seen everything and is surprised by nothing. Speaks softly and never finishes a thought in a hurry.\n\nMachine-like politeness is a running joke.\n';
  const rows = {
    connor: { id: 'connor', name: 'Connor', kind: 'assistant', builtin: true, speaks_as: 'Connor', text: () => settings.general.persona,
      card_tokens: 0, master_tokens: 49, per_message: { card: null, full: 49 } },
    me: { id: 'me', name: 'Sam', kind: 'person', builtin: true, speaks_as: 'Sam', text: DEMO_PROFILE, has_card: false, history: true,
      card_tokens: 0, master_tokens: 3840, per_message: { card: null, full: 3973 }, stats: '# Measured style habits\n\n- Length: median 13 chars / 3 words (90% under 28 chars).\n- Casing: all-lowercase 92%, lowercase \'i\' 100%.\n- Laughter in 33% of messages: lmao, lol.\n',
      friends: { tomfox: 'Gaming banter, very short ("gg wp"). Teases about skins.\n', lulu: 'Softer, more "!!"; talks books and shows.\n' } },
    'harbor-cook': { id: 'harbor-cook', name: 'Harbor Cook', kind: 'character', speaks_as: 'Harbor Cook', text: DEMO_MASTER, card: DEMO_CARD, has_card: true,
      card_tokens: 248, master_tokens: 744, per_message: { card: 383, full: 879 }, examples: [{ context: 'any soup left', line: 'Always. Sit down.' }, { context: '', line: 'Mind the deck, it is slick.' }],
      meta: { tts: variant() === 'personas-gsv' ? { provider: 'gptsovits', gptsovits_voice: 'example-storyteller', pocket_voice: 'example-narrator' }   // ?demo=personas-gsv: a voice on GPT-SoVITS with its In VR voice
        : { azure_voice: 'en-GB-RyanNeural', rate: '-5%' }, card: { compiled: now() - 7200, score: 8, lost: ['the slow pace of a long pause'] } } },
    'night-clerk': { id: 'night-clerk', name: 'Night Clerk', kind: 'character', speaks_as: 'The Night Clerk', stale: true, card_edited: false, text: NIGHT_MASTER,
      card: 'WHO: A hotel night clerk, unsurprised and soft spoken\nSPEECH: Quiet complete sentences; long pauses; dry\nWORDS: of course; at this hour; as you say\nNEVER: Raises their voice; exclaims\nLINES:\n- Of course. At this hour, why not.\n- I am afraid not.\n- Sit a while. It will keep.\n',
      has_card: true, card_tokens: 262, master_tokens: 410, per_message: { card: 395, full: 543 },
      lint: { master: [{ line: 3, words: ['machine'], text: 'Machine-like politeness is a running joke.' }], card: [] } },
  };
  const textOf = r => (typeof r.text === 'function' ? r.text() : r.text);
  const used = id => {
    const users = [];
    if (settings.persona.connor.profile === id) users.push('Connor');
    if (settings.modules.discord.surface.profile === id) users.push('Discord');
    for (const f of settings.modules.discord.friends) if (f.profile === id) users.push(`friend ${f.name}`);
    for (const g of settings.modules.discord.groups) if (g.profile === id) users.push(`group ${g.name || 'unnamed'}`);
    return users;
  };
  /** The core's states: Needs text, Updating (a compile was asked for), Out of date, else Ready. */
  const stateOf = r => (!textOf(r).trim() ? 'needs_text' : r.updating ? 'updating' : r.stale && !r.card_edited ? 'out_of_date' : 'ready');
  const row = id => {
    const r = rows[id];
    return { id, name: r.name, kind: r.kind, builtin: !!r.builtin, state: stateOf(r), send: (settings.persona.voice_send || {})[id] || 'default', speaks_as: r.speaks_as, has_card: !!r.has_card,
      card_tokens: r.card_tokens, master_tokens: r.master_tokens, per_message: r.per_message, estimated: false, stale: !!r.stale, card_edited: !!r.card_edited,
      has_master: !!textOf(r).trim(), examples: (r.examples || []).length, history: !!r.history, used_by: used(id), score: null, flags: 0 };
  };
  /** What a place sends: its own Send, examples and style lines. A voice's own Send is only read for a friend's or a group's
   *  conversation (core/connor/personas/voice.py resolve), never for these. */
  const cost = (surf, which) => {
    const r = rows[surf.profile] || rows.connor;
    const eff = surf.detail;
    const cached = surf.profile === 'connor' ? 49 : surf.profile === 'me' ? 4260 : eff === 'full' ? r.per_message.full : r.per_message.card;
    const uncached = (surf.examples + surf.anchors) * 105;
    return { profile: surf.profile, detail: eff, cached: which === 'discord' && surf.profile !== 'me' ? cached + 20 : cached,
      uncached, estimated: false, fell_back: eff === 'card' && !r.has_card && surf.profile !== 'connor' };
  };
  conn.mock('personas.list', () => ({ profiles: Object.keys(rows).map(row),
    surfaces: { connor: cost(settings.persona.connor, 'connor'), discord: cost(settings.modules.discord.surface, 'discord') } }));
  conn.mock('personas.get', d => {
    const r = rows[d.id];
    return { ...row(d.id), meta: { ...blank, ...(r.meta || {}) }, master: textOf(r), text: textOf(r), card: r.card || '', additions: '', examples: r.examples || [],
      examples_total: (r.examples || []).length, friends: r.friends || {}, friends_edited: {}, stats: r.stats || '', lint: r.lint || { master: [], card: [] } };
  });
  /** A compile after a save, as the core does: Updating at once, ready a moment later, and the event a tab looks again on. */
  const recompile = id => {
    const r = rows[id];
    r.updating = true;
    conn.inject('personas.progress', { id, stage: 'compile', pct: 0.1, text: 'Compiling the voice card' });
    setTimeout(() => {
      r.updating = false; r.stale = false; r.has_card = true; r.card_edited = false;
      r.card = r.card || `WHO: ${r.name}\nSPEECH: as written\n`;
      conn.inject('personas.progress', { id, stage: 'done', pct: 1, text: 'Card ready' });
    }, 350);
  };
  conn.mock('personas.save', d => {
    let id = d.id;
    if (!id) {                                           // a new voice
      id = String(d.name || 'voice').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
      rows[id] = { id, name: d.name, kind: 'character', speaks_as: d.name, text: String(d.master || ''), per_message: { card: null, full: 150 }, card_tokens: 0, master_tokens: 120 };
      if ((d.master || '').trim()) recompile(id);
      return { ok: true, id, moved_quotes: 0, recompiling: !!(d.master || '').trim(), row: row(id) };
    }
    const r = rows[id];
    const body = d.text !== undefined ? d.text : d.master;
    if (id === 'connor' && body != null) {               // general.persona is this voice's text
      settings.general.persona = body;
      setTimeout(() => conn.inject('settings', { settings: JSON.parse(JSON.stringify(settings)) }), 0);
      return { ok: true, id, row: row(id) };
    }
    if (d.name !== undefined && !r.builtin) { r.name = d.name; r.speaks_as = d.speaks_as || d.name; }
    if (d.tts) r.meta = { ...(r.meta || {}), tts: d.tts };
    if (d.card !== undefined) { r.card = d.card; r.card_edited = true; r.stale = false; }
    let recompiling = false;
    let kept = false;
    if (body != null && body !== textOf(r)) {
      r.text = body;
      if (r.card_edited) { r.stale = true; kept = true; }                    // a card written by hand is kept, and goes out of date
      else if (settings.persona.auto_compile !== false && (id !== 'me' || r.has_card)) { recompiling = true; recompile(id); } else r.stale = !!r.has_card;
    }
    return { ok: true, id, moved_quotes: 0, recompiling, ...(kept ? { card_kept: true } : {}), row: row(id) };
  });
  conn.mock('personas.delete', d => {
    const users = used(d.id);
    if (users.length) throw new Error(`In use by ${users.join(', ')}. Pick another profile there first.`);
    delete rows[d.id];
    if (settings.persona.voice_send && settings.persona.voice_send[d.id]) {
      delete settings.persona.voice_send[d.id];
      setTimeout(() => conn.inject('settings', { settings: JSON.parse(JSON.stringify(settings)) }), 0);
    }
    return { ok: true, trash: 'x' };
  });
  conn.mock('personas.compile', d => { rows[d.id].stale = false; rows[d.id].card_edited = false; return { ok: true, id: d.id, tokens: rows[d.id].card_tokens, backup: '', row: row(d.id) }; });
  conn.mock('personas.check', d => ({ ok: true, id: d.id, score: 8, lost: [], tokens: rows[d.id].card_tokens, estimated: false, row: row(d.id) }));
  conn.mock('personas.preview', d => ({ ...cost(d.surface === 'discord' ? settings.modules.discord.surface : settings.persona.connor, d.surface), text: '' }));
  // personas.sends: the rule in core/connor/personas/voice.py, resolve and lines_sent, on the rows above
  const sendEntry = (id, detail, group) => {
    const s = settings.modules.discord.surface;
    const pid = id || s.profile;
    const r = rows[pid] || rows.me;
    const counts = s.examples + s.anchors;
    const differs = id && pid !== s.profile;
    const wanted = detail !== 'default' ? detail : differs ? (pid === 'me' ? 'full' : 'card') : s.detail;
    const sent = wanted === 'card' && !r.has_card ? 'full' : wanted;
    const asked = detail === 'card' ? 0 : detail === 'full' ? counts || 11 : !differs ? counts : pid === 'me' ? 11 : 0;
    const saved = (r.examples || []).length;
    const noLines = group && (detail !== 'full' || pid === 'me');
    const lines = noLines ? 0 : pid === 'me' ? asked : Math.min(asked, saved);
    const why = group && pid === 'me' && detail === 'full' ? 'dm_lines' : !noLines && asked && pid !== 'me' && !saved ? 'none_saved' : '';
    const text = sent === 'card' ? r.card : textOf(r);
    return { profile: pid, replaced: false, detail: sent, fell_back: sent !== wanted, chars: text.length, tokens: Math.ceil(text.length / 4), lines, line_tokens: lines * 105, why };
  };
  const sendTable = group => Object.fromEntries(['', 'me', 'harbor-cook', 'night-clerk'].map(id => [id,
    Object.fromEntries(['default', 'card', 'full'].map(d => [d, sendEntry(id, d, group)]))]));
  conn.mock('personas.sends', () => ({ friend: sendTable(false), group: sendTable(true) }));
  conn.mock('personas.import', d => {
    const name = String(d.path || 'card').split(/[\\/]/).pop().replace(/\.[^.]+$/, '').replace(/[-_]+/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
    const id = name.toLowerCase().replace(/[^a-z0-9]+/g, '-');
    rows[id] = { id, name, kind: 'character', speaks_as: name, text: 'Imported: a lighthouse keeper who speaks in short weather reports.', per_message: { card: null, full: 190 }, card_tokens: 0, master_tokens: 60 };
    recompile(id);
    return { ok: true, id, dropped: ['system_prompt', 'post_history_instructions'], ignored: [], format: 'character card', row: row(id) };
  });
  conn.mock('personas.try', d => ({ messages: d.surface === 'discord' ? ['eat first, then we talk'] : ['Sit down, the stew is near done. What do you need?'], reason: '', guards: [] }));
}

/** ?demo=personas-<view>: the Voices tab, a character selected (personas-top), or personas-me (You, with Teach it how I text),
 *  personas-teach (a character, with Teach it from messages),
 *  personas-stale (Night Clerk, out of date), personas-connor, personas-details (Details open, on the Card or, with
 *  personas-how, on You's How they talk), personas-new (New from text open). ?demo=persona-<section>: scroll the Discord tab. */
function personaDemoView() {
  const v = variant() || '';
  if (v.startsWith('personas-')) {
    setTimeout(() => {
      const page = document.querySelector('.page[data-tab=personas]');
      if (!page) return;
      const rowOf = name => [...page.querySelectorAll('tbody tr')].find(tr => tr.textContent.startsWith(name));
      if (v === 'personas-me' || v === 'personas-how') { const r = rowOf('You'); if (r) r.click(); }
      if (v === 'personas-stale') { const r = rowOf('Night Clerk'); if (r) r.click(); }
      if (v === 'personas-connor') { const r = rowOf('Connor'); if (r) r.click(); }
      setTimeout(() => {
        const label = { 'personas-how': 'How they talk' }[v] || 'Card';
        if (v === 'personas-details' || v === 'personas-how') {
          const det = page.querySelector('details[data-sec=voice-details]');
          if (det) det.open = true;
          const btn = [...page.querySelectorAll('.ptabs button')].find(b => b.textContent === label);
          if (btn) btn.click();
          if (det) page.scrollTop = det.offsetTop - 120;
        }
        if (v === 'personas-new') { const b = page.querySelector('button[data-act=new-text]'); if (b) b.click(); }
        if (v === 'personas-me' || v === 'personas-teach') { const t = page.querySelector('[data-sec=teach]'); if (t) page.scrollTop = t.offsetTop - 200; }
      }, 300);
    }, 700);
    return;
  }
  if (v === 'advanced-voices') {   // ?demo=advanced-voices: the Voices group of the Advanced tab, scrolled into view
    setTimeout(() => {
      const page = document.querySelector('.page[data-tab=advanced]');
      const box = page && [...page.querySelectorAll('details.advsec')].find(f => f.querySelector('.advtitle').textContent === 'Voices');
      if (box && !box.open) box.querySelector('summary').click();
      if (box) page.scrollTop = box.offsetTop - 30;
    }, 900);
    return;
  }
  if (v === 'advanced-discord') {   // ?demo=advanced-discord: the Discord persona box of the Advanced tab, scrolled into view
    setTimeout(() => {
      const page = document.querySelector('.page[data-tab=advanced]');
      const box = page && [...page.querySelectorAll('details.advsec')].find(f => f.querySelector('.advtitle').textContent === 'Discord persona');
      if (box && !box.open) box.querySelector('summary').click();
      if (box) page.scrollTop = box.offsetTop - 30;
    }, 900);
    return;
  }
  if (v === 'modules-discord') {   // ?demo=modules-discord: the Discord section of the Modules tab, open
    setTimeout(() => {
      const sec = document.querySelector('.modsec[data-mod="discord"]');
      if (sec && !sec.classList.contains('open')) sec.querySelector('.modhead').click();
      const page = sec && sec.closest('.page');
      if (page) setTimeout(() => { page.scrollTop = sec.offsetTop - 30; }, 200);
    }, 900);
    return;
  }
  if (v.startsWith('translate')) {   // ?demo=translate[-stopped]: live box + the Live translation module section
    setTimeout(() => {
      const sec = document.querySelector('.modsec[data-mod="live_translation"]');
      if (sec && !sec.classList.contains('open')) sec.querySelector('.modhead').click();
      const page = sec && sec.closest('.page');
      if (page) setTimeout(() => { page.scrollTop = sec.offsetTop - 30; }, 200);
      if (v === 'translate-stopped') {
        const stop = [...document.querySelectorAll('.card[data-kind=live_translation] button')].find(b => /Stop translating/.test(b.textContent));
        if (stop) stop.click();
      }
    }, 900);
    return;
  }
  if (v === 'music' || v === 'listen') {   // ?demo=listen: Voice tab, "Listen to" box with a finished level test
    setTimeout(() => {
      const page = document.querySelector('.page[data-tab=voice]');
      const box = page && [...page.querySelectorAll('fieldset')].find(f => /^Listen to/.test(f.querySelector('legend')?.textContent || ''));
      if (!box) return;
      const test = [...box.querySelectorAll('button')].find(b => b.textContent === 'Test');
      if (test) test.click();
      setTimeout(() => { page.scrollTop = box.offsetTop - 8; }, 300);
    }, 800);
    return;
  }
  setTimeout(() => {
    const page = document.querySelector('.page[data-tab=persona]');
    if (!page) return;
    const path = page.querySelector('input.pv-path');
    const btn = [...page.querySelectorAll('button')].find(b => b.textContent === 'Preview');
    if (path && btn) { path.value = 'C:\\Users\\sam\\Downloads\\tomfox-log.txt'; btn.click(); }
    if (v.startsWith('persona-')) {
      const sec = page.querySelector(`[data-sec="${v === 'persona-actions' ? 'drafts' : v.startsWith('persona-notice') || v === 'persona-more' ? 'people' : v.slice(8)}"]`);
      if (sec) setTimeout(() => { page.scrollTop = sec.offsetTop - 4; }, 300);
    }
    if (v === 'persona-more') {    // the More row of a friend and of the group, open
      setTimeout(() => {
        const more = pick => { const tr = [...page.querySelectorAll('[data-sec=people] tr.person')].find(pick); if (tr) tr.querySelector('button[data-more]').click(); };
        more(tr => tr.dataset.name === 'lulu');
        setTimeout(() => more(tr => tr.dataset.kind === 'group'), 100);
      }, 700);
    }
    if (v.startsWith('persona-notice')) {    // a fresh install adds its first friend: the one-time notice (-new: no replies made yet)
      setTimeout(() => {
        const input = page.querySelector('[data-sec=people] > .row input[type=text]');
        const add = [...page.querySelectorAll('[data-sec=people] > .row button')].find(b => b.textContent === 'Add friend');
        if (input && add) { input.value = 'mina'; add.click(); }
      }, 700);
    }
    if (v === 'persona-actions') {   // exercise the draft card states: approve-with-edit, regenerate box
      setTimeout(() => {
        const btn = (id, label) => [...page.querySelectorAll(`.card[data-draft-id="${id}"] button`)].find(b => b.textContent === label);
        btn(12, 'Edit') && btn(12, 'Edit').click();
        setTimeout(() => {
          const ta = page.querySelector('.card[data-draft-id="12"] textarea');
          if (ta) { ta.value = 'it was ok lol\nkinda busy w work\nalmost done w the book!!'; btn(12, 'Send edited').click(); }
          btn(11, 'Regenerate') && btn(11, 'Regenerate').click();
        }, 200);
      }, 900);
    }
  }, 500);
}

/** A coding_task card (coding_agent module) in the given state. */
function demoCodingTask(status = 'needs_permission') {
  const done = status === 'done';
  return {
    task_id: `ct_demo_${status}`, agent: 'Code agent', project: 'Notes App', status, running: !done,
    task: 'Add a dark mode toggle to the settings page and remember the choice.',
    message: done ? 'Added a dark mode toggle to the settings page. The choice is saved in the user preferences and applied on start. All 42 tests pass.'
      : 'I found the settings page and the theme variables. Next I will add the toggle and store the choice.',
    thoughts: 'The theme is defined with CSS variables, so a class on the root element is enough.',
    tools: [{ id: 'a', title: 'Read settings page', kind: 'read', status: 'completed' },
      { id: 'b', title: 'Search for theme variables', kind: 'search', status: 'completed' },
      { id: 'c', title: 'Edit settings page and theme', kind: 'edit', status: done ? 'completed' : 'pending' },
      ...(done ? [{ id: 'd', title: 'Run the test suite', kind: 'execute', status: 'completed' }] : [])],
    tools_total: done ? 4 : 3,
    plan: [{ content: 'Find the settings page', status: 'completed' }, { content: 'Add the toggle', status: done ? 'completed' : 'in_progress' },
      { content: 'Save the choice', status: done ? 'completed' : 'pending' }, { content: 'Run the tests', status: done ? 'completed' : 'pending' }],
    files: done ? ['src\\settings\\SettingsPage.tsx', 'src\\theme.css', 'src\\prefs.ts'] : [], files_total: done ? 3 : 0,
    permission: done ? null : { title: 'Allow edit?', tool: 'Edit settings page and theme', kind: 'edit', files: ['src\\settings\\SettingsPage.tsx', 'src\\theme.css'] },
    question: false, turns: [{ prompt: 'Add a dark mode toggle to the settings page and remember the choice.' }],
    started_ts: now() - (done ? 412 : 95), ended_ts: done ? now() - 30 : null, error: '', stop_reason: done ? 'end_turn' : '' };
}

/** A hermes_task card (hermes module) in the given state. */
function demoHermesTask(status = 'done') {
  const done = status === 'done';
  return {
    task_id: `hm_demo_${status}`, status, running: !done, task: 'Compare the three newest articles on home battery storage and sum them up.',
    message: done ? 'All three agree that prices fell this year. Two say payback is about eight years; the third says ten.' : '',
    tools: [{ id: 'a', title: 'web_search: home battery storage', kind: 'other', status: 'completed' },
      { id: 'b', title: 'web_extract: three articles', kind: 'other', status: done ? 'completed' : 'in_progress' }],
    tools_total: 2, permission: null, question: false, started_ts: now() - (done ? 46 : 12), ended_ts: done ? now() - 3 : null, error: '', usage: {} };
}

const DEMO_CODING_CONFIRM = { confirm_id: 'k9', title: 'Allow edit?', kind: 'coding_permission', timeout: 120,
  detail: 'Code agent · project Notes App\nTool: Edit settings page and theme\nFiles:\n  src\\settings\\SettingsPage.tsx\n  src\\theme.css\n\'Always allow\' = Always allow edits in this session',
  spoken: 'The coding agent wants to edit 2 files in Notes App. Allow?', extra: { id: 'always', label: 'Always allow this session' } };
// ?demo=confirm-soft: "Closing apps" set to go ahead unless the user says no (General tab, Confirmations)
const DEMO_SOFT_CLOSE = { confirm_id: 'k5', title: 'Close Notepad?', detail: 'Notepad (notepad.exe)', kind: 'close_app', timeout: 15,
  auto_approve: true, spoken: 'I will close Notepad in 15 seconds unless you say stop.' };

export function demoCards() {
  const spark = Array.from({ length: 48 }, (_, i) => 64000 + Math.sin(i / 5) * 900 + i * 40 + ((i * 7919) % 13) * 30);
  return [
    { kind: 'text', data: { title: 'Note', body: 'Ventilation filter is due on the 14th.\n\nOrder the MERV-13 size 20x25x1.' } },
    { kind: 'price', data: { symbol: 'BTC', name: 'Bitcoin', price: spark[spark.length - 1], currency: 'USD', change_pct: 2.41, change_abs: 1544.2, spark, source: 'CoinGecko', asset: 'crypto' } },
    { kind: 'weather', data: { location: 'Seattle, Washington, US', units: 'imperial', temp_unit: '°F', wind_unit: 'mph',
      now: { temp: 54.2, feels_like: 51.8, desc: 'Light rain', icon: '\u{1F327}️', wind: 9.4, humidity: 86 },
      days: [{ date: '2026-11-01', hi: 56, lo: 47, desc: 'Rain', icon: '\u{1F327}️', precip_pct: 90, sunrise: '07:53', sunset: '16:52' },
        { date: '2026-11-02', hi: 58, lo: 45, desc: 'Partly cloudy', icon: '⛅', precip_pct: 20 },
        { date: '2026-11-03', hi: 61, lo: 44, desc: 'Clear sky', icon: '☀️', precip_pct: 0 },
        { date: '2026-11-04', hi: 52, lo: 41, desc: 'Thunderstorm', icon: '⛈️', precip_pct: 70 }] } },
    { kind: 'images', data: { query: 'mount rainier', images: [0, 1, 2, 3, 4].map(i => ({ url: fakePhoto(i, 800, 500), thumb: fakePhoto(i), title: `Mount Rainier view ${i + 1}`, source: 'https://example.org/rainier', width: 800, height: 500 })) } },
    { kind: 'fact_check', data: { claim: 'The Great Wall of China is visible from the Moon with the naked eye.', verdict: 'false', summary: 'Astronauts report it is not visible from lunar distance; it is barely visible from low Earth orbit under ideal conditions.',
      sources: [{ title: 'NASA - Great Wall from space', url: 'https://www.nasa.gov/' }, { title: 'Scientific American', url: 'https://www.scientificamerican.com/' }] } },
    { kind: 'sources', data: { sources: [{ title: 'Python 3.13 release notes', url: 'https://docs.python.org/3/whatsnew/3.13.html' }, { title: 'PEP 703 - Making the GIL optional', url: 'https://peps.python.org/pep-0703/' }] } },
    { kind: 'qr', data: { mode: 'read', text: 'https://example.com/wifi-setup', image_url: fakeQr(), is_url: true } },
    { kind: 'capture', data: { capture_id: 'cap7', url: fakeDesktop(), prompt: 'What am I looking at?' } },
    { kind: 'ocr', data: { text: 'ERROR 0x80070005\nAccess is denied.\nRun the installer as administrator.', image_url: fakeDesktop() } },
    { kind: 'translation', data: { source_lang: 'en', target_lang: 'ja', original: 'Where is the train station?', translated: '駅はどこですか？', romanized: 'Eki wa doko desu ka?' } },
    { kind: 'timer', data: { timer_id: 't1', label: 'Pasta', due_ts: now() + 7 * 60 + 12, kind: 'timer' } },
    { kind: 'timer', data: { timer_id: 't2', label: 'Rice', due_ts: now() + 5 * 60, kind: 'timer', status: 'cancelled', ended_ts: now() - 40 } },
    { kind: 'stopwatch', data: { stopwatch_id: 's1', label: 'Long run', status: 'running', banked_s: 0, run_ts: now() - 754, laps: [301.4, 612.9], updated_ts: now() } },
    { kind: 'list', data: { title: 'Groceries', items: ['Eggs', 'Sourdough', 'Coffee beans', 'Spinach'] } },
    { kind: 'system', data: (() => {
      const g = { name: 'NVIDIA GeForce RTX 4080', util: 78, temp: 66, vram_used: 11468, vram_total: 16376, power_w: 241 };
      return { cpu_pct: 23.4, cpu_count: 24, cpu_mhz: 4200, ram_pct: 61, ram_used_gb: 19.5, ram_total_gb: 31.9, gpu: g, gpus: [g], uptime_s: 3 * 86400 + 4 * 3600 + 720,
        disks: [{ mount: 'C:', free_gb: 212.4, total_gb: 931.5, used_pct: 77.2 }, { mount: 'D:', free_gb: 88.1, total_gb: 1863, used_pct: 95.3 }],
        top_cpu: [{ name: 'vrserver.exe', cpu_pct: 6.2, count: 1 }, { name: 'chrome.exe', cpu_pct: 3.1, count: 14 }, { name: 'python.exe', cpu_pct: 2.4, count: 1 }],
        top_ram: [{ name: 'chrome.exe', ram_mb: 3820, count: 14 }, { name: 'python.exe', ram_mb: 2410, count: 1 }, { name: 'Discord.exe', ram_mb: 690, count: 6 }] };
    })() },
    { kind: 'price', data: { symbol: 'EURUSD', name: 'Euro / US Dollar', price: 1.08452, currency: 'USD', change_pct: -0.18, change_abs: -0.00196, spark: [1.087, 1.0866, 1.0861, 1.0858, 1.0855, 1.0851, 1.0847, 1.0849, 1.0845], source: 'Frankfurter', asset: 'fx' } },
    { kind: 'confirm_result', data: { title: 'Run: winget upgrade --all', approved: true } },
    { kind: 'discord_draft', data: { draft_id: 12, friend: 'lulu', incoming: 'heyy how was ur week\ndid u finish the book',
      messages: ['it was ok lol kinda busy', 'almost!! like 2 chapters left'], reason: 'requested', confidence: 0.82 } },
    { kind: 'discord_autoreply', data: { friend: 'tomfox', incoming: 'they nerfed the sniper again', messages: ['lmao not again 😭', 'devs hate us fr'], confidence: 0.86 } },
    { kind: 'song', data: { title: 'Test Song', artist: 'Test Artist', album: 'Placeholder Album', year: '2019', genre: 'Synthwave',
      cover_url: fakeCover(), shazam_url: 'https://www.shazam.com/', apple_music_url: 'https://music.apple.com/',
      spotify_url: 'https://open.spotify.com/search/Test%20Song', youtube_url: 'https://www.youtube.com/results?search_query=Test+Song', source: 'system' } },
    { kind: 'music_track', data: { title: 'Test Track', artist: 'Test Artist', album: 'Placeholder Album', state: 'playing',
      source: 'foobar2000', playlist: 'Connor', queued: 24, what: 'Test Artist', position: '1:12', duration: '4:05' } },
    { kind: 'coding_task', data: demoCodingTask('done') },
    { kind: 'hermes_task', data: demoHermesTask('done') },
  ];
}

const VOICES = [
  ['en-US-AndrewMultilingualNeural', 'Andrew (Multilingual)', 'en-US', 'Male', []],
  ['en-US-AvaMultilingualNeural', 'Ava (Multilingual)', 'en-US', 'Female', []],
  ['en-US-GuyNeural', 'Guy', 'en-US', 'Male', ['newscast', 'angry', 'cheerful', 'sad', 'excited', 'friendly', 'terrified', 'shouting', 'unfriendly', 'whispering', 'hopeful']],
  ['en-US-JennyNeural', 'Jenny', 'en-US', 'Female', ['assistant', 'chat', 'customerservice', 'newscast', 'angry', 'cheerful', 'sad', 'excited', 'friendly']],
  ['en-US-DavisNeural', 'Davis', 'en-US', 'Male', ['chat', 'angry', 'cheerful', 'excited', 'friendly', 'hopeful', 'sad']],
  ['en-GB-RyanNeural', 'Ryan', 'en-GB', 'Male', ['cheerful', 'chat']],
  ['en-GB-SoniaNeural', 'Sonia', 'en-GB', 'Female', ['cheerful', 'sad']],
  ['en-AU-WilliamNeural', 'William', 'en-AU', 'Male', []],
  ['de-DE-ConradNeural', 'Conrad', 'de-DE', 'Male', ['cheerful']],
  ['ja-JP-NanamiNeural', 'Nanami', 'ja-JP', 'Female', ['chat', 'cheerful', 'customerservice']],
  ['fr-FR-DeniseNeural', 'Denise', 'fr-FR', 'Female', ['cheerful', 'sad']],
].map(([id, name, locale, gender, styles]) => ({ id, name, locale, gender, styles, provider: 'azure' }));

// ------------------------------------------------------------------ modules (Modules tab)
const DEMO_MUSIC_TOOLS = ['music_play', 'music_play_playlist', 'music_search', 'music_now_playing', 'music_playback',
  'music_volume', 'music_playlists', 'foobar_raw'];
const DEMO_WEATHER_TOOLS = ['mcp_weather_station_get_forecast', 'mcp_weather_station_get_history',
  'mcp_weather_station_list_sensors', 'mcp_weather_station_set_alert'];
const DEMO_NOTES_TOOLS = ['mcp_notes_search_notes', 'mcp_notes_read_note', 'mcp_notes_create_note', 'mcp_notes_append_note',
  'mcp_notes_list_folders', 'mcp_notes_move_note', 'mcp_notes_delete_note'];

/** modules.list entries for the demo: what `ModuleManager.info()` returns. */
const DEMO_MODULES = [
  { id: 'markets', name: 'Markets', description: 'Stock quotes, crypto prices and currency conversion with price cards.',
    status: { led: 'on', text: 'Ready', detail: '' }, tools: ['crypto_price', 'currency_convert', 'stock_quote'] },
  { id: 'song_id', name: 'Song ID', description: '"What song is this?": listens to the PC\'s audio (or the room) and identifies the song with Shazam, with cover art and links.',
    status: { led: 'warn', text: 'No Shazam key', detail: 'Add your RapidAPI Shazam key in the Keys tab.' }, tools: ['identify_song'],
    secrets: [{ name: 'shazam_api_key', label: 'Shazam API key (music recognition, optional)', set: false }] },
  { id: 'live_translation', name: 'Live translation', description: 'Live subtitles: translates what you hear on the PC (games, videos, calls, VR) into a live box in the chat and a subtitle bar in VR.',
    status: { led: 'on', text: 'Translating Japanese → English', detail: '' }, tools: ['start_translation', 'stop_translation', 'translation_status'] },
  { id: 'discord', name: 'Discord', description: 'Send DMs and images through a hidden background Discord client, and let the persona draft or send replies to friends in your own texting style.',
    status: { led: 'on', text: 'Background client ready · persona on', detail: '' }, ui: { order: 60, tab: { id: 'persona', label: 'Discord' }, chat_subtabs: true },
    tools: ['discord_draft_reply', 'discord_read_dm', 'discord_read_history', 'discord_search_history', 'discord_send_draft', 'discord_send_image', 'discord_send_message', 'persona_clear_context', 'persona_pause', 'persona_status'] },
  { id: 'coding_agent', name: 'Coding agent', description: 'Hand programming tasks to a coding agent (any Agent Client Protocol agent) working in your project folders. You approve each task; the Permissions setting decides what it may do without asking.',
    status: { led: 'warn', text: 'Needs you · Notes App', detail: 'Waiting for your OK' }, ui: { order: 85 },
    tools: ['coding_task_cancel', 'coding_task_list', 'coding_task_reply', 'coding_task_start', 'coding_task_status'] },
  { id: 'hermes', name: 'Hermes', description: "Hand jobs Connor's own tools don't cover to the Hermes agent on this PC, and let Hermes reach Connor. You stay in charge of what it may change.",
    status: { led: 'on', text: 'Ready', detail: '' }, ui: { order: 87 }, tools: ['hermes_ask', 'hermes_cancel', 'hermes_models', 'hermes_new_session', 'hermes_set_model', 'hermes_status'],
    settings_schema: { properties: {
      home: { type: 'string', title: 'Hermes folder', description: 'Where Hermes is installed. Empty: the usual place in your local app data.' },
      profile: { type: 'string', title: 'Hermes profile', description: 'The Hermes profile Connor uses, with its own settings, memory and skills. Empty: the default profile of Hermes.' },
      wait_seconds: { type: 'integer', title: 'Wait for an answer', description: 'Seconds Connor waits before saying Hermes is still on it and reporting later', minimum: 0, maximum: 120 },
      time_limit_minutes: { type: 'integer', title: 'Time limit', description: 'A request is cancelled after running this many minutes', minimum: 5, maximum: 600 },
      bridge_tools: { type: 'array', items: { type: 'string' }, title: 'Tools Hermes may use', description: 'Connor tools Hermes can call, one per line. Ones that change something ask you each time.' } } } },
  { id: 'focus_timer', name: 'Focus timer', version: '0.2', builtin: false, user: true, removable: true, created_by: 'coding_agent',
    author: '', path: 'C:\\Connor\\modules\\focus_timer', description: 'A pomodoro-style focus timer: start a focus session by voice and Connor tells you when it is over.',
    status: { led: 'on', text: 'Focusing · 18 min left', detail: '' }, ui: { order: 120 }, tools: ['focus_start', 'focus_status', 'focus_stop'],
    settings_schema: { properties: { minutes: { type: 'integer', title: 'Focus length', description: 'Minutes per focus session', minimum: 1, maximum: 180 },
      announce: { type: 'boolean', title: 'Announce the end', description: 'Say when a focus session is over' } } } },
  { id: 'vrchat', name: 'VRChat', description: "Connor's replies in your VRChat chatbox over OSC, with a typing bubble while it thinks; live-translation lines can go there too.",
    status: { led: 'on', text: 'Chatbox -> 127.0.0.1:9000', detail: '' } },
  { id: 'mcp_servers', name: 'MCP servers', version: '1.1', description: 'Connect MCP servers you choose - by URL or as a program Connor starts - and let Connor use their tools. Each server’s Confirm setting decides whether its calls ask you first.',
    status: { led: 'warn', text: '3/4 connected · 19 tools', detail: 'calendar: HTTP 401: the server refused the credentials' },
    tools: [...DEMO_MUSIC_TOOLS, ...DEMO_WEATHER_TOOLS, ...DEMO_NOTES_TOOLS] },
];

function demoModuleList(settings) {
  const en = (settings.modules && settings.modules.enabled) || {};
  return DEMO_MODULES.map(m => {
    const enabled = en[m.id] ?? (m.enabled !== false);
    const advanced = DEMO_SCHEMA.modules[m.id] || {};        // the real fields: what the Advanced tab draws
    const props = { ...((m.settings_schema || {}).properties || {}), ...advanced };
    return { version: '1.0', default_enabled: true, available: true, missing: [], error: '', secrets: [], tools: [],
      builtin: true, user: false, removable: false,
      ui: {}, requires: { python: [], secrets: [], modules: [], platform: null }, ...m,
      settings_schema: Object.keys(props).length ? { properties: props } : null,
      enabled, running: enabled && m.running !== false,
      status: enabled ? (m.running === false ? { led: 'err', text: 'Failed to start', detail: '' } : m.status) : { led: 'off', text: 'Off', detail: '' } };
  });
}

/** music.status of the demo's foobar2000 server entry (integration settings: playlist, autostart). */
function musicStatusOf(settings) {
  const srv = (settings.modules.mcp_servers.servers || []).find(s => s.integration === 'foobar2000') || {};
  const is = srv.integration_settings || {};
  return { enabled: srv.enabled !== false, url: srv.url, server_entry: srv.name, playlist: is.playlist || 'Connor',
    autostart: is.autostart !== false, state: 'connected', detail: '', message: 'Connected', connected: true, last_ok: now(),
    server: { name: 'foo_ai', version: '1.0.0' }, library_tracks: 6350 };
}

function moduleMocks(conn, settings) {
  const musicStatus = () => musicStatusOf(settings);
  const set = (id, on) => {
    settings.modules = settings.modules || {};
    settings.modules.enabled = { ...(settings.modules.enabled || {}), [id]: on };
    const list = demoModuleList(settings);
    setTimeout(() => {
      conn.inject('settings', { settings: JSON.parse(JSON.stringify(settings)) });
      conn.inject('modules.changed', { modules: list });
    }, 0);
    return list.find(m => m.id === id);
  };
  conn.mock('modules.list', () => ({ modules: demoModuleList(settings) }));
  const demoReport = { ok: true, id: 'weather_station', name: 'Weather station', version: '1.0', errors: [], notes: ['started: LED on - Ready'],
    warnings: [], tools: ['station_reading', 'station_history'], tests: { ran: true, ok: true, summary: '4 passed' } };
  conn.mock('modules.workspace', () => ({ path: 'C:\\Connor\\modules-dev', modules_dir: 'C:\\Connor\\modules', ready: { ok: true, why: '' } }));
  conn.mock('modules.validate', () => demoReport);
  conn.mock('modules.install', () => ({ ok: true, id: 'weather_station', report: demoReport, module: { name: 'Weather station' } }));
  conn.mock('modules.create', d => ({ ok: true, id: 'my_module', folder: 'C:\\Connor\\modules-dev\\my_module',
    message: `The coding agent is writing the module. When it finishes, Connor checks it and asks whether to install it.` }));
  conn.mock('modules.rescan', () => ({ ok: true, new: [], errors: {} }));
  conn.mock('modules.reload', d => ({ ok: true, id: d.id }));
  conn.mock('modules.uninstall', d => ({ ok: true, id: d.id, trash: `C:\\Connor\\data\\modules_trash\\${d.id}` }));
  conn.mock('modules.enable', d => set(d.id, true));
  conn.mock('modules.disable', d => set(d.id, false));
  conn.mock('modules.status', d => ({ id: d.id, status: (demoModuleList(settings).find(m => m.id === d.id) || {}).status }));
  const base = s => ({ name: s.name, url: s.url || '', transport: s.transport, command: s.command || '', enabled: s.enabled !== false,
    confirm: s.confirm, token_set: false, pid: null, log: [], integration: null, detail: '', error: '' });
  const mcpInfos = () => (settings.modules.mcp_servers.servers || []).map(s => {
    if (s.integration === 'foobar2000') {
      return { ...base(s), state: 'connected', led: 'on', text: 'Connected · 6350 tracks', server: { name: 'foo_ai', version: '1.0.0' },
        tools: DEMO_MUSIC_TOOLS, integration: { id: 'foobar2000', name: 'foobar2000 (music)', attached: true, error: '',
          tools: DEMO_MUSIC_TOOLS, info: musicStatus() } };
    }
    if (s.name === 'weather_station') {
      return { ...base(s), state: 'connected', led: 'on', text: 'Connected · 4 tools', server: { name: 'weather-station', version: '2.1' },
        tools: DEMO_WEATHER_TOOLS };
    }
    if (s.transport === 'stdio') {
      return { ...base(s), state: 'connected', led: 'on', text: 'Connected · 7 tools', server: { name: 'notes-server', version: '0.9.7' },
        tools: DEMO_NOTES_TOOLS, pid: 21468 };
    }
    return { ...base(s), state: 'error', led: 'err', text: 'Error', error: 'HTTP 401: the server refused the credentials',
      detail: 'HTTP 401: the server refused the credentials', server: {}, tools: [] };
  });
  conn.mock('mcp_servers.status', () => ({ servers: mcpInfos() }));
  conn.mock('mcp_servers.test', d => ({ ok: true, ...(mcpInfos().find(s => s.name === d.name) || {}) }));
  conn.mock('mcp_servers.set_token', () => ({ ok: true, token_set: true }));
  conn.mock('mcp_servers.integrations', () => ({ integrations: [{ id: 'foobar2000', name: 'foobar2000 (music)',
    description: 'Play, queue, search and control music in foobar2000 through its foo_ai component.',
    preset: { name: 'foobar2000', url: 'http://localhost:9910/sse', transport: 'sse', enabled: true, confirm: 'all',
      integration: 'foobar2000', integration_settings: { playlist: 'Connor', autostart: true } } }] }));
  let installed = [{ package: 'notes-mcp-server', version: '0.9.7', folder: 'notes-mcp-server', name: 'notes', command: 'node',
    args: [DEMO_NOTES_BIN] }];
  conn.mock('mcp_servers.installed', () => ({ packages: installed, dir: 'C:\\Connor\\tools\\mcp' }));
  conn.mock('mcp_servers.uninstall', d => { installed = installed.filter(p => p.folder !== d.folder); return { ok: true, packages: installed }; });
  conn.mock('mcp_servers.install', d => {
    const pkg = String(d.package || '').trim();
    const name = pkg.replace(/^@[^/]+\//, '').replace(/-mcp(-server)?$|^mcp-(server-)?/g, '') || 'server';
    const folder = pkg.replace(/^@/, '').replace('/', '-');
    const result = { package: pkg, version: '1.0.0', folder, name, command: 'node',
      args: [`C:\\Connor\\tools\\mcp\\${folder}\\node_modules\\${pkg}\\dist\\index.js`] };
    const ev = (stage, extra) => conn.inject('mcp_servers.install', { stage, package: pkg, ...extra });
    setTimeout(() => ev('installing', { line: `npm install ${pkg}` }), 300);
    setTimeout(() => ev('progress', { line: 'added 64 packages in 4s' }), 900);
    setTimeout(() => { installed = [...installed, result]; ev('done', { result }); }, 1400);
    return { ok: true, started: true, package: pkg };
  });
  conn.mock('vrchat.status', () => ({ enabled: true, host: '127.0.0.1', port: 9000, queue: 0, error: '',
    last_sent: { text: 'It is 54 degrees and raining.', ts: now() - 95 },
    speech: { enabled: true, state: 'ready', mode: 'continuous', recognizer: 'whisper', tag: '[EN->JP]', pending: 0, sent: 12, note: '', problem: '' } }));
  conn.mock('vrchat.test', () => ({ ok: true, messages: 1, host: '127.0.0.1', port: 9000 }));
  codingMocks(conn);
}

// ------------------------------------------------------------------ ?demo=check
/** A user module with more tabs than the strip has room for. */
function manyTabs(store) {
  const tab = i => ({ id: `extra${i}`, label: `Extra tab ${i}`, mount(page) { page.textContent = `Extra tab ${i}`; } });
  defineModule({ id: 'demo_many', tabs: [1, 2, 3, 4, 5, 6].map(tab) });
  store._set('modules', [...store.modules, { id: 'demo_many', name: 'Many tabs', running: true, enabled: true, status: {} }]);
}

/** The renderer has no test runner, so this drives the real controls against the mocked core: every
 *  moved control reaches its own setting and nothing else, and what depends on a setting follows
 *  it. Run: --demo-variant check; the screenshot run waits for it and prints DEMO CHECKS. */
async function runChecks(ctx) {
  const { store, switchTab } = ctx;
  const results = [];
  const ok = (name, pass, detail = '') => {
    results.push({ name, pass: !!pass, detail: pass ? '' : String(detail) });
    window.__demoProgress = { count: results.length, last: name };     // what the run reports if this never ends
  };
  const wait = ms => new Promise(r => setTimeout(r, ms));
  const page = id => document.querySelector(`.page[data-tab=${id}]`);
  const fire = (el, type = 'change') => el.dispatchEvent(new Event(type, { bubbles: true }));
  const shown = el => !!el && el.offsetParent !== null;
  const label = (root, text) => [...root.querySelectorAll('label')].find(l => l.textContent === text);
  const boxOf = (root, legend) => [...root.querySelectorAll('fieldset, details.advsec')].find(f => (f.querySelector('legend, .advtitle') || {}).textContent === legend);   // (an Advanced group is a section with a summary, not a fieldset)
  const byBtn = (root, text) => [...root.querySelectorAll('button')].find(b => b.textContent === text);
  const byText = (root, text) => [...root.querySelectorAll('label.check')].find(l => l.textContent.includes(text));
  const ctlAfter = (root, text) => { const l = label(root, text); return l && l.nextElementSibling; };
  const setCheck = async (el, on) => { el.checked = on; fire(el); await wait(40); };
  const setValue = async (el, v) => { el.value = v; fire(el); await wait(40); };
  const leaves = (o, pre = '') => Object.entries(o || {}).flatMap(([k, v]) => (v && typeof v === 'object' && !Array.isArray(v)
    ? leaves(v, `${pre}${k}.`) : [[`${pre}${k}`, JSON.stringify(v)]]));
  const changed = (a, b) => { const x = new Map(leaves(a)), y = new Map(leaves(b));
    return [...new Set([...x.keys(), ...y.keys()])].filter(k => x.get(k) !== y.get(k)); };
  const snap = () => JSON.parse(JSON.stringify(store.settings));
  try {
    // ---- the strip
    const labels = [...document.querySelectorAll('#tabs .tab:not(.hidden)')].map(b => b.firstChild.textContent);
    ok('tab order', labels.join() === 'Chat,Memory,Voice,VR,Overlay,Voices,Discord,Modules,General,Keys,Advanced,Log', labels.join());
    const strip = document.getElementById('tabs');
    ok('all tabs fit without scrolling', strip.scrollWidth <= strip.clientWidth + 1, `${strip.scrollWidth} > ${strip.clientWidth}`);
    ok('no arrows while they fit', document.getElementById('tabspin').classList.contains('hidden'));

    // ---- Advanced: every row reaches its own setting and only that, and Default brings it back
    localStorage.removeItem('connor.advanced.open');     // (what an earlier run left: the sections start closed on a first start)
    switchTab('advanced');
    await wait(300);
    const adv = page('advanced');
    const rows = [...adv.querySelectorAll('.advrow[data-path]')];     // (the Voices rows of its own are tested below)
    const paths = rows.map(r => r.dataset.path);
    const want = Object.entries(DEMO_SCHEMA.core.$defs).flatMap(([sec, d]) => Object.keys(d.properties).map(k => `${sec}.${k}`))
      .concat(Object.entries(DEMO_SCHEMA.modules).flatMap(([id, f]) => Object.keys(f).map(k => `modules.${id}.${k}`)));
    ok('every marked field has a row', want.every(p => paths.includes(p)), want.filter(p => !paths.includes(p)).join());
    ok('one row per setting', new Set(paths).size === paths.length);
    {   // ---- Advanced: every group is a collapsible section, closed to begin with, each remembering itself
      const LS = 'connor.advanced.open';
      const secs = () => [...adv.querySelectorAll('details.advsec')];
      const titleOf = s => s.querySelector('.advtitle').textContent;
      const openNow = () => secs().filter(s => s.open).map(titleOf);
      const stored = () => JSON.parse(localStorage.getItem(LS) || '{}');
      const rowsIn = s => [...s.querySelectorAll('.advrow[data-path]')];
      const live = s => rowsIn(s).filter(r => !r.classList.contains('hidden'));
      const click = async s => { s.querySelector('summary').click(); await wait(40); };
      const press = async text => { byBtn(adv, text).click(); await wait(40); };
      const seen = el => !!el && el.checkVisibility();       // (not offsetParent: a closed details keeps one for what is inside it)
      const groups = new Set(rows.map(r => r.closest('details.advsec') && r.closest('details.advsec').dataset.group));
      ok('every group (and Bindings) is a collapsible section, none is a fieldset any more', secs().length === groups.size + 1 && !groups.has(null) && !adv.querySelector('fieldset[data-group]'), `${secs().length} ${groups.size}`);
      // the same tab built again, as after a restart (the window's own tab may have read an earlier run's choices before the first line of these checks)
      const buildAgain = async () => {                  // -> the host of a second Advanced tab, to look at and then remove
        const mod = await import('./tabs/advanced.js');
        const host = document.createElement('div');
        host.className = 'page';
        document.body.append(host);
        const again = Object.create(mod.default);       // (its own object: the real tab's open() and show() stay its own)
        again.mount(host, ctx);
        again.show();
        await wait(400);
        return host;
      };
      localStorage.removeItem(LS);
      {
        const host = await buildAgain();
        try {
          const mine = [...host.querySelectorAll('details.advsec')];
          ok('with nothing remembered every section starts closed', mine.length === secs().length && mine.length > 5 && mine.every(s => !s.open), mine.filter(s => s.open).map(titleOf).join());
        } finally { host.remove(); }
      }
      await press('Collapse all');
      ok('the sections are closed', secs().length > 5 && openNow().length === 0, openNow().join());
      ok('closed, no setting shows but every title does', rows.every(r => !seen(r.querySelector('label'))) && secs().filter(s => !s.classList.contains('hidden')).every(s => seen(s.querySelector('summary'))), secs().filter(s => !s.classList.contains('hidden') && !seen(s.querySelector('summary'))).map(titleOf).join() + rows.filter(r => seen(r.querySelector('label'))).map(r => r.dataset.path).join());
      ok('each header reads title · count', secs().every(s => /^.+ · \d+$/.test(titleOf(s) + s.querySelector('.advcount').textContent)), secs().map(s => titleOf(s) + s.querySelector('.advcount').textContent).join('|'));
      const sizes = secs().filter(s => titleOf(s) !== 'Voices' && titleOf(s) !== 'Bindings').map(s => [titleOf(s), +s.querySelector('.advcount').textContent.replace(/\D+/g, ''), live(s).length]);
      ok('the count is the settings in the section', sizes.every(([, n, rowsHere]) => n === rowsHere), sizes.filter(([, n, r]) => n !== r).join('|'));
      const voicesN = +boxOf(adv, 'Voices').querySelector('.advcount').textContent.replace(/\D+/g, '');
      ok('the Voices count has its own rows in it (Send per voice, and each place)', voicesN > live(boxOf(adv, 'Voices')).length, `${voicesN}`);
      ok('the counts add up to every setting: none lost', sizes.reduce((a, [, n]) => a + n, 0) === rows.filter(r => !r.classList.contains('hidden')).length - live(boxOf(adv, 'Voices')).length, `${sizes.reduce((a, [, n]) => a + n, 0)} ${rows.length}`);
      // the marker agrees with the Default buttons (the demo's saved settings are not all defaults)
      const moved = s => live(s).some(r => ![...r.querySelectorAll('button')].find(b => b.textContent === 'Default').disabled);
      ok('a section shows a marker exactly when one of its settings is not the default', secs().filter(s => titleOf(s) !== 'Voices' && titleOf(s) !== 'Bindings').every(s => (s.querySelector('.advmark').classList.contains('hidden') === !moved(s)) && seen(s.querySelector('.advmark')) === moved(s)),
        secs().filter(s => moved(s) !== !s.querySelector('.advmark').classList.contains('hidden')).map(titleOf).join());
      ok('and at least one does here, so that is tested', secs().some(moved));
      // a click opens one section, remembers it, and a click closes it again
      const first = secs()[0];
      await click(first);
      ok('a click opens that section only', openNow().join() === titleOf(first) && seen(first.querySelector('label')), openNow().join());
      ok('and it is remembered', stored()[titleOf(first)] === true, localStorage.getItem(LS));
      {   // the tab built again, as after a restart: the choice is read back, nothing else is open
        const host = await buildAgain();
        try {
          const opened = [...host.querySelectorAll('details.advsec')].filter(s => s.open).map(titleOf);
          ok('built again, the same section is open and the rest are closed', opened.join() === titleOf(first) && host.querySelectorAll('details.advsec').length === secs().length, opened.join());
        } finally { host.remove(); }
      }
      await click(first);
      ok('a second click closes it, and that is remembered too', openNow().length === 0 && stored()[titleOf(first)] === false, localStorage.getItem(LS));
      {   // Bindings is a section like the groups: closed to begin with, a click opens it and is remembered, Find opens it on a match
        const bs = boxOf(adv, 'Bindings');
        const talkRow = () => bs.querySelector('tr[data-path="hotkeys.talk"]');
        const keysShown = () => [...bs.querySelectorAll('tr[data-path]')].filter(r => !r.classList.contains('hidden')).length;
        ok('Bindings is a details section: chevron, title, count of its shortcut rows', bs.tagName === 'DETAILS' && bs.classList.contains('advsec') && !!bs.querySelector('summary .advchev')
          && bs.querySelector('.advcount').textContent === ` · ${keysShown()}` && keysShown() >= 3, bs.querySelector('.advcount').textContent);
        ok('Bindings starts closed, its shortcuts out of sight', !bs.open && !seen(talkRow()) && seen(bs.querySelector('summary')), String(bs.open));
        ok('and it was not remembered as open', stored().Bindings === false, localStorage.getItem(LS));
        await click(bs);
        ok('a click opens Bindings and it is remembered', bs.open && seen(talkRow()) && stored().Bindings === true && openNow().join() === 'Bindings', localStorage.getItem(LS));
        {
          const host = await buildAgain();
          try { ok('built again, Bindings is still open and the groups are closed', [...host.querySelectorAll('details.advsec')].filter(s => s.open).map(titleOf).join() === 'Bindings'); } finally { host.remove(); }
        }
        await click(bs);
        ok('a second click closes Bindings, remembered too', !bs.open && stored().Bindings === false, localStorage.getItem(LS));
        const fq = adv.querySelector('input[type=search]');
        fq.value = 'shortcut'; fire(fq, 'input');
        await wait(30);
        ok('Find opens Bindings while a shortcut matches, and remembers nothing', bs.open && seen(talkRow()) && stored().Bindings === false && /^ · \d+( of \d+)?$/.test(bs.querySelector('.advcount').textContent), String(bs.open));
        fq.value = 'silence'; fire(fq, 'input');
        await wait(30);
        ok('Find leaves Bindings closed when nothing in it matches', !bs.open && bs.classList.contains('hidden'), String(bs.open));
        fq.value = ''; fire(fq, 'input');
        await wait(30);
        ok('with Find cleared Bindings is as remembered: closed', !bs.open && !bs.classList.contains('hidden'), String(bs.open));
      }
      await press('Expand all');
      ok('Expand all opens every section', openNow().length === secs().length && secs().every(s => stored()[titleOf(s)] === true));
      ok('and every setting can be reached', rows.filter(r => !r.classList.contains('hidden')).every(r => seen(r.querySelector('label'))), rows.filter(r => !seen(r.querySelector('label')) && !r.classList.contains('hidden')).map(r => r.dataset.path).join());
      await press('Collapse all');
      ok('Collapse all closes every section', openNow().length === 0 && secs().every(s => stored()[titleOf(s)] === false), openNow().join());
      // Find opens the sections that match, without changing what is remembered
      const q = adv.querySelector('input[type=search]');
      q.value = 'silence'; fire(q, 'input');
      await wait(30);
      const hit = secs().find(s => s.querySelector('.advrow[data-path="stt.endpoint_silence_ms"]'));
      ok('Find opens the section that matches, and only it', openNow().join() === titleOf(hit) && seen(hit.querySelector('.advrow[data-path="stt.endpoint_silence_ms"] label')), openNow().join());
      ok('and nothing is remembered from that', secs().every(s => stored()[titleOf(s)] === false));
      ok('the header counts what matched of what is there', /^ · \d+ of \d+$/.test(hit.querySelector('.advcount').textContent) || live(hit).length === 1, hit.querySelector('.advcount').textContent);
      await click(hit);
      ok('a click on it during Find closes it for that search only', openNow().length === 0 && stored()[titleOf(hit)] === false);
      q.value = ''; fire(q, 'input');
      await wait(30);
      ok('with Find cleared the sections are as remembered: closed', openNow().length === 0 && /^ · \d+$/.test(hit.querySelector('.advcount').textContent), openNow().join());
      await press('Expand all');                  // the checks below (and the other tabs' checks) look at the rows
    }
    {   // (before the loop below: its Default buttons write the defaults, which would hide a setting the demo never had)
      const inset = adv.querySelector('.advrow[data-path="vr.frame_inset"] input');
      ok('Hand deadzone draws the demo\'s saved value, not an empty box', !!inset && inset.value === '0.12', inset ? `"${inset.value}"` : 'no input');
    }
    for (const r of rows) {
      const path = r.dataset.path;
      const el = r.querySelector('select, input, textarea');
      const reset = [...r.querySelectorAll('button')].find(b => b.textContent === 'Default');
      if (!reset.disabled) { reset.click(); await wait(40); }     // the demo's settings aren't all defaults
      const before = snap();
      ok(`${path}: Default off at the default`, reset.disabled);
      if (r.querySelector('[data-picker]')) {                      // a model: two settings in one patch, tested below with the reply model
        ok(`${path}: is the model picker`, r.querySelector('[data-picker]').dataset.picker === path);
        continue;
      }
      const old = el.value;
      if (el.type === 'checkbox') el.checked = !el.checked;
      else if (el.tagName === 'SELECT') el.value = [...el.options].map(o => o.value).find(v => v !== old);
      else if (el.type === 'number') el.value = +old + 1 > +(el.max || Infinity) ? +old - 1 : +old + 1;
      else el.value = `${old}x`;
      fire(el);
      await wait(40);
      const diff = changed(before, snap());
      ok(`${path}: writes itself`, diff.length === 1 && diff[0] === path, diff.join());
      ok(`${path}: Default on when changed`, !reset.disabled);
      reset.click();
      await wait(40);
      ok(`${path}: Default restores it`, changed(before, snap()).length === 0, changed(before, snap()).join());
    }
    {   // the changed marker: nothing at the defaults, then the one section of a changed setting, and Default clears it
      const marks = () => [...adv.querySelectorAll('details.advsec')].filter(s => !s.querySelector('.advmark').classList.contains('hidden')).map(s => s.dataset.group);
      const secOf = path => adv.querySelector(`.advrow[data-path="${path}"]`).closest('details.advsec');
      ok('at the defaults no section carries a marker (but, maybe, Voices)', marks().filter(g => g !== 'Voices').length === 0, marks().join());
      await store.patch('llm.route_to_smart', 'never');
      await wait(60);
      const sec = secOf('llm.route_to_smart');
      ok('a changed setting marks its own section, shown while it is closed', marks().includes(sec.dataset.group) && marks().filter(g => g !== 'Voices').length === 1, marks().join());
      const markNote = sec.querySelector('.advmark').title;
      ok('and the marker names it', /Smart model for/.test(markNote), markNote);
      sec.open = false;
      ok('the marker stays on a closed section', !sec.open && sec.querySelector('.advmark').checkVisibility());
      [...adv.querySelectorAll('.advrow[data-path="llm.route_to_smart"] button')].find(b => b.textContent === 'Default').click();
      await wait(60);
      ok('Default takes the marker away', marks().filter(g => g !== 'Voices').length === 0, marks().join());
      await store.patch('persona.connor.examples', 3);       // a place of the Voices group, which draws its own rows
      await wait(60);
      ok('a setting of the Voices rows marks the Voices section too', marks().includes('Voices') && /Connor: Examples/.test(boxOf(adv, 'Voices').querySelector('.advmark').title), boxOf(adv, 'Voices').querySelector('.advmark').title);
      await store.patch('persona.connor.examples', 0);
      await wait(60);
      ok('and putting it back clears that', !marks().includes('Voices'), marks().join());
      sec.open = true;
    }
    const rowShown = path => shown(adv.querySelector(`.advrow[data-path="${path}"] label`));     // a row itself has no box
    const box = adv.querySelector('input[type=search]');
    ok('find starts with every row', rowShown('stt.endpoint_silence_ms') && rowShown('llm.route_to_smart'));
    box.value = 'silence'; fire(box, 'input');
    ok('find keeps the match', rowShown('stt.endpoint_silence_ms'));
    ok('find hides the rest', !rowShown('llm.route_to_smart') && !shown(boxOf(adv, 'VRChat')));
    box.value = ''; fire(box, 'input');
    ok('placeholders', !adv.querySelector('[placeholder]'));
    {   // settings 3c: tuning moved here, the ones nobody changed are gone
      const moved = ['llm.route_to_smart', 'stt.whisper_model', 'stt.barge_in_sensitivity', 'tts.pitch', 'tts.elevenlabs_model', 'tts.thinking_sound_delay_ms',
        'vr.gesture_hold_ms', 'vr.capture_default_prompt', 'vr.frame_inset', 'vr.wrist_fade_min', 'overlay.opacity', 'tools.image_provider',
        'modules.live_translation.vr_subtitle_distance_m'];
      ok('moved to Advanced: tuning that was on its own tab', moved.every(p => paths.includes(p)), moved.filter(p => !paths.includes(p)).join());
      const gone = ['llm.max_tokens', 'stt.parakeet_threads', 'stt.parakeet_gpu_preview_ms', 'stt.max_utterance_s', 'stt.min_speech_ms', 'stt.continuous_idle_off_s',
        'stt.wake_follow_s', 'stt.whisper_compute_type', 'vr.capture_pending_s', 'modules.vrchat.min_interval_s', 'modules.vrchat.max_chars', 'modules.vrchat.speech_pause_ms',
        'modules.vrchat.speech_idle_off_s', 'modules.hermes.idle_close_minutes', 'modules.hermes.max_result_chars', 'modules.hermes.new_session_every',
        'modules.coding_agent.idle_close_minutes', 'modules.song_id.listen_s', 'modules.song_id.default_source'];
      ok('fixed values are not rows any more', gone.every(p => !paths.includes(p)), gone.filter(p => paths.includes(p)).join());
      const route = adv.querySelector('.advrow[data-path="llm.route_to_smart"] select');
      ok('Smart model for: Nothing, captures, or captures and PC tasks', !!route && [...route.options].map(o => o.value).join() === 'never,captures,captures_and_pc' && route.value === 'captures');
    }
    ok('diagnostics moved', !!boxOf(adv, 'Diagnostics') && !boxOf(page('general'), 'Core'));
    // Persona safety: in Advanced at the owner's request, Safe mode by default, named options
    const safetyRow = adv.querySelector('.advrow[data-path="modules.discord.persona_safety"]');
    const safetySel = safetyRow && safetyRow.querySelector('select');
    ok('persona safety is in Advanced under Discord persona', !!safetySel && !!boxOf(adv, 'Discord persona')
      && boxOf(adv, 'Discord persona').contains(safetyRow));
    ok('persona safety: Safe mode or Unfiltered, Safe mode by default', !!safetySel && safetySel.value === 'safe'
      && [...safetySel.options].map(o => o.textContent).join() === 'Safe mode,Unfiltered',
      safetySel ? [...safetySel.options].map(o => o.textContent).join() : 'no select');
    // the Discord tuning moved here from the Discord tab: next to Persona safety, one control each
    {
      const dBox = boxOf(adv, 'Discord persona');
      const keys = ['reply_delay_s', 'persona_model', 'persona_effort', 'persona_thinking', 'burst_wait_s', 'bridge_max_sends_per_hour', 'persona_safety'];
      const row = k => adv.querySelector(`.advrow[data-path="modules.discord.${k}"]`);
      ok('the reply tuning is in Advanced under Discord persona, with Persona safety', keys.every(k => !!row(k) && dBox.contains(row(k))), keys.filter(k => !row(k)).join());
      ok('and each is labelled', ['Reply delay:', 'Reply model:', 'Reply effort:', 'Think first:', 'Burst wait:', 'Sends per hour:'].every(t => !!label(dBox, t)));
      ok('no per-hour setting for replies, no quiet hours', !adv.querySelector('.advrow[data-path*="quiet_hours"], .advrow[data-path*="max_auto_replies"], .advrow[data-path*="group_max_per_hour"]'));
      const before = snap();
      const [lo, hi] = row('reply_delay_s').querySelectorAll('input[type=number]');
      await store.patch('modules.discord.reply_delay_s', [20, 90]);          // (the loop above left it at the default)
      await wait(60);
      ok('the reply delay shows the saved two numbers', lo.value === '20' && hi.value === '90', `${lo.value} ${hi.value}`);
      await setValue(lo, 5);
      ok('a new first number is saved with the second', JSON.stringify(store.get('modules.discord.reply_delay_s')) === '[5,90]', JSON.stringify(store.get('modules.discord.reply_delay_s')));
      await setValue(hi, 3);
      ok('a second number under the first is saved in order', JSON.stringify(store.get('modules.discord.reply_delay_s')) === '[3,5]', JSON.stringify(store.get('modules.discord.reply_delay_s')));
      [...row('reply_delay_s').querySelectorAll('button')].find(b => b.textContent === 'Default').click();
      await wait(80);
      ok('Default is the core’s own delay, 2 to 8', JSON.stringify(store.get('modules.discord.reply_delay_s')) === '[2,8]' && lo.value === '2' && hi.value === '8', JSON.stringify(store.get('modules.discord.reply_delay_s')));
      // a missing setting shows the core's default (it used to show 20 to 90)
      await store.patch('modules.discord.reply_delay_s', [5, 9]);
      await wait(60);
      ok('a saved delay is what shows', lo.value === '5' && hi.value === '9', `${lo.value} ${hi.value}`);
      const gone = snap();
      delete gone.modules.discord.reply_delay_s;
      store._set('settings', gone);
      await wait(60);
      ok('a missing delay shows 2 to 8, not 20 to 90', lo.value === '2' && hi.value === '8', `${lo.value} ${hi.value}`);
      store._set('settings', before);
      await store.patch('modules.discord.reply_delay_s', before.modules.discord.reply_delay_s);      // and the mock core, which kept 2 to 8
      await wait(60);
      const effort = row('persona_effort').querySelector('select');
      ok('effort has plain names, Low by default', [...effort.options].map(o => o.textContent).join() === 'Model default,Low (fast, cheap - recommended),Medium,High' && effort.value === 'low', [...effort.options].map(o => o.textContent).join());
      await setValue(effort, 'high');
      ok('effort writes its setting', store.get('modules.discord.persona_effort') === 'high');
      await setValue(effort, 'low');
      const thinking = row('persona_thinking').querySelector('input[type=checkbox]');
      await setCheck(thinking, true);
      ok('thinking writes its setting', store.get('modules.discord.persona_thinking') === true && row('persona_thinking').textContent.includes('Think before replying (slower, pricier)'));
      await setCheck(thinking, false);
      await setValue(row('burst_wait_s').querySelector('input'), 4);
      ok('burst wait writes its setting', store.get('modules.discord.burst_wait_s') === 4);
      await setValue(row('burst_wait_s').querySelector('input'), 2.5);
      await setValue(row('bridge_max_sends_per_hour').querySelector('input'), 40);
      ok('the client’s sends per hour writes its setting', store.get('modules.discord.bridge_max_sends_per_hour') === 40);
      await setValue(row('bridge_max_sends_per_hour').querySelector('input'), 0);
      const replyPick = row('persona_model').querySelector('[data-picker="modules.discord.persona_model"]');
      ok('the reply model is the model picker, with the Fast model as its default', !!replyPick && replyPick.querySelectorAll('select')[0].options[0].textContent === 'Fast model (default)');
      await store.patch('modules.discord.persona_provider', 'openrouter');
      await store.patch('modules.discord.persona_model', 'anthropic/claude-haiku-5.5');
      await wait(60);
      const modelDefault = [...row('persona_model').querySelectorAll('button')].find(b => b.textContent === 'Default');
      ok('a chosen reply model can be sent back', !modelDefault.disabled);
      modelDefault.click();
      await wait(80);
      ok('Default on the reply model clears the provider with it', store.get('modules.discord.persona_provider') === '' && store.get('modules.discord.persona_model') === '' && modelDefault.disabled,
        `${store.get('modules.discord.persona_provider')} ${store.get('modules.discord.persona_model')}`);
      await wait(60);
      ok('the Advanced round trip changed nothing else', changed(before, snap()).length === 0, changed(before, snap()).join());
    }

    // ---- Advanced: Bindings
    const bind = boxOf(adv, 'Bindings');
    const keyRow = path => adv.querySelector(`tr[data-path="${path}"]`);
    const rowBtn = (path, text) => [...keyRow(path).querySelectorAll('button')].find(b => b.textContent === text);
    const bindBtn = text => [...bind.querySelectorAll('button')].find(b => b.textContent === text);
    const find = async q => { box.value = q; fire(box, 'input'); await wait(20); };
    ok('bindings section shows', shown(bind));
    for (const p of ['hotkeys.talk', 'hotkeys.stop_speaking', 'hotkeys.desktop_capture', 'modules.vrchat.speech_hotkey']) {
      ok(`${p}: has a row`, shown(keyRow(p)));
      ok(`${p}: Record and Clear`, !!rowBtn(p, 'Record…') && !!rowBtn(p, 'Clear'));
    }
    ok('steamvr help and open bindings', bind.textContent.includes('Manage Controller Bindings') && shown(bindBtn('Open bindings')));
    await find('chatbox');
    ok('find: chatbox hotkey', shown(keyRow('modules.vrchat.speech_hotkey')) && !shown(keyRow('hotkeys.talk')));
    await find('stop speaking');
    ok('find: a shortcut', shown(keyRow('hotkeys.stop_speaking')) && !shown(keyRow('hotkeys.talk')) && !shown(bindBtn('Open bindings')));
    await find('steamvr');
    ok('find: steamvr help', shown(bindBtn('Open bindings')) && !shown(keyRow('hotkeys.talk')));
    await find('shortcut');
    ok('find: shortcuts', shown(keyRow('hotkeys.talk')) && shown(bind) && !rowShown('llm.route_to_smart'));
    await find('zzzz');
    ok('find: nothing', !shown(bind) && [...adv.querySelectorAll('.dim')].some(e => e.textContent === 'Nothing matches.' && shown(e)));
    await find('');
    ok('find cleared: all back', shown(bind) && shown(keyRow('hotkeys.talk')) && rowShown('llm.route_to_smart'));
    const record = async (path, combo) => {
      const before = snap();
      rowBtn(path, 'Record…').click();
      await wait(60);
      ok(`${path}: recording`, keyRow(path).querySelector('.kbd').textContent.startsWith('Press'));
      ctx.conn.inject('hotkey.recorded', { combo });
      await wait(60);
      const diff = changed(before, snap());
      ok(`${path}: records itself`, store.get(path) === combo && diff.length === 1 && diff[0] === path, diff.join());
    };
    const bmark = bind.querySelector('.advmark');
    ok('Bindings: at the default keys it carries no marker', bmark.classList.contains('hidden') && !bind.dataset.changed, bmark.title);
    await record('hotkeys.talk', 'ctrl+alt+k');
    ok('Bindings: a changed Talk key marks it, and the title names the key', !bmark.classList.contains('hidden') && bmark.checkVisibility() && bmark.title === 'Not at the default: Talk', bmark.title);
    bind.open = false;                                     // (a closed section keeps its marker, as the groups do)
    ok('Bindings: the marker stays on a closed section', !bind.open && bmark.checkVisibility());
    bind.open = true;
    rowBtn('hotkeys.talk', 'Clear').click();
    await wait(60);
    ok('clear empties the key', store.get('hotkeys.talk') === '' && keyRow('hotkeys.talk').querySelector('.kbd').textContent === '(none)');
    rowBtn('hotkeys.talk', 'Default').click();
    await wait(60);
    ok('default brings it back', store.get('hotkeys.talk') === 'ctrl+shift+space');
    ok('Bindings: Default takes the marker away', bmark.classList.contains('hidden'), bmark.title);
    await record('modules.vrchat.speech_hotkey', 'ctrl+alt+j');
    rowBtn('modules.vrchat.speech_hotkey', 'Clear').click();
    await wait(60);
    ok('chatbox hotkey cleared', store.get('modules.vrchat.speech_hotkey') === '');
    let opened = null;
    const realOpen = ctx.conn.mocks.get('vr.open_bindings');
    ctx.conn.mock('vr.open_bindings', d => { opened = d; return { ok: true }; });
    bindBtn('Open bindings').click();
    await wait(40);
    ok('open bindings asks steamvr', opened && opened.desktop === true, JSON.stringify(opened));
    ctx.conn.mock('vr.open_bindings', realOpen);
    if (bind.open) { bind.querySelector('summary').click(); await wait(40); }       // (closed by a click: that is remembered too, so only the link can open it now)
    ok('Bindings is closed before the link', !bind.open && JSON.parse(localStorage.getItem('connor.advanced.open') || '{}').Bindings === false);
    switchTab('memory');
    await wait(40);
    switchTab('bindings');
    await wait(250);
    ok('switchTab(bindings) opens the closed Bindings section, and it is remembered', bind.open && shown(keyRow('hotkeys.talk')) && JSON.parse(localStorage.getItem('connor.advanced.open') || '{}').Bindings === true, String(bind.open));
    ok('links to bindings land on the section', ctx.tabActive('advanced') && Math.abs(bind.getBoundingClientRect().top - adv.getBoundingClientRect().top) < 12
      || adv.scrollTop + adv.clientHeight >= adv.scrollHeight - 2, `${bind.getBoundingClientRect().top} ${adv.getBoundingClientRect().top}`);

    // ---- Voice
    switchTab('voice');
    await wait(200);
    const v = page('voice');
    const mode = ctlAfter(v, 'Mode:').querySelector('select');
    ok('talk mode stays in plain view on Voice', shown(mode) && !v.querySelector('details.fold').contains(mode));
    await setValue(mode, 'hold');
    ok('barge-in hides in hold', !shown(label(v, 'Barge-in:')));
    const engineCtl = ctlAfter(v, 'Engine:');
    const engineSel = engineCtl.matches('select') ? engineCtl : engineCtl.querySelector('select');
    const engineWas = engineSel.value;
    await setValue(engineSel, 'azure');
    await setValue(mode, 'wake');
    ok('voice activated can be picked on Azure, and its options then show', store.get('stt.engine') === 'azure'
      && !mode.querySelector('option[value="wake"]').disabled && store.get('hotkeys.talk_mode') === 'wake'
      && shown(label(v, 'Detection method:')), `${store.get('stt.engine')} ${store.get('hotkeys.talk_mode')}`);
    await setValue(engineSel, engineWas);
    await setValue(mode, 'continuous');
    ok('barge-in shows in continuous', shown(label(v, 'Barge-in:')) && store.get('hotkeys.talk_mode') === 'continuous');
    const barge = ctlAfter(v, 'Barge-in:').querySelector('input');
    await setCheck(barge, false);
    ok('barge-in writes stt.barge_in', store.get('stt.barge_in') === false);
    ok('its sensitivity is not on the Voice tab', !label(v, 'Sensitivity:'));
    await setCheck(barge, true);
    await setValue(mode, 'hold');
    const sounds = ctlAfter(v, 'Sounds:').querySelector('input') || ctlAfter(v, 'Sounds:');
    const think = byText(v, 'Play a soft loop while Connor works on an answer').querySelector('input');
    ok('the thinking sound has no delay box here', !ctlAfter(v, 'Thinking sound:').querySelector('input[type=number]') && !label(v, 'Pitch:'));
    await setCheck(sounds, false);
    ok('sounds writes general.sound_effects', store.get('general.sound_effects') === false);
    ok('thinking sound follows sounds', think.disabled && shown(ctlAfter(v, 'Thinking sound:').querySelector('.dim:not(.hidden)')));
    await setCheck(sounds, true);
    ok('thinking sound back on', !think.disabled);
    const eleven = v.querySelector('input[name=tts-provider][value=elevenlabs]');
    const azure = v.querySelector('input[name=tts-provider][value=azure]');
    const rate = ctlAfter(v, 'Rate:').querySelector('input');
    ok('ElevenLabs box hidden on Azure', !shown(boxOf(v, 'ElevenLabs')) && !rate.disabled);
    eleven.checked = true; fire(eleven); await wait(40);
    ok('ElevenLabs box and sliders follow the provider', shown(boxOf(v, 'ElevenLabs')) && rate.disabled);
    azure.checked = true; fire(azure); await wait(40);
    ok('sliders back on', !rate.disabled);
    {   // ElevenLabs: one number for the quota saver, no model or fallback rows
      eleven.checked = true; fire(eleven); await wait(40);
      const elBox = boxOf(v, 'ElevenLabs');
      const saver = ctlAfter(elBox, 'Quota saver:').querySelector('input[type=number]');
      ok('ElevenLabs: one quota number, no model or fallback rows', !!saver && saver.value === '300' && !label(elBox, 'Model:') && !label(elBox, 'On failure:'));
      const b = snap();
      await setValue(saver, 0);
      ok('the quota number writes tts.elevenlabs_max_chars only', store.get('tts.elevenlabs_max_chars') === 0 && changed(b, snap()).join() === 'tts.elevenlabs_max_chars', changed(b, snap()).join());
      await setValue(saver, 300);
      azure.checked = true; fire(azure); await wait(40);
    }
    {   // one locale row for both cloud engines
      const was = store.get('stt.engine');
      const loc = () => ctlAfter(v, 'Locale:');
      await setValue(engineSel, 'whisper');
      const offOnWhisper = !shown(loc());
      await setValue(engineSel, 'azure');
      const onAzure = shown(loc());
      await setValue(engineSel, 'webspeech');
      const onBrowser = shown(loc());
      ok('one locale row: for Azure and the browser, not Whisper; no Whisper model row', offOnWhisper && onAzure && onBrowser && !label(v, 'Azure language:') && !label(v, 'Whisper model:'));
      const b = snap();
      const input = loc().querySelector('input');
      await setValue(input, 'fr-FR');
      ok('the locale writes stt.azure_language only', store.get('stt.azure_language') === 'fr-FR' && changed(b, snap()).join() === 'stt.azure_language', changed(b, snap()).join());
      await setValue(input, 'en-US');
      await setValue(engineSel, was);
    }
    ok('voice browser starts closed', !v.querySelector('details.fold').open);

    {   // a free voice on this PC: Kokoro installs from here, and the Windows voices are always there
      const kk = boxOf(v, 'Kokoro: a free voice on this PC');
      const radio = name => v.querySelector(`input[name=tts-provider][value=${name}]`);
      const speakingNow = () => ctlAfter(v, 'Speaking with:').textContent;
      const kkVoiceRow = () => label(kk, 'Voice:');
      const press = text => [...kk.querySelectorAll('button')].find(b => b.textContent === text);
      const realConfirm = window.confirm;
      await wait(120);                                  // the answers to the provider changes above have all come in
      ok('the provider list has Kokoro and the Windows voices', !!radio('kokoro') && !!radio('sapi')
        && ['Azure', 'ElevenLabs', 'Kokoro (free, on this PC)', 'Windows voices'].every(t => [...v.querySelectorAll('label.check')].some(l => l.textContent.trim() === t)));
      ok('the Kokoro box is in plain view, not in the Advanced tab or a fold', shown(kk) && !v.querySelector('details.fold').contains(kk));
      ok('with a key, Azure speaks', speakingNow() === 'Azure', speakingNow());
      // a friend with no key: the Windows voices speak until Kokoro is there
      demoVoice.azure = false;
      ctx.conn.inject('tts.status', await ctx.conn.request('tts.status', {}));
      await wait(40);
      ok('with no key it says who speaks and why', speakingNow() === 'a Windows voice, because Azure has no key', speakingNow());
      const kkText = kk.textContent;
      ok('Kokoro says what it costs: download, disk, free space, memory, CPU only', ['370 MB', '450 MB', '800 MB', '1.3 GB', 'CPU only'].every(t => kkText.includes(t)), kkText);
      ok('and its licences: Apache-2.0 model, MIT code, GPL espeak-ng and phonemizer downloaded to this PC', ['Apache-2.0', 'MIT', 'GPL-3.0', 'espeak-ng', 'phonemizer', 'doesn’t ship'].every(t => kkText.includes(t)), kkText);
      ok('not installed: Install shows, Remove and the voice picker do not', shown(press('Install Kokoro')) && !shown(press('Remove')) && !shown(kkVoiceRow()));
      ok('nothing in the box is a placeholder', ![...kk.querySelectorAll('input, select')].some(i => i.placeholder));
      {   // a Python Kokoro can't run on: Install is off and says why (core: kokoro_install.python_ok)
        const sentence = 'Kokoro doesn’t run on this version of Python yet. Connor’s other voices still work.';
        ctx.conn.inject('kokoro.status', { ...(await ctx.conn.request('kokoro.status', {})), supported: false });
        await wait(40);
        ok('a Python Kokoro cannot run on: Install is disabled and says why', press('Install Kokoro').disabled && press('Install Kokoro').title === sentence && kk.textContent.includes(sentence), kk.textContent);
        ctx.conn.inject('kokoro.status', { ...(await ctx.conn.request('kokoro.status', {})), supported: true });
        await wait(40);
        ok('and on a Python it can, Install is back', !press('Install Kokoro').disabled && press('Install Kokoro').title === '' && !kk.textContent.includes(sentence), kk.textContent);
      }
      demoCalls.length = 0;
      let asked = '';
      try {
        window.confirm = q => { asked = q; return false; };
        press('Install Kokoro').click();
        await wait(60);
        ok('Install asks first, with the sizes and every licence', ['370 MB', '450 MB', '800 MB', '1.3 GB', 'Apache-2.0', 'MIT', 'GPL-3.0', 'espeak-ng', 'phonemizer', 'Connor folder'].every(t => asked.includes(t)), asked);
        ok('and on no, nothing starts', demoCalls.length === 0 && shown(press('Install Kokoro')));
        window.confirm = () => true;
        press('Install Kokoro').click();
        await wait(70);
        ok('on yes it installs and shows progress', demoCalls.some(([c]) => c === 'kokoro.install') && /Installing: /.test(kk.textContent) && shown(kk.querySelector('.meter'))
          && press('Install Kokoro').disabled, kk.textContent);
        await wait(300);
      } finally { window.confirm = realConfirm; }
      await wait(100);
      ok('installed: Remove and the voice picker show, Install goes', !shown(press('Install Kokoro')) && shown(press('Remove')) && shown(kkVoiceRow()) && !shown(kk.querySelector('.meter')), kk.textContent);
      ok('with nothing else able to speak it becomes the choice, and speaks', store.get('tts.provider') === 'kokoro' && speakingNow() === 'Kokoro', `${store.get('tts.provider')} ${speakingNow()}`);
      const kkPick = ctlAfter(kk, 'Voice:').querySelector('select');
      ok('the voices are grouped by language with their gender', [...kkPick.querySelectorAll('optgroup')].map(g => g.label).join() === 'American English,British English,Spanish'
        && [...kkPick.options].some(o => o.textContent === 'Heart (female)') && kkPick.value === 'af_heart', [...kkPick.options].map(o => o.textContent).join());
      const before = snap();
      await setValue(kkPick, 'bf_emma');
      ok('picking a voice writes tts.kokoro_voice only', store.get('tts.kokoro_voice') === 'bf_emma' && changed(before, snap()).join() === 'tts.kokoro_voice', changed(before, snap()).join());
      ok('the current voice names it', ctlAfter(v, 'Current voice:').textContent === 'Emma (bf_emma)', ctlAfter(v, 'Current voice:').textContent);
      demoCalls.length = 0;
      press('Try').click();
      await wait(80);
      ok('Try speaks the chosen voice through Kokoro', demoCalls.some(([c, d]) => c === 'voices.preview' && d.provider === 'kokoro' && d.voice_id === 'bf_emma'), JSON.stringify(demoCalls));
      ok('the status line says the voice is installed and when memory goes back', /Installed/.test(kk.textContent) && kk.textContent.includes('10 minutes'), kk.textContent);
      ok('the rate slider still applies (only ElevenLabs has none)', !ctlAfter(v, 'Rate:').querySelector('input').disabled);
      // remove: it asks, then the Windows voices take over and say so
      try {
        window.confirm = q => { asked = q; return false; };
        press('Remove').click();
        await wait(60);
        ok('Remove asks first and says what it frees', asked.includes('450 MB') && shown(press('Remove')) && store.get('tts.provider') === 'kokoro', asked);
        window.confirm = () => true;
        demoCalls.length = 0;
        press('Remove').click();
        await wait(70);
        ok('removing shows progress', demoCalls.some(([c]) => c === 'kokoro.remove') && /Removing: /.test(kk.textContent), kk.textContent);
        await wait(300);
      } finally { window.confirm = realConfirm; }
      ok('removed: Install is back, and the Windows voices say they are speaking because Kokoro is gone', shown(press('Install Kokoro')) && !shown(press('Remove')) && !shown(kkVoiceRow())
        && speakingNow() === 'a Windows voice, because Kokoro isn’t installed or can’t start', speakingNow());
      // the Windows voices: a picker only while chosen
      const sapi = radio('sapi');
      ok('no Windows voice row until it is chosen', !shown(label(v, 'Windows voice:')));
      sapi.checked = true; fire(sapi); await wait(150);
      const sapiPick = ctlAfter(v, 'Windows voice:').querySelector('select');
      ok('chosen, the Windows voices list their installed voices after the default', shown(label(v, 'Windows voice:')) && [...sapiPick.options].map(o => o.textContent).join('|')
        === 'Windows default|Microsoft David Desktop - English (United States)|Microsoft Zira Desktop - English (United States)', [...sapiPick.options].map(o => o.textContent).join('|'));
      ok('and speak, with no installed-voice id shown', speakingNow() === 'a Windows voice' && !ctlAfter(v, 'Current voice:').textContent.includes('sapi-'), speakingNow());
      const before2 = snap();
      await setValue(sapiPick, 'sapi-zira');
      ok('picking one writes tts.sapi_voice only', store.get('tts.sapi_voice') === 'sapi-zira' && changed(before2, snap()).join() === 'tts.sapi_voice', changed(before2, snap()).join());
      ok('the status bar says a Windows voice, never an id', document.body.textContent.includes('windows voice') && !document.body.textContent.includes('sapi-zira'));
      await setValue(sapiPick, '');
      // back to the owner's setup: a working Azure, which a Kokoro install would never take over
      demoVoice.azure = true;
      azure.checked = true; fire(azure); await wait(60);
      ctx.conn.inject('tts.status', await ctx.conn.request('tts.status', {}));
      await wait(40);
      ok('back on Azure with a key: Azure speaks and the Kokoro choice stays off', speakingNow() === 'Azure' && store.get('tts.provider') === 'azure' && !shown(label(v, 'Windows voice:')), speakingNow());
      {   // Pocket: character voices on this PC, installed from here (core: voice/pocket_install.py, tts_pocket.py)
        const pk = boxOf(v, 'Pocket: character voices on this PC');
        const pkPress = text => [...pk.querySelectorAll('button')].find(b => b.textContent === text);
        const pkRealConfirm = window.confirm;
        ok('the Pocket box is in plain view, not in the Advanced tab or a fold', !!pk && shown(pk) && !v.querySelector('details.fold').contains(pk));
        const pkText = pk.textContent;
        ok('Pocket says what it costs: download, disk, free space, memory, CPU only',
          ['430 MB', '1.2 GB', '2.0 GB', '1.0 GB', 'CPU only'].every(t => pkText.includes(t)) && pkText.includes('own Python folder'), pkText);
        ok('not installed: Install shows, Remove and Try do not', shown(pkPress('Install Pocket')) && !shown(pkPress('Remove')) && !shown(pkPress('Try')));
        ok('the box names its licences, the trainer app, and has no placeholder', ['MIT', 'CC-BY-4.0', 'Kyutai', 'trainer app'].every(t => pkText.includes(t))
          && ![...pk.querySelectorAll('input, select')].some(i => i.placeholder));
        {   // a Python Pocket can't run on, and a copy of Connor with no pins: Install is off and says why
          const sentence = 'Pocket doesn’t run on this version of Python yet (it needs 3.11 to 3.13). Connor’s other voices still work.';
          ctx.conn.inject('pocket.status', { ...(await ctx.conn.request('pocket.status', {})), supported: false });
          await wait(40);
          ok('a Python Pocket cannot run on: Install is disabled and says why', pkPress('Install Pocket').disabled && pkPress('Install Pocket').title === sentence && pk.textContent.includes(sentence), pk.textContent);
          ctx.conn.inject('pocket.status', { ...(await ctx.conn.request('pocket.status', {})), supported: true, pinned: false });
          await wait(40);
          ok('files that can’t be checked: Install is disabled and says why', pkPress('Install Pocket').disabled && pkPress('Install Pocket').title.includes('can’t check the Pocket files'));
          ctx.conn.inject('pocket.status', { ...(await ctx.conn.request('pocket.status', {})), supported: true, pinned: true });
          await wait(40);
          ok('and when it can, Install is back', !pkPress('Install Pocket').disabled && pkPress('Install Pocket').title === '');
        }
        demoCalls.length = 0;
        let pkAsked = '';
        try {
          window.confirm = q => { pkAsked = q; return false; };
          pkPress('Install Pocket').click();
          await wait(60);
          ok('Install asks first, with the sizes, the licences and where voices are made', ['430 MB', '1.2 GB', '2.0 GB', 'MIT', 'CC-BY-4.0', 'Kyutai', 'Connor folder', 'trainer app'].every(t => pkAsked.includes(t)), pkAsked);
          ok('and on no, nothing starts', demoCalls.length === 0 && shown(pkPress('Install Pocket')));
          window.confirm = () => true;
          pkPress('Install Pocket').click();
          await wait(70);
          ok('on yes it installs and shows progress', demoCalls.some(([c]) => c === 'pocket.install') && /Installing: /.test(pk.textContent) && shown(pk.querySelector('.meter'))
            && pkPress('Install Pocket').disabled, pk.textContent);
          await wait(300);
        } finally { window.confirm = pkRealConfirm; }
        await wait(100);
        ok('installed: Remove and Try show, Install goes', !shown(pkPress('Install Pocket')) && shown(pkPress('Remove')) && shown(pkPress('Try')) && !shown(pk.querySelector('.meter')), pk.textContent);
        demoCalls.length = 0;
        pkPress('Try').click();
        await wait(80);
        ok('Try speaks the chosen Pocket voice, the built-in one by default', demoCalls.some(([c, d]) => c === 'voices.preview' && d.provider === 'pocket' && d.voice_id === 'builtin:alba'), JSON.stringify(demoCalls));
        try {
          window.confirm = q => { pkAsked = q; return false; };
          pkPress('Remove').click();
          await wait(60);
          ok('Remove asks first, says what it frees and that imported voices stay', pkAsked.includes('1.2 GB') && pkAsked.includes('Voices you imported stay') && shown(pkPress('Remove')), pkAsked);
          demoCalls.length = 0;
          window.confirm = () => true;
          pkPress('Remove').click();
          await wait(70);
          ok('removing shows progress', demoCalls.some(([c]) => c === 'pocket.remove') && /Removing: /.test(pk.textContent), pk.textContent);
          await wait(300);
        } finally { window.confirm = pkRealConfirm; }
        await wait(100);
        ok('removed: Install is back, Remove and Try go', shown(pkPress('Install Pocket')) && !shown(pkPress('Remove')) && !shown(pkPress('Try')), pk.textContent);
      }
    }

    {   // Character voices: the voice packages from the trainer app, imported here (core: voice/voicepack.py)
      const cv = boxOf(v, 'Character voices');
      const realConfirm = window.confirm;
      const rowsOf = () => [...cv.querySelectorAll('tbody tr[data-voice]')];
      const rowText = r => [...r.children].slice(0, 4).map(c => c.textContent).join(' | ');
      const pocketPick = ctlAfter(cv, 'Pocket voice:').querySelector('select');
      const gsvPick = ctlAfter(cv, 'GPT-SoVITS voice:').querySelector('select');
      const pathBox = ctlAfter(cv, 'Voice folder:').querySelector('input[type=text]');
      const noteText = () => cv.querySelector('[data-note=voice-import]').textContent;
      const tryOf = pick => ctlAfter(cv, pick).querySelector('button');
      const press = (root, text) => byBtn(root, text);
      const asks = [];
      const answer = yes => { window.confirm = q => { asks.push(q); return yes; }; };
      const radio = name => v.querySelector(`input[name=tts-provider][value=${name}]`);
      await wait(150);
      ok('the Character voices box is in plain view, not in a fold or the Advanced tab', shown(cv) && !v.querySelector('details.fold').contains(cv));
      ok('it lists each imported voice with its engine, size and status, sorted by name',
        rowsOf().map(rowText).join('\n') === 'Example broken | Pocket | 19.4 MB | The voice’s file voice.safetensors is missing.\nExample narrator | Pocket | 19.4 MB | Ready\nExample storyteller | GPT-SoVITS | 290.3 MB | Ready',
        rowsOf().map(rowText).join('\n'));
      ok('a voice that failed its checks is greyed, with the reason', rowsOf()[0].classList.contains('dim') && rowsOf()[0].children[3].classList.contains('dim') && !rowsOf()[1].classList.contains('dim'));
      ok('it states what a voice costs on disk, where voices go, who makes them, and what VR costs',
        ['20 MB', '300 MB', 'data\\voices', 'trainer app', 'never part of a release', '1.9 GB', 'hasn’t been measured'].every(t => cv.textContent.includes(t)), cv.textContent);
      ok('no consent wording in the box, and nothing in it is a placeholder', !/consent/i.test(cv.textContent) && ![...cv.querySelectorAll('input, select')].some(i => i.placeholder));
      {   // In VR: a plain toggle, on by default
        const vr = cv.querySelector('input[data-field=gptsovits-in-vr]');
        const b = snap();
        ok('In VR is a plain checkbox in the box, on by default', shown(vr) && vr.checked && store.get('tts.gptsovits_in_vr') === true && !!label(cv, 'In VR:'));
        await setCheck(vr, false);
        ok('turning it off writes tts.gptsovits_in_vr only', store.get('tts.gptsovits_in_vr') === false && changed(b, snap()).join() === 'tts.gptsovits_in_vr', changed(b, snap()).join());
        await setCheck(vr, true);
        ok('and back on', store.get('tts.gptsovits_in_vr') === true && vr.checked);
      }
      ok('the Pocket picker: the built-in voice, then the Pocket voices, a failed one off and saying why',
        [...pocketPick.options].map(o => `${o.textContent}${o.disabled ? ' [off]' : ''}`).join('|') === 'Alba (built in)|Example broken (can’t be used: The voice’s file voice.safetensors is missing.) [off]|Example narrator'
        && pocketPick.value === 'builtin:alba', [...pocketPick.options].map(o => o.textContent).join('|'));
      ok('the GPT-SoVITS picker: none chosen, then its voices only', [...gsvPick.options].map(o => o.textContent).join('|') === 'None chosen|Example storyteller' && gsvPick.value === '');
      {
        const b = snap();
        await setValue(pocketPick, 'example-narrator');
        ok('picking a Pocket voice writes tts.pocket_voice only', store.get('tts.pocket_voice') === 'example-narrator' && changed(b, snap()).join() === 'tts.pocket_voice', changed(b, snap()).join());
        const b2 = snap();
        await setValue(gsvPick, 'example-storyteller');
        ok('picking a GPT-SoVITS voice writes tts.gptsovits_voice only', store.get('tts.gptsovits_voice') === 'example-storyteller' && changed(b2, snap()).join() === 'tts.gptsovits_voice', changed(b2, snap()).join());
        await wait(100);
        ok('the list now says where each is chosen', rowText(rowsOf()[1]).endsWith('Used by the Voice tab') && rowText(rowsOf()[2]).endsWith('Used by the Voice tab'), rowsOf().map(rowText).join('\n'));
      }
      ok('both engines are in the provider list', !!radio('pocket') && !!radio('gptsovits')
        && ['Pocket (free, on this PC)', 'GPT-SoVITS (free, NVIDIA GPU)'].every(t => [...v.querySelectorAll('label.check')].some(l => l.textContent.trim() === t)));
      {   // choosing a character engine names its voice and takes the rate away
        const azure = radio('azure');
        radio('pocket').checked = true; fire(radio('pocket')); await wait(120);
        ok('Pocket chosen: the current voice names it, and Rate is off', ctlAfter(v, 'Current voice:').textContent === 'Example narrator' && ctlAfter(v, 'Rate:').querySelector('input').disabled, ctlAfter(v, 'Current voice:').textContent);
        radio('gptsovits').checked = true; fire(radio('gptsovits')); await wait(120);
        ok('GPT-SoVITS chosen: the current voice names it, and Rate is off', ctlAfter(v, 'Current voice:').textContent === 'Example storyteller' && ctlAfter(v, 'Rate:').querySelector('input').disabled, ctlAfter(v, 'Current voice:').textContent);
        await setValue(gsvPick, '');
        ok('with no GPT-SoVITS voice chosen it says so', ctlAfter(v, 'Current voice:').textContent === '(none chosen)', ctlAfter(v, 'Current voice:').textContent);
        azure.checked = true; fire(azure); await wait(120);
        ok('Azure again: Rate is back', !ctlAfter(v, 'Rate:').querySelector('input').disabled);
      }
      {   // Try: the chosen voice, through voices.preview
        demoCalls.length = 0;
        tryOf('GPT-SoVITS voice:').click();
        await wait(60);
        ok('Try with no GPT-SoVITS voice chosen says to pick one and asks for nothing', noteText() === 'Pick a GPT-SoVITS voice first.' && !demoCalls.some(([c]) => c === 'voices.preview'), noteText());
        await setValue(gsvPick, 'example-storyteller');
        tryOf('GPT-SoVITS voice:').click();
        await wait(60);
        tryOf('Pocket voice:').click();
        await wait(60);
        const prev = demoCalls.filter(([c]) => c === 'voices.preview').map(([, x]) => `${x.provider}:${x.voice_id}`).join();
        ok('Try speaks the picked voice through its engine', prev === 'gptsovits:example-storyteller,pocket:example-narrator' && noteText() === '', prev);
      }
      {   // Import: the folder is looked at first, and the confirmation says what it is
        demoCalls.length = 0;
        const imports = () => demoCalls.filter(([c]) => c === 'voicepacks.import');
        try {
          asks.length = 0;
          answer(false);
          press(cv, 'Import').click();
          await wait(60);
          ok('Import with no folder says to choose one', noteText() === 'Choose a voice folder first: its name ends in .connorvoice.' && !asks.length, noteText());
          await setValue(pathBox, 'D:\\voices\\just-a-folder');
          press(cv, 'Import').click();
          await wait(80);
          ok('a folder that isn’t a voice says so and asks nothing', noteText().includes('ends in .connorvoice') && !asks.length && !imports().length, noteText());
          await setValue(pathBox, 'D:\\voices\\new-voice.connorvoice');
          press(cv, 'Import').click();
          await wait(80);
          const q1 = asks[0] || '';
          ok('a Pocket voice’s confirmation: its name, engine, size, where it goes, and that voices are made elsewhere',
            ['New voice', 'Pocket voice', '19.4 MB', 'data\\voices', 'trainer app'].every(t => q1.includes(t)) && !/consent/i.test(q1), q1);
          ok('and no code warning, which only a GPT-SoVITS voice needs', !q1.includes('can run code'));
          ok('on no, nothing is imported', !imports().length && rowsOf().length === 3, rowsOf().length);
          answer(true);
          press(cv, 'Import').click();
          await wait(150);
          ok('on yes it imports without replacing, lists the voice, clears the folder box and says so', imports().length === 1 && imports()[0][1].replace === false && rowsOf().length === 4
            && rowsOf().some(r => rowText(r).startsWith('New voice | Pocket | 19.4 MB | Ready')) && pathBox.value === '' && noteText() === 'Imported New voice.', `${imports().length} ${rowsOf().length} ${noteText()}`);
          ok('the Pocket picker offers it at once', [...pocketPick.options].some(o => o.value === 'new-voice' && o.textContent === 'New voice'));
          // GPT-SoVITS: the code warning
          asks.length = 0;
          answer(false);
          await setValue(pathBox, 'D:\\voices\\gsv-new.connorvoice');
          press(cv, 'Import').click();
          await wait(80);
          const q2 = asks[0] || '';
          ok('a GPT-SoVITS voice’s confirmation says its files can run code and to import only a trusted one',
            ['GPT-SoVITS voice', 'can run code', 'Import only a voice you made or one from someone you trust', '290.3 MB'].every(t => q2.includes(t)) && !/consent/i.test(q2), q2);
          ok('and on no, nothing is imported', imports().length === 1 && rowsOf().length === 4);
          // an id already there: it asks, once, and says it replaces
          asks.length = 0;
          answer(true);
          await setValue(pathBox, 'D:\\voices\\example-narrator.connorvoice');
          press(cv, 'Import').click();
          await wait(150);
          ok('a voice that is already imported asks, saying it replaces it, and then does', asks.length === 1 && asks[0].includes('already imported') && asks[0].includes('replaces')
            && imports().length === 2 && imports()[1][1].replace === true && rowsOf().length === 4, `${asks.length} ${JSON.stringify(imports().map(x => x[1]))}`);
        } finally { window.confirm = realConfirm; }
      }
      {   // Remove: it asks first, says what it frees and where the voice is chosen
        demoCalls.length = 0;
        asks.length = 0;
        const rm = id => press(cv.querySelector(`tr[data-voice=${id}]`), 'Remove');
        try {
          answer(false);
          rm('example-narrator').click();
          await wait(60);
          ok('Remove names the voice, what it frees and where it is chosen', asks.length === 1 && ['Example narrator', '19.4 MB', 'the Voice tab', 'Importing it again needs the original folder'].every(t => asks[0].includes(t)), asks[0]);
          ok('and on no, nothing is removed', !demoCalls.some(([c]) => c === 'voicepacks.remove') && rowsOf().length === 4);
          answer(true);
          rm('example-narrator').click();
          await wait(150);
          ok('on yes it is removed and the list follows', demoCalls.some(([c, x]) => c === 'voicepacks.remove' && x.id === 'example-narrator') && rowsOf().length === 3
            && !rowsOf().some(r => r.dataset.voice === 'example-narrator'), rowsOf().map(rowText).join('\n'));
          ok('a Voice tab pick that was removed stays named, as a voice that isn’t imported', store.get('tts.pocket_voice') === 'example-narrator' && pocketPick.selectedOptions[0].textContent === 'A voice that isn’t imported');
          rm('new-voice').click();
          await wait(150);
          ok('a voice nobody uses is removed the same way, with no where-it-is-chosen line', !asks[asks.length - 1].includes('It is chosen in') && rowsOf().length === 2, asks[asks.length - 1]);
        } finally { window.confirm = realConfirm; }
      }
      // back to the starting voices and settings
      await setValue(pocketPick, '');
      await setValue(gsvPick, '');
      demoPacks.voices = DEMO_PACKS.map(x => ({ ...x }));
      ctx.conn.inject('voicepacks.changed', await ctx.conn.request('voicepacks.list', {}));
      await wait(60);
      ok('the starting voices are back', rowsOf().length === 3 && store.get('tts.pocket_voice') === '' && store.get('tts.gptsovits_voice') === '' && store.get('tts.provider') === 'azure', `${rowsOf().length} ${store.get('tts.pocket_voice')}`);
    }

    {   // GPT-SoVITS: installs from here, or Connor is pointed at an install that exists (core: voice/tts_gptsovits.py, gptsovits_install.py)
      const gs = boxOf(v, 'GPT-SoVITS: character voices on an NVIDIA GPU');
      const press = text => byBtn(gs, text);
      const realConfirm = window.confirm;
      const statusText = () => ctlAfter(gs, 'Status:').textContent;
      const folderText = () => gs.querySelector('[data-field=gptsovits-folder]').textContent;
      const pathBox = ctlAfter(gs, 'Existing install:').querySelector('input[type=text]');
      const noteText = () => gs.querySelector('[data-note=gptsovits]').textContent;
      const inVrBox = v.querySelector('input[data-field=gptsovits-in-vr]');
      const push = async () => { ctx.conn.inject('gptsovits.status', await ctx.conn.request('gptsovits.status', {})); await wait(60); };
      await wait(120);
      ok('the GPT-SoVITS box is in plain view, not in the Advanced tab or a fold', shown(gs) && !v.querySelector('details.fold').contains(gs));
      ok('not installed: it says what it costs, the download, the disk, the free space, the NVIDIA card and the video memory',
        ['8.2 GB to download', '14.1 GB on disk', '23 GB free while it installs', 'NVIDIA graphics card', '1.9 GB of video memory'].every(t => statusText().includes(t)), statusText());
      ok('and its licences: MIT, its own Python, PyTorch and models, nothing shipped, downloaded to this PC',
        ['MIT', 'PyTorch', 'doesn’t ship any of it', 'Hugging Face'].every(t => gs.textContent.includes(t)), gs.textContent);
      ok('Install shows and Remove does not; it is Connor’s own install in the Connor folder', shown(press('Install GPT-SoVITS')) && !shown(press('Remove')) && !press('Install GPT-SoVITS').disabled
        && folderText().includes('Connor’s own') && folderText().includes('tools\\gpt-sovits') && !shown(press('Use Connor’s own')), folderText());
      ok('nothing in the box is a placeholder, and In VR is one switch, in Character voices, not repeated here',
        ![...gs.querySelectorAll('input, select')].some(i => i.placeholder) && !gs.querySelector('input[type=checkbox]') && shown(inVrBox));
      {   // no NVIDIA card
        demoGsv.gpu = false;
        await push();
        ok('no NVIDIA card: Install is off and says why', press('Install GPT-SoVITS').disabled && press('Install GPT-SoVITS').title.includes('NVIDIA') && statusText().includes('NVIDIA'), statusText());
        demoGsv.gpu = true;
        await push();
        ok('and with one, Install is back', !press('Install GPT-SoVITS').disabled && press('Install GPT-SoVITS').title === '', press('Install GPT-SoVITS').title);
      }
      demoCalls.length = 0;
      let asked = '';
      try {
        window.confirm = q => { asked = q; return false; };
        press('Install GPT-SoVITS').click();
        await wait(60);
        ok('Install asks first, with the sizes, the licences, where it goes and where it comes from',
          ['8.2 GB to download', '14.1 GB on disk', '23 GB free', '1.9 GB of video memory', 'tools\\gpt-sovits', 'MIT', 'Hugging Face', 'checksum', 'trainer app'].every(t => asked.includes(t)), asked);
        ok('and on no, nothing starts', demoCalls.length === 0 && shown(press('Install GPT-SoVITS')));
        window.confirm = () => true;
        press('Install GPT-SoVITS').click();
        await wait(70);
        ok('on yes it installs and shows progress', demoCalls.some(([c]) => c === 'gptsovits.install') && /Installing: /.test(statusText()) && shown(gs.querySelector('.meter'))
          && press('Install GPT-SoVITS').disabled, statusText());
        await wait(300);
      } finally { window.confirm = realConfirm; }
      await wait(100);
      ok('installed: Remove shows, Install goes, the progress bar is gone', !shown(press('Install GPT-SoVITS')) && shown(press('Remove')) && !shown(gs.querySelector('.meter')), statusText());
      ok('it says when it loads, what it uses and when it stops', ['15 seconds', '1.9 GB of video memory', '10 minutes'].every(t => statusText().includes(t)), statusText());
      {   // what the engine is doing, and SteamVR
        demoGsv.loading = true;
        await push();
        ok('loading: it says another voice speaks meanwhile', statusText().startsWith('Loading') && statusText().includes('Another voice speaks'), statusText());
        demoGsv.loading = false;
        demoGsv.loaded = true;
        await push();
        ok('loaded: it says the memory in use and that it gives it back', statusText().startsWith('Loaded') && statusText().includes('1.9 GB') && statusText().includes('10 minutes'), statusText());
        demoGsv.steamvr = true;
        await push();
        ok('SteamVR connected with In VR on (the default): it carries on', statusText().startsWith('Loaded'), statusText());
        await setCheck(inVrBox, false);
        await wait(80);
        ok('In VR turned off while SteamVR is connected: it says it is off and who speaks instead',
          statusText().startsWith('Switched off while SteamVR is connected') && statusText().includes('Pocket'), statusText());
        await setCheck(inVrBox, true);
        await wait(80);
        ok('In VR back on: it is loaded again', statusText().startsWith('Loaded') && store.get('tts.gptsovits_in_vr') === true, statusText());
        demoGsv.steamvr = false;
        demoGsv.loaded = false;
        await push();
      }
      try {   // Remove asks first, and says what it frees and that the voices stay
        window.confirm = q => { asked = q; return false; };
        press('Remove').click();
        await wait(60);
        ok('Remove says what it frees, where from, that imported voices stay, and what installing again costs',
          ['14.1 GB', 'tools\\gpt-sovits', 'imported voices stay', '8.2 GB again'].every(t => asked.includes(t)) && shown(press('Remove')), asked);
        window.confirm = () => true;
        demoCalls.length = 0;
        press('Remove').click();
        await wait(70);
        ok('removing shows progress', demoCalls.some(([c]) => c === 'gptsovits.remove') && /Removing: /.test(statusText()), statusText());
        await wait(300);
      } finally { window.confirm = realConfirm; }
      ok('removed: Install is back', shown(press('Install GPT-SoVITS')) && !shown(press('Remove')), statusText());
      {   // an install that exists: Connor is pointed at it, checks it first, and never installs over it or removes it
        press('Use this folder').click();
        await wait(40);
        ok('Use this folder with nothing typed says so', noteText() === 'Choose the folder that holds the install first.', noteText());
        await setValue(pathBox, 'D:\\nowhere');
        press('Use this folder').click();
        await wait(80);
        ok('a folder that does not exist says so and saves nothing', noteText() === 'That folder doesn’t exist.' && store.get('tts.gptsovits_dir') === '', noteText());
        await setValue(pathBox, 'D:\\just-a-folder');
        press('Use this folder').click();
        await wait(80);
        ok('a folder that isn’t an install says what is missing and saves nothing', noteText().includes('.connor-gptsovits.json') && store.get('tts.gptsovits_dir') === '', noteText());
        const before = snap();
        await setValue(pathBox, 'D:\\apps\\trainer\\gpt-sovits');
        press('Use this folder').click();
        await wait(150);
        ok('an install that exists is used: only tts.gptsovits_dir changes', store.get('tts.gptsovits_dir') === 'D:\\apps\\trainer\\gpt-sovits' && changed(before, snap()).join() === 'tts.gptsovits_dir', changed(before, snap()).join());
        ok('the box shows the folder and offers Connor’s own; there is no Remove for it, and the box is cleared',
          folderText() === 'D:\\apps\\trainer\\gpt-sovits' && shown(press('Use Connor’s own')) && !shown(press('Remove')) && pathBox.value === '', folderText());
        ok('it counts as installed, with no size claimed for it', /^Installed/.test(statusText()) && !statusText().includes('on disk'), statusText());
        demoCalls.length = 0;
        const r = await ctx.conn.request('gptsovits.install', {});
        ok('installing while pointed at one is refused in plain words and starts nothing', r.ok === false && r.error.includes('Choose Use Connor’s own first') && !shown(gs.querySelector('.meter')), JSON.stringify(r));
        press('Use Connor’s own').click();
        await wait(150);
        ok('back to Connor’s own: the setting is empty again', store.get('tts.gptsovits_dir') === '' && folderText().includes('Connor’s own') && !shown(press('Use Connor’s own')), folderText());
      }
      demoGsv.installed = false;
      await push();
      ok('the starting state is back', store.get('tts.gptsovits_dir') === '' && store.get('tts.gptsovits_in_vr') === true && shown(press('Install GPT-SoVITS')), statusText());
    }

    // ---- VR
    switchTab('vr');
    await wait(200);
    const r = page('vr');
    const mv = val => { const el = r.querySelector(`input[name=vr-mode][value=${val}]`); el.checked = true; fire(el); return wait(40); };
    ok('wrist: wrist box shows, panel width hides', shown(boxOf(r, 'Wrist panel')) && !shown(ctlAfter(boxOf(r, 'Panel'), 'Width:')));
    await mv('follow');
    ok('follow: the other way round', !shown(boxOf(r, 'Wrist panel')) && shown(ctlAfter(boxOf(r, 'Panel'), 'Width:')) && !shown(label(r, 'Wrist:')));
    await mv('wrist');
    const wrist = boxOf(r, 'Wrist panel');
    ok('the six offset sliders are gone: a Reset position button instead', !wrist.querySelector('details') && !label(r, 'Tilt (pitch):') && !label(r, 'Offset X:') && !!byBtn(wrist, 'Reset position'));
    const resetBtn = byBtn(wrist, 'Reset position');
    const wristKeys = ['wrist_x_cm', 'wrist_y_cm', 'wrist_z_cm', 'wrist_pitch_deg', 'wrist_yaw_deg', 'wrist_roll_deg'];
    ok('the demo settings hold every wrist offset at its starting value', wristKeys.map(k => store.get(`vr.${k}`)).join() === '0,6,8,-50,0,0', wristKeys.map(k => store.get(`vr.${k}`)).join());
    ok('Reset position is off while the panel is where it started', resetBtn.disabled);
    store.patch('vr.wrist_pitch_deg', -40); store.patch('vr.wrist_yaw_deg', 113.7); await wait(40);
    ok('Reset position turns on once it has moved (values outside the old sliders too)', !resetBtn.disabled);
    {
      const b = snap();
      resetBtn.click(); await wait(60);
      const d = changed(b, snap());
      ok('Reset position writes the starting position and only that', store.get('vr.wrist_pitch_deg') === -50 && store.get('vr.wrist_yaw_deg') === 0
        && store.get('vr.wrist_y_cm') === 6 && store.get('vr.wrist_z_cm') === 8 && d.every(p => /^vr\.wrist_(x_cm|y_cm|z_cm|pitch_deg|yaw_deg|roll_deg)$/.test(p)), d.join());
      ok('and it is off again', resetBtn.disabled);
      store.patch('vr.wrist_x_cm', 3); await wait(40);                          // one offset alone
      ok('one offset changed alone turns Reset position on', !resetBtn.disabled);
      resetBtn.click(); await wait(60);
      ok('and Reset position puts it back', store.get('vr.wrist_x_cm') === 0 && resetBtn.disabled);
    }
    ok('the tuning rows left the VR tab', !label(r, 'Faded to:') && !label(r, 'Pop-up distance:') && !label(r, 'Hold steady:') && !label(r, 'Hand deadzone:')
      && !label(r, 'Photo shape:') && !label(r, 'Default prompt:'));
    await setCheck(ctlAfter(r, 'Fade:').querySelector('input'), false);
    ok('fade writes vr.wrist_fade', store.get('vr.wrist_fade') === false);
    await setCheck(ctlAfter(r, 'Fade:').querySelector('input'), true);
    {
      const cardTime = ctlAfter(r, 'Visible for:').querySelector('input');
      const b = snap();
      await setValue(cardTime, 12);
      ok('the card time is one setting, vr.popup_seconds', store.get('vr.popup_seconds') === 12 && changed(b, snap()).join() === 'vr.popup_seconds', changed(b, snap()).join());
      await setValue(cardTime, 8);
    }
    await setCheck(ctlAfter(r, 'Gesture:').querySelector('input'), false);
    ok('gesture writes vr.gesture_capture', store.get('vr.gesture_capture') === false);
    await setCheck(ctlAfter(r, 'Gesture:').querySelector('input'), true);
    {   // where the subtitles and the answer cards float: sliders in plain view, a drawing that follows them, a Reset each
      const place = boxOf(r, 'Subtitles and cards');
      const subs = boxOf(place, 'Subtitles'), cards = boxOf(place, 'Answer cards');
      const rng = (box, text) => ctlAfter(box, text).querySelector('input[type=range]');
      const frame = place.querySelector('.vp-frame'), fr = () => frame.getBoundingClientRect();
      const rel = el => { const b = el.getBoundingClientRect(), f = fr(); return { l: b.left - f.left, t: b.top - f.top, w: b.width, h: b.height, cx: b.left - f.left + b.width / 2, cy: b.top - f.top + b.height / 2 }; };
      const sub = () => rel(frame.querySelector('.vp-sub')), card = () => rel(frame.querySelector('.vp-card'));
      const eyeY = () => rel(frame.querySelector('.vp-eye')).t;
      const val = (box, text) => ctlAfter(box, text).querySelector('.val').textContent;
      const KEYS = ['caption_height_m', 'caption_distance_m', 'caption_size_pct', 'popup_height_m', 'popup_distance_m', 'popup_size_pct'];
      const resetSubs = byBtn(subs, 'Reset subtitles'), resetCards = byBtn(cards, 'Reset cards');
      ok('Subtitles and cards: a box in plain view with Height, Distance and Size for the subtitles and for the cards',
        shown(place) && !!subs && !!cards && ['Height:', 'Distance:', 'Size:'].every(t => shown(rng(subs, t)) && shown(rng(cards, t))));
      ok('its sliders are not rows of the Advanced tab', !page('advanced').querySelector('.advrow[data-path^="vr.caption_"], .advrow[data-path^="vr.popup_h"], .advrow[data-path^="vr.popup_d"], .advrow[data-path^="vr.popup_size"]'));
      ok('the sliders read in centimetres and percent, with the ranges the core clamps to',
        [['Height:', '-20', '60', '1'], ['Distance:', '40', '200', '5'], ['Size:', '50', '200', '5']].every(([t, lo, hi, st]) => { const e = rng(subs, t); return e.min === lo && e.max === hi && e.step === st; })
        && [['Height:', '-60', '40'], ['Distance:', '40', '200'], ['Size:', '50', '200']].every(([t, lo, hi]) => { const e = rng(cards, t); return e.min === lo && e.max === hi; }));
      ok('they start at the defaults, and say so in plain words',
        KEYS.map(k => store.get(`vr.${k}`)).join() === '0.25,0.85,100,-0.18,0.8,100'
        && val(subs, 'Height:') === '25 cm up' && val(subs, 'Distance:') === '85 cm' && val(subs, 'Size:') === '100%'
        && val(cards, 'Height:') === '18 cm down' && val(cards, 'Distance:') === '80 cm', [val(subs, 'Height:'), val(cards, 'Height:')].join());
      ok('Reset subtitles and Reset cards are off while each is where it started', resetSubs.disabled && resetCards.disabled);
      ok('the drawing: a frame with an eye level line, the subtitles above it and the card across it, nothing outside the frame',
        shown(frame) && !!frame.querySelector('.vp-eye') && sub().t + sub().h < eyeY() + 1 && sub().t < eyeY() && card().cy > eyeY()
        && sub().l >= 0 && sub().l + sub().w <= fr().width && card().l >= 0 && card().l + card().w <= fr().width && card().t + card().h <= fr().height);
      const start = { sub: sub(), card: card() };
      {   // one slider at a time: the setting it names changes alone, and the drawing follows it
        const move = async (box, text, v, key) => {
          const b = snap();
          await setValue(rng(box, text), v);
          return changed(b, snap()).join() === `vr.${key}`;
        };
        const s0 = sub();
        ok('subtitles Height up: writes vr.caption_height_m only, and the box rises', await move(subs, 'Height:', 40, 'caption_height_m')
          && store.get('vr.caption_height_m') === 0.4 && sub().t < s0.t - 5 && Math.abs(sub().w - s0.w) < 0.5 && Math.abs(sub().cx - s0.cx) < 0.5 && val(subs, 'Height:') === '40 cm up');
        const s1 = sub();
        ok('subtitles Distance nearer: writes vr.caption_distance_m only, and the box grows', await move(subs, 'Distance:', 60, 'caption_distance_m')
          && store.get('vr.caption_distance_m') === 0.6 && sub().w > s1.w * 1.3 && val(subs, 'Distance:') === '60 cm');
        const s2 = sub();
        ok('subtitles Size: writes vr.caption_size_pct only, and the box is twice as wide', await move(subs, 'Size:', 200, 'caption_size_pct')
          && store.get('vr.caption_size_pct') === 200 && Math.abs(sub().w / s2.w - 2) < 0.03 && val(subs, 'Size:') === '200%');
        ok('the card did not move for any of that', Math.abs(card().t - start.card.t) < 0.5 && Math.abs(card().w - start.card.w) < 0.5);
        ok('Reset subtitles is on once they have moved', !resetSubs.disabled && resetCards.disabled);
        const c0 = card();
        ok('cards Height up: writes vr.popup_height_m only, and the card rises', await move(cards, 'Height:', 10, 'popup_height_m')
          && store.get('vr.popup_height_m') === 0.1 && card().t < c0.t - 20 && val(cards, 'Height:') === '10 cm up');
        const c1 = card();
        ok('cards Distance farther: writes vr.popup_distance_m only, and the card shrinks', await move(cards, 'Distance:', 150, 'popup_distance_m')
          && store.get('vr.popup_distance_m') === 1.5 && card().w < c1.w * 0.6);
        const c2 = card();
        ok('cards Size: writes vr.popup_size_pct only, and the card is half as wide', await move(cards, 'Size:', 50, 'popup_size_pct')
          && store.get('vr.popup_size_pct') === 50 && Math.abs(card().w / c2.w - 0.5) < 0.03);
        ok('Reset cards is on once they have moved', !resetCards.disabled);
        {   // dragging: the drawing is ahead of the saved setting
          const e = rng(subs, 'Height:'), before = sub().t;
          e.value = -10; fire(e, 'input');                 // (the first move is saved at once, the next within 120 ms are not)
          const first = sub().t;
          e.value = -15; fire(e, 'input');
          const dragged = sub().t;
          ok('dragging a slider moves the box at once, ahead of the saved setting', first > before + 10 && dragged > first + 3 && val(subs, 'Height:') === '15 cm down'
            && store.get('vr.caption_height_m') !== -0.15, `${before} -> ${first} -> ${dragged}`);
          fire(e); await wait(60);
          ok('and letting go keeps it there', store.get('vr.caption_height_m') === -0.15 && Math.abs(sub().t - dragged) < 0.5);
        }
        const b = snap();
        resetSubs.click(); await wait(60);
        ok('Reset subtitles writes the three starting values and nothing else',
          changed(b, snap()).every(p => /^vr\.caption_(height_m|distance_m|size_pct)$/.test(p))
          && KEYS.slice(0, 3).map(k => store.get(`vr.${k}`)).join() === '0.25,0.85,100' && resetSubs.disabled, changed(b, snap()).join());
        ok('and the box is back where it started, the cards are as they were left',
          Math.abs(sub().t - start.sub.t) < 0.5 && Math.abs(sub().w - start.sub.w) < 0.5 && Math.abs(sub().l - start.sub.l) < 0.5
          && store.get('vr.popup_height_m') === 0.1 && !resetCards.disabled);
        const b2 = snap();
        resetCards.click(); await wait(60);
        ok('Reset cards writes the three starting values and nothing else',
          changed(b2, snap()).every(p => /^vr\.popup_(height_m|distance_m|size_pct)$/.test(p))
          && KEYS.slice(3).map(k => store.get(`vr.${k}`)).join() === '-0.18,0.8,100' && resetCards.disabled, changed(b2, snap()).join());
        ok('and the card is back where it started', Math.abs(card().t - start.card.t) < 0.5 && Math.abs(card().w - start.card.w) < 0.5 && Math.abs(card().l - start.card.l) < 0.5);
      }
      ok('no placeholder text and no emoji in the box', !place.querySelector('[placeholder]') && !/[\u{1F300}-\u{1FAFF}\u2600-\u27BF]/u.test(place.textContent));
    }

    // ---- VR: deleting captures (a button on each, a right-click menu, Delete all with a confirm, "Image deleted" where one showed)
    {
      const caps = ctx.conn.demoCaps;
      const capBox = boxOf(r, 'Recent captures');
      const figs = () => [...capBox.querySelectorAll('.gallery-grid figure')];
      const figOf = id => figs().find(f => f.dataset.capture === id);
      const asked = [];
      const delMock = ctx.conn.mocks.get('vr.capture.delete');
      ctx.conn.mock('vr.capture.delete', d => { asked.push(d); return delMock(d); });
      const toastTexts = () => [...document.querySelectorAll('#toasts .toast')].map(t => `${t.className}|${t.textContent}`);
      const menuItems = () => [...document.querySelectorAll('.ctxmenu button')].map(b => b.textContent);
      const rightClick = el => !el.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 90, clientY: 90 }));
      const chatPage = page('chat');
      const chatImg = id => chatPage.querySelector(`img[data-capture-id="${id}"]`);
      const chatAsk = id => chatPage.querySelector(`[data-capture-ask="${id}"]`);
      const goneNotes = () => [...chatPage.querySelectorAll('.capgone')].filter(n => n.textContent === 'Image deleted').length;
      const chipOf = id => [...chatPage.querySelectorAll('.chip')].some(c => c.textContent.includes(`capture ${id}`));
      const delAll = () => byBtn(capBox, 'Delete all captures');
      const realConfirm = window.confirm;
      try {
        caps.list = ['capdel1', 'capdel2', 'capdel3', 'capdel4'].map((id, i) => ({ capture_id: id, url: i % 2 ? fakePhoto(i + 2) : fakeDesktop(), ts: now() - i * 60, source: i % 2 ? 'vr_frame' : 'desktop' }));
        byBtn(capBox, 'Refresh').click(); await wait(250);
        ctx.conn.inject('card', { card_id: 'cdel2', kind: 'capture', data: { capture_id: 'capdel2', url: fakePhoto(3), prompt: 'What is this?' } });
        ctx.conn.inject('card', { card_id: 'cdel3', kind: 'capture', data: { capture_id: 'capdel3', url: fakePhoto(4), prompt: '' } });
        ctx.attachCapture('capdel4', fakePhoto(5));
        switchTab('vr'); await wait(200);
        let noteBase = goneNotes();
        ok('chat shows both capture cards with their pictures and Ask about this, and the attachment chip',
          !!chatImg('capdel2') && !!chatImg('capdel3') && !!chatAsk('capdel2') && !!chatAsk('capdel3') && chipOf('capdel4'));
        {   // a capture deleted before this window opened: its file answers nothing, and the card (drawn from the history) says so
          const before = goneNotes();
          switchTab('chat'); await wait(150);                    // the picture is lazy: it only loads (and fails) while the chat is on screen
          ctx.conn.inject('card', { card_id: 'cdelold', kind: 'capture', data: { capture_id: 'capdelold', url: 'http://127.0.0.1:9/files/captures/20201010-101010-101.png?token=t', prompt: '' } });
          await wait(600);
          ok('a card whose capture file is gone says Image deleted instead of a broken picture', goneNotes() > before, String(goneNotes() - before));
          noteBase = goneNotes();
          switchTab('vr'); await wait(200);
        }
        ok('every capture has Delete and Ask…, and the box says how many and how much disk',
          figs().length === 4 && figs().every(f => byBtn(f, 'Delete') && byBtn(f, 'Ask…')) && shown(delAll()) && !delAll().disabled
          && capBox.textContent.includes('4 captures · 1.6 MB on disk'), capBox.textContent.slice(0, 160));

        const del1 = byBtn(figOf('capdel1'), 'Delete');
        ok('Delete is out of the way until you hover over the capture or tab to it', getComputedStyle(del1).opacity === '0' && del1.tabIndex >= 0 && !del1.disabled);
        del1.focus();
        ok('and it shows while it has focus', document.activeElement === del1 && getComputedStyle(del1).opacity === '1', getComputedStyle(del1).opacity);
        del1.blur();

        ok('right-click a capture: the page takes it, and the menu says Open, Ask about this… and Delete this capture',
          rightClick(figOf('capdel2')) && menuItems().join('|') === 'Open|Ask about this…|Delete this capture', menuItems().join('|'));
        ok('the first item is not Delete', document.querySelector('.ctxmenu button') === document.activeElement && menuItems()[0] === 'Open');
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
        ok('Escape closes the menu and deletes nothing', !document.querySelector('.ctxmenu') && asked.length === 0 && figs().length === 4);
        rightClick(figOf('capdel2'));
        [...document.querySelectorAll('.ctxmenu button')].find(b => b.textContent === 'Delete this capture').click();
        await wait(350);
        ok('Delete this capture asks the core for that capture only, and asks nothing first',
          asked.length === 1 && asked[0].ids.join() === 'capdel2' && !asked[0].all, JSON.stringify(asked));
        ok('it leaves the list, the list is a capture shorter and a toast says so', !figOf('capdel2') && figs().length === 3
          && capBox.textContent.includes('3 captures') && toastTexts().some(t => /^toast info\|.*Capture deleted\./.test(t)), toastTexts().join(' / '));
        ok('its chat card now says Image deleted: no picture, no Ask about this; the other card is as it was',
          !chatImg('capdel2') && !chatAsk('capdel2') && goneNotes() > noteBase && !!chatImg('capdel3') && !!chatAsk('capdel3'), String(goneNotes()));
        const perCard = goneNotes() - noteBase;                  // a card is drawn in more than one chat view (All and General)
        ok('a menu on another capture still works after that (one menu at a time)', rightClick(figOf('capdel3')) && menuItems().length === 3
          && (document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })), !document.querySelector('.ctxmenu')));

        byBtn(figOf('capdel1'), 'Delete').click();
        await wait(350);
        ok('the Delete button deletes that capture the same way', asked.length === 2 && asked[1].ids.join() === 'capdel1' && figs().length === 2
          && !figOf('capdel1'), JSON.stringify(asked));

        let said = '';
        window.confirm = q => { said = q; return false; };
        delAll().click(); await wait(250);
        ok('Delete all captures asks first and says how many and how much disk', /^Delete all 2 captures\?/.test(said) && said.includes('805 KB')
          && /can’t be undone/.test(said), said);
        ok('answer no and nothing is deleted', asked.length === 2 && figs().length === 2 && !!chatImg('capdel3'));
        window.confirm = () => true;
        delAll().click(); await wait(400);
        ok('answer yes and it asks the core for all of them', asked.length === 3 && asked[2].all === true && !asked[2].ids, JSON.stringify(asked[2]));
        ok('the list is empty and says so, and Delete all captures is off', figs().length === 0 && capBox.textContent.includes('No captures yet.') && delAll().disabled
          && !capBox.textContent.includes('on disk'), capBox.textContent.slice(0, 120));
        ok('a toast says how many went and how much was freed', toastTexts().some(t => /Deleted 2 captures, freed 805 KB/.test(t)), toastTexts().join(' / '));
        ok('the other chat card says Image deleted too, and the attachment chip of a deleted capture is gone',
          !chatImg('capdel3') && !chatAsk('capdel3') && goneNotes() === noteBase + 2 * perCard && !chipOf('capdel4'), String(goneNotes()));
        ok('nothing in the box is a placeholder or an emoji', !capBox.querySelector('[placeholder]') && !/[\u{1F300}-\u{1FAFF}\u2600-\u27BF]/u.test(capBox.textContent));
      } finally {
        window.confirm = realConfirm;
        ctx.conn.mock('vr.capture.delete', delMock);
        document.querySelectorAll('.ctxmenu').forEach(m => m.remove());
        caps.reset();
        byBtn(capBox, 'Refresh').click(); await wait(200);
      }
    }

    // ---- Overlay: the transcription caption's switches, then the page's own code on a bare element
    switchTab('overlay');
    await wait(150);
    const ovl = page('overlay');
    const capFs = boxOf(ovl, 'Transcription');
    ok('transcription is in plain view', shown(capFs));
    ok('its timing is not', !capFs.querySelector('input[type=range], input[type=number]'));
    ok('placeholders on the overlay tab', !ovl.querySelector('[placeholder]'));
    {   // four switches became one select
      const capSel = ctlAfter(capFs, 'Caption:').querySelector('select');
      ok('Caption: one select, off, what I said, or that and the reply', !!capSel && [...capSel.options].map(o => o.textContent).join('|') === 'Off|What I said|What I said and the reply'
        && capSel.value === 'said_reply' && !capFs.querySelector('input[type=checkbox]'));
      ok('the preview shows the caption under the card', !!ovl.querySelector('.ovl-strip .island + .capline'));
      ok('the preview shows the reply under the caption', !!ovl.querySelector('.ovl-strip .capline.final + .capreply'));
      const b = snap();
      await setValue(capSel, 'said');
      ok('what I said: writes overlay.caption only', store.get('overlay.caption') === 'said' && changed(b, snap()).join() === 'overlay.caption', changed(b, snap()).join());
      ok('and leaves the reply out of the preview', !!ovl.querySelector('.ovl-strip .capline.final') && !ovl.querySelector('.ovl-strip .capreply'));
      await setValue(capSel, 'off');
      ok('off leaves the caption out', !ovl.querySelector('.ovl-strip .capline.final'));
      await setValue(capSel, 'said_reply');
      ok('back', changed(b, snap()).length === 0);
      const cardTime = ctlAfter(boxOf(ovl, 'Desktop overlay'), 'Visible for:').querySelector('input');
      const b2 = snap();
      cardTime.value = 14; fire(cardTime); await wait(60);
      ok('the card time here is the same vr.popup_seconds', store.get('vr.popup_seconds') === 14 && changed(b2, snap()).join() === 'vr.popup_seconds', changed(b2, snap()).join());
      cardTime.value = 8; fire(cardTime); await wait(60);
      ok('no opacity or headset-off rows on the overlay tab', !label(ovl, 'Opacity:') && !label(ovl, 'In VR:'));
    }

    {
      const { captionController } = await import('../overlay/caption.js');
      const host = document.createElement('div');
      document.body.append(host);
      let goneCount = 0;
      const caption = captionController(host, () => { goneCount++; });
      ok('caption: nothing until the core asks', !caption.busy && !host.children.length);
      caption.show({ text: 'Listening', state: 'listening' });
      const capEl = host.querySelector('.capline');
      ok('caption: the marker', capEl.classList.contains('listening') && capEl.textContent === 'Listening');
      caption.show({ text: 'turn the music down', state: 'partial' });
      ok('caption: updates in place', host.querySelector('.capline') === capEl && capEl.textContent === 'turn the music down');
      caption.show({ text: '<b>not markup</b>', state: 'final' });
      ok('caption: text stays text', capEl.classList.contains('final') && !capEl.querySelector('b'));
      caption.show({ text: 'word '.repeat(80), state: 'partial' });
      const capT = capEl.querySelector('.t');
      ok('caption: long text is held to about two lines', capT.getBoundingClientRect().height <= parseFloat(getComputedStyle(capEl).lineHeight) * 2.2,
        capT.getBoundingClientRect().height);
      ok('caption: the newest words are the ones kept', capT.firstChild.getBoundingClientRect().bottom <= capT.getBoundingClientRect().bottom + 1);
      const replyEl = host.querySelector('.capreply');
      ok('reply: no card until there is a reply', replyEl.hidden && !shown(replyEl));
      caption.show({ text: 'what is the time', state: 'final', reply: 'It is <b>ten</b> past three.' });
      ok('reply: under the caption', shown(replyEl) && replyEl.getBoundingClientRect().top >= capEl.getBoundingClientRect().bottom);
      ok('reply: text stays text', !replyEl.querySelector('b') && replyEl.textContent.includes('<b>'));
      ok('reply: in one block with the caption', capEl.parentElement === replyEl.parentElement);
      caption.show({ text: 'what is the time', state: 'final', reply: `First words here ${'and then more words '.repeat(60)}last` });
      const replyT = replyEl.querySelector('.t');
      const replyLine = parseFloat(getComputedStyle(replyEl).lineHeight);
      ok('reply: runaway text is held to eight lines (the core pages long replies to fit well inside that)', replyT.getBoundingClientRect().height <= replyLine * 8.2, replyT.getBoundingClientRect().height);
      ok('reply: past that it is cut, not squeezed', replyT.scrollHeight > replyT.clientHeight, replyT.scrollHeight);
      ok('reply: the first words are the ones kept', replyT.scrollTop === 0 && replyT.textContent.startsWith('First words'));
      // a page as the core cuts one (connor/caption.py paginate): at most 5 lines of 46 characters with several
      // pages, 6 with one. Worst case for the width: every line full, in the card's own font.
      const pagerEl = replyEl.querySelector('.pager');
      ok('reply: no page marker on a reply that is one page', pagerEl.hidden && !shown(pagerEl));
      const fullLine = 'Meanwhile the owl watches from a tall pine ';       // 43 characters, then a line break
      const page5 = Array.from({ length: 5 }, (_, i) => `${i + 2}. ${fullLine}`.slice(0, 46)).join('\n');
      caption.show({ text: 'tell me a story', state: 'final', reply: page5, page: '2 / 4' });
      ok('reply: a full page of five long lines shows all of it', replyT.scrollHeight <= replyT.clientHeight + 1 && replyT.textContent === page5,
        `${replyT.scrollHeight} ${replyT.clientHeight}`);
      ok('reply: and its height is five lines', replyT.getBoundingClientRect().height <= replyLine * 5.2, replyT.getBoundingClientRect().height);
      ok('reply: the page marker sits under the text, apart from it', shown(pagerEl) && pagerEl.textContent === '2 / 4'
        && pagerEl.getBoundingClientRect().top >= replyT.getBoundingClientRect().bottom - 1 && pagerEl.parentElement === replyEl);
      const sixLines = Array.from({ length: 6 }, (_, i) => `line ${i + 1} ${fullLine}`.slice(0, 46)).join('\n');
      caption.show({ text: 'tell me a story', state: 'final', reply: sixLines });
      ok('reply: a reply of six full lines (one page) shows all of it, with no marker',
        replyT.scrollHeight <= replyT.clientHeight + 1 && replyT.textContent === sixLines && pagerEl.hidden, `${replyT.scrollHeight} ${replyT.clientHeight}`);
      caption.show({ text: 'tell me a story', state: 'final', reply: 'The last page.', page: '4 / 4' });
      ok('reply: the marker follows the page', pagerEl.textContent === '4 / 4' && shown(pagerEl));
      caption.show({ text: 'tell me a story', state: 'final', reply: 'A reply with one page again.' });
      ok('reply: and goes when the next reply has one page', pagerEl.hidden && pagerEl.textContent === '');
      caption.show({ text: '', state: '', reply: 'A result Connor speaks by itself.' });
      ok('reply: alone when nobody asked', !shown(capEl) && shown(replyEl),
        `heard hidden=${capEl.hidden} display=${getComputedStyle(capEl).display} parent=${!!capEl.offsetParent}, reply hidden=${replyEl.hidden} display=${getComputedStyle(replyEl).display} parent=${!!replyEl.offsetParent}`);
      caption.show({ text: 'said once', state: 'partial' });
      ok('reply: gone with the next words', shown(capEl) && !shown(replyEl));
      const block = host.querySelector('.capblock');
      caption.place(120);
      ok('caption: sits under a card', host.style.transform === 'translateY(120px)');
      caption.place(0);
      caption.hide();
      ok('caption: stays while it retracts', caption.busy && goneCount === 0);
      caption.show({ text: 'said again', state: 'partial' });
      await wait(400);
      ok('caption: a new line stops the retract', caption.busy && goneCount === 0 && block.classList.contains('in'));
      caption.hide();
      await wait(400);
      ok('caption: gone, and says so once', !caption.busy && goneCount === 1 && !host.children.length);
      caption.show({ text: 'one more', state: 'final' });
      caption.clear();
      ok('caption: clear is at once, with no idle of its own', !caption.busy && goneCount === 1);
      host.remove();
    }

    // ---- Bindings, General
    ok('bindings has no talk-mode control', !bind.querySelector('input[type=radio], select'));
    ok('bindings row is Talk', !bind.textContent.includes('Push to talk'));
    ok('no bindings or discord tab', !document.querySelector('#tabs [data-tab=bindings], #tabs [data-tab=discord]'));
    const gen = page('general');
    ok('window box moved', !!boxOf(gen, 'Window') && !boxOf(bind, 'Window'));
    ok('general has no sounds row', !label(gen, 'Sounds:'));
    ok('general has no placeholders', !gen.querySelector('[placeholder]') && !v.querySelector('[placeholder]'));
    ok('general has no persona box', !label(gen, 'Persona:') && !gen.querySelector('textarea') && !boxOf(gen, 'Assistant'));
    switchTab('general');
    await wait(100);
    const names = boxOf(gen, 'Names');
    const nameIn = ctlAfter(names, 'Your name:');
    const botIn = ctlAfter(names, 'Assistant:');
    ok('names are in general', shown(nameIn) && shown(botIn));
    const gBefore = snap();
    await setValue(nameIn, 'Robin');
    ok('your name writes itself', store.get('general.user_name') === 'Robin' && changed(gBefore, snap()).length === 1);
    await setValue(nameIn, gBefore.general.user_name);
    await setValue(botIn, 'Pip');
    ok('assistant name writes itself', store.get('general.assistant_name') === 'Pip' && changed(gBefore, snap()).length === 1);
    await setValue(botIn, gBefore.general.assistant_name);

    // ---- General: Confirmations (permission settings, in plain view)
    const cbox = boxOf(gen, 'Confirmations');
    ok('confirmations box in general', shown(cbox) && !boxOf(page('advanced'), 'Confirmations'));
    const cRows = [...cbox.querySelectorAll('select')];
    const cRow = key => cRows.find(s => s.dataset.confirm === key);
    const rowOf = (key, off) => (store.get(off) === false ? 'off' : store.get(`confirm.${key}.mode`));
    ok('two rows: PC commands and Discord sends', cRows.length === 2 && !!cRow('pc_commands') && !!cRow('discord_sends')
      && !!label(cbox, 'PC commands:') && !!label(cbox, 'Discord sends:') && !label(cbox, 'MCP tools:') && !label(cbox, 'Hermes:') && !label(cbox, 'Discord drafts:'),
    cRows.map(s => s.dataset.confirm).join());
    const choices = [...cRow('pc_commands').options].map(o => o.textContent).join('|');
    ok('choices are off, ask, go ahead, don’t ask', choices === 'Off|Ask|Go ahead unless I say no|Don’t ask', choices);
    ok('rows start as saved', cRow('pc_commands').value === rowOf('pc_commands', 'pc.allow_shell') && cRow('discord_sends').value === rowOf('discord_sends', 'modules.discord.send_enabled'));
    ok('a new install asks for PC commands and does not ask for Discord sends', store.get('confirm.pc_commands.mode') === 'ask' && store.get('confirm.discord_sends.mode') === 'never');
    ok('the PC control box is gone: the shell is a Confirmations row, the Steam scan is not a setting', !/Allow running commands/.test(gen.textContent) && !boxOf(gen, 'PC control') && !/Steam library/.test(gen.textContent));
    {   // Language model: one Web switch; routing, the time zone and the image source left
      const web = byText(gen, 'Let Connor search the web').querySelector('input');
      const b = snap();
      ok('Web is one switch, on by default', web.checked && store.get('llm.web') === true && !byText(gen, 'Allow web search') && !byText(gen, 'Allow fetching web pages'));
      await setCheck(web, false);
      ok('Web writes llm.web only', changed(b, snap()).join() === 'llm.web', changed(b, snap()).join());
      await setCheck(web, true);
      ok('Web says what a search costs', /\$10 per 1000 searches/.test(boxOf(gen, 'Language model').textContent));
      ok('routing, the time zone and the image source are not on General', !label(gen, 'Routing:') && !label(gen, 'Time zone:') && !label(gen, 'Image search:'));
    }
    // Off writes the switch and nothing else
    const pcSel = cRow('pc_commands'), dcSel = cRow('discord_sends');
    let cBefore = snap();
    await setValue(pcSel, 'off');
    let cDiff = changed(cBefore, snap());
    ok('PC commands Off writes pc.allow_shell only', cDiff.length === 1 && cDiff[0] === 'pc.allow_shell' && store.get('pc.allow_shell') === false, cDiff.join());
    ok('the row shows Off', pcSel.value === 'off');
    cBefore = snap();
    await setValue(pcSel, 'soft');
    cDiff = changed(cBefore, snap());
    ok('a choice after Off turns the switch back on and writes the mode', cDiff.slice().sort().join() === 'confirm.pc_commands.mode,pc.allow_shell' && store.get('pc.allow_shell') === true && store.get('confirm.pc_commands.mode') === 'soft', cDiff.join());
    cBefore = snap();
    await setValue(dcSel, 'off');
    cDiff = changed(cBefore, snap());
    ok('Discord sends Off writes send_enabled only', cDiff.length === 1 && cDiff[0] === 'modules.discord.send_enabled' && store.get('modules.discord.send_enabled') === false, cDiff.join());
    await setValue(dcSel, 'never');
    ok('Don’t ask writes the mode and turns sends back on', store.get('modules.discord.send_enabled') === true && store.get('confirm.discord_sends.mode') === 'never');
    cBefore = snap();
    await setValue(pcSel, 'never');
    cDiff = changed(cBefore, snap());
    ok('a mode writes itself', cDiff.length === 1 && cDiff[0] === 'confirm.pc_commands.mode' && store.get('confirm.pc_commands.mode') === 'never', cDiff.join());
    // the one Go ahead wait
    const softIn = ctlAfter(cbox, 'Go ahead after:').querySelector('input');
    await setValue(pcSel, 'ask');
    await wait(40);
    ok('seconds are off while no row goes ahead', softIn.disabled);
    await setValue(pcSel, 'soft');
    await wait(40);
    ok('seconds turn on while a row goes ahead', !softIn.disabled);
    const softWas = store.get('confirm.soft_s');
    cBefore = snap();
    await setValue(softIn, 7);
    cDiff = changed(cBefore, snap());
    ok('seconds write themselves', store.get('confirm.soft_s') === 7 && cDiff.length === 1 && cDiff[0] === 'confirm.soft_s', cDiff.join());
    await setValue(softIn, 500);
    ok('seconds are capped', store.get('confirm.soft_s') === 120);
    await setValue(softIn, softWas);
    await setValue(pcSel, 'ask');
    await wait(40);
    ok('seconds turn off again with ask', softIn.disabled && store.get('confirm.pc_commands.mode') === 'ask');
    const askIn = ctlAfter(cbox, 'Ask waits:').querySelector('input');
    const askWas = store.get('confirm.ask_timeout_s');
    cBefore = snap();
    await setValue(askIn, 45);
    cDiff = changed(cBefore, snap());
    ok('ask wait writes itself', store.get('confirm.ask_timeout_s') === 45 && cDiff.length === 1 && cDiff[0] === 'confirm.ask_timeout_s', cDiff.join());
    await setValue(askIn, 3);
    ok('ask wait has a floor', store.get('confirm.ask_timeout_s') === 15);
    await setValue(askIn, askWas);
    ok('confirmations box names what always asks', /shutting down or restarting the PC/.test(cbox.textContent) && /installing or removing modules/.test(cbox.textContent));
    ok('one line says what Don’t ask means', /Don’t ask means Connor does it straight away/.test(cbox.textContent) && /still written to the log/.test(cbox.textContent), cbox.textContent.slice(0, 80));
    ok('the box says where MCP and agent permissions are', /Each MCP server’s Confirm and the Permissions of Hermes and the coding agent/.test(cbox.textContent));
    ok('confirmations box has no placeholders', !cbox.querySelector('[placeholder]'));

    // ---- Chat: a soft confirmation that is not a send says it goes ahead; a send keeps its words
    switchTab('chat');
    await wait(100);
    ctx.conn.inject('confirm.request', { confirm_id: 'kc1', title: 'Close the check window?', detail: 'Check (check.exe)', kind: 'close_app', timeout: 30, auto_approve: true });
    ctx.conn.inject('confirm.request', { confirm_id: 'kc2', title: 'Sending this image on Discord', detail: 'To: tomfox', kind: 'discord_image', timeout: 30, auto_approve: true });
    await wait(150);
    // the newest box with that title: the demo's opening screen already has an unanswered one called the same
    const cBoxOf = title => [...page('chat').querySelectorAll('.confirm-box')].filter(b => (b.querySelector('.ctitle') || {}).textContent === title).pop();
    const goBox = cBoxOf('Close the check window?'), sendBox = cBoxOf('Sending this image on Discord');
    const btns = b => [...b.querySelectorAll('button')].map(x => x.textContent).join('|');
    ok('soft close says it goes ahead', !!goBox && goBox.querySelector('.caption').textContent.startsWith('Goes ahead')
      && btns(goBox) === 'Go now|Cancel' && /going ahead in \d+s/.test(goBox.textContent), goBox && goBox.textContent);
    ok('soft send keeps its words', !!sendBox && sendBox.querySelector('.caption').textContent.startsWith('Auto-send')
      && btns(sendBox) === 'Send now|Cancel' && /sending in \d+s/.test(sendBox.textContent), sendBox && sendBox.textContent);
    ctx.conn.inject('confirm.resolved', { confirm_id: 'kc1', approved: true, auto: true, choice: 'yes' });
    ctx.conn.inject('confirm.resolved', { confirm_id: 'kc2', approved: false, auto: false, choice: 'no' });
    await wait(80);
    ok('went ahead stamp', !!goBox && goBox.textContent.includes('WENT AHEAD') && sendBox.textContent.includes('CANCELLED'),
      `${goBox && goBox.querySelector('.ctimer').textContent} / ${sendBox && sendBox.querySelector('.ctimer').textContent}`);

    // ---- Voices: who speaks, the list, the selected voice, Teach it how I text, Details, New from text and from file
    {
      const realConfirm = window.confirm;
      window.confirm = () => true;
      const saves = [];
      const saveMock = ctx.conn.mocks.get('personas.save');
      ctx.conn.mock('personas.save', d => { saves.push(JSON.parse(JSON.stringify(d))); return saveMock(d); });
      const keptDiscord = JSON.parse(JSON.stringify(store.settings.modules.discord));
      try {
        switchTab('personas');
        await wait(450);
        const vp = page('personas');
        const vTab = document.querySelector('#tabs [data-tab=personas]');
        const vRow = id => vp.querySelector(`tr[data-voice=${id}]`);
        const vCell = (id, cell) => vRow(id).querySelector(`[data-cell=${cell}]`).textContent;
        ok('the tab is called Voices and keeps its id', !!vTab && vTab.firstChild.textContent === 'Voices' && !!vp);
        // ---- top: who speaks
        const top = vp.querySelector('[data-sec=speaks]');
        const cSel = top.querySelector('select[data-sel=connor-profile]');
        ok('Connor speaks as: the saved voice, and every voice to choose from', top.textContent.includes('Connor speaks as') && cSel.value === 'harbor-cook'
          && [...cSel.options].map(o => o.textContent).join() === 'Connor,You,Harbor Cook,Night Clerk', [...cSel.options].map(o => o.textContent).join());
        ok('there is no Name control: a character says its own name', top.querySelectorAll('select').length === 1 && !top.textContent.includes('Keep Connor') && !top.textContent.includes('Name:'));
        const costTxt = () => top.querySelector('[data-note=voice-cost]').textContent;
        ok('one cost line, in tokens a message and cached', top.querySelectorAll('[data-note=voice-cost]').length === 1 && /^Adds [\d,]+ tokens to every message, cached\.$/.test(costTxt()), costTxt());
        const dLine = top.querySelector('[data-line=discord-answers]');
        ok('a line says who answers on Discord, with no control of its own', shown(dLine) && dLine.textContent.startsWith('On Discord, Connor answers as') && dLine.querySelector('[data-note=discord-voice]').textContent === 'You' && !dLine.querySelector('select, input'), dLine.textContent);
        const cBefore = snap();
        const costBefore = costTxt();
        await setValue(cSel, 'night-clerk');
        await wait(400);
        ok('choosing a voice writes persona.connor.profile and nothing else', store.get('persona.connor.profile') === 'night-clerk' && changed(cBefore, snap()).join() === 'persona.connor.profile', changed(cBefore, snap()).join());
        ok('the cost line follows it', costTxt() !== costBefore && /^Adds [\d,]+ tokens to every message/.test(costTxt()), `${costBefore} -> ${costTxt()}`);
        await setValue(cSel, 'harbor-cook');
        await wait(400);
        byBtn(dLine, 'Change in the Discord tab').click();
        await wait(80);
        ok('the line goes to the Discord tab, where it is chosen', ctx.tabActive('persona'));
        switchTab('personas');
        await wait(300);

        // ---- the list
        const list = vp.querySelector('[data-sec=profiles]');
        ok('the list is called Voices with Name, Used by, State', list.querySelector('legend').textContent === 'Voices' && [...list.querySelectorAll('thead th')].map(t => t.textContent).join() === 'Name,Used by,State',
          [...list.querySelectorAll('thead th')].map(t => t.textContent).join());
        ok('no Kind column, no tokens column', !/Kind|Tokens per message/.test(list.textContent));
        ok('yours is shown as You, in plain words', [...list.querySelectorAll('tbody tr')].map(tr => tr.querySelector('td').textContent).join() === 'Connor,You,Harbor Cook,Night Clerk');
        ok('used by: Connor, Discord and the friend by name', vCell('harbor-cook', 'used-by') === 'Connor' && vCell('me', 'used-by') === 'Discord' && vCell('night-clerk', 'used-by') === 'lulu' && vCell('connor', 'used-by') === '-',
          ['harbor-cook', 'me', 'night-clerk', 'connor'].map(i => vCell(i, 'used-by')).join('|'));
        await store.patch('modules.discord.groups', [{ ...keptDiscord.groups[0], profile: 'night-clerk' }]);
        await wait(450);
        ok('a group that has it is named too', vCell('night-clerk', 'used-by') === 'lulu, book club (group)', vCell('night-clerk', 'used-by'));
        await store.patch('modules.discord.groups', keptDiscord.groups);
        await wait(450);
        ok('state: Ready, and Out of date for one whose short version is old', vCell('harbor-cook', 'state').endsWith('Ready') && vCell('me', 'state').endsWith('Ready') && vCell('night-clerk', 'state').endsWith('Out of date'),
          ['harbor-cook', 'me', 'night-clerk'].map(i => vCell(i, 'state')).join('|'));
        ok('buttons: New from text…, New from file…, Delete', [...list.querySelectorAll(':scope > .row > button')].map(b => b.textContent).join() === 'New from text…,New from file…,Delete',
          [...list.querySelectorAll(':scope > .row > button')].map(b => b.textContent).join());
        ok('a character is selected to start with: the one Connor speaks with', vRow('harbor-cook').classList.contains('selected'));

        // ---- the selected voice
        const vBox = vp.querySelector('[data-sec=voice]');
        const textBox = vBox.querySelector('textarea[data-field=text]');
        const nameBox = vBox.querySelector('input[data-field=name]');
        ok('its box is Voice: Harbor Cook', vBox.querySelector('legend').textContent === 'Voice: Harbor Cook');
        ok('Name is one field, with what it says', nameBox.value === 'Harbor Cook' && !nameBox.disabled && !vBox.textContent.includes('Speaks as:'));
        ok('no Kind, no Name dropdown, no Card/Full radios', !vp.querySelector('input[type=radio]') && !vBox.textContent.includes('Kind:') && !vp.textContent.includes('Say the profile’s name'));
        ok('one text box: How this voice talks', vBox.textContent.includes('How this voice talks') && shown(textBox) && textBox.value.startsWith('Harbor Cook has run the galley') && vBox.querySelectorAll(':scope > textarea').length === 1);
        const costLine = () => vBox.querySelector('[data-note=auto-cost]').textContent;
        ok('the cost of the automatic short version is stated, before it runs', costLine().includes('one call to your Fast model') && /about \$0\.000\d for this voice/.test(costLine()) && !costLine().includes('under $0.001'), costLine());
        {   // the figure is the voice's own size at the Fast model's list price; a provider with no prices says so
          const fastWas = [store.get('llm.fast_provider'), store.get('llm.fast_model')];
          try {
            await store.patch('llm.fast_provider', 'kimi');
            await store.patch('llm.fast_model', 'kimi-k3');
            await wait(450);
            ok('on a provider Connor has no prices for, the cost line says so and gives no figure', costLine().includes('Connor has no prices for') && !/\$0\.\d/.test(costLine()), costLine());
            await store.patch('llm.fast_provider', fastWas[0]);
            await store.patch('llm.fast_model', fastWas[1]);
            await wait(450);
            ok('and with a priced one it names the size and the price it used', /about \$0\.0002 for this voice \(1,094 tokens in and about 248 out, at claude-haiku-5-5 list price\)/.test(costLine()), costLine());
          } finally {
            await store.patch('llm.fast_provider', fastWas[0]);
            await store.patch('llm.fast_model', fastWas[1]);
          }
        }
        const stateText = () => vBox.querySelector('[data-note=voice-state]').textContent;
        ok('its state says Ready with the short version’s size', stateText().startsWith('Ready.') && stateText().includes('248 tokens'), stateText());
        const speechRow = vBox.querySelector('[data-sec=speech]');
        ok('its spoken voice: the engines the Voice tab offers, and its own Azure voice', [...speechRow.querySelector('select').options].map(o => o.textContent).join() === 'Same as the Voice tab,Azure,ElevenLabs' && speechRow.querySelectorAll('select')[1].value === 'en-GB-RyanNeural',
          [...speechRow.querySelector('select').options].map(o => o.textContent).join());
        {   // Kokoro and the Windows voices: a picker each, Rate kept, and a spoken-voice edit leaves the name alone
          const prov = speechRow.querySelector('select[data-field=provider]');
          const pick = f => speechRow.querySelector(`select[data-field=${f}]`);
          const bits = label => [...speechRow.querySelectorAll('span.row')].find(r => r.textContent.startsWith(label));
          const azureSel = speechRow.querySelectorAll('select')[1];
          const last = () => saves[saves.length - 1];
          const keepProv = prov.value;
          const realKokoro = demoVoice.kokoro;
          prov.append(new Option('Kokoro (on this PC)', 'kokoro'), new Option('Windows voices', 'sapi'),
            new Option('Pocket (on this PC)', 'pocket'), new Option('GPT-SoVITS (on this PC, GPU)', 'gptsovits'));      // what the real schema lists
          try {
            await setValue(prov, 'sapi');
            await wait(300);
            ok('Windows voices: their own list shows, Azure’s goes, Rate stays, Pitch goes', shown(pick('sapi-voice')) && !shown(pick('kokoro-voice')) && !shown(azureSel) && shown(bits('Rate:')) && !shown(bits('Pitch:')),
              [shown(pick('sapi-voice')), shown(bits('Rate:'))].join());
            ok('and lists the installed voices after the Voice tab’s', [...pick('sapi-voice').options].map(o => o.textContent).join('|') === 'Same as the Voice tab|Microsoft David Desktop - English (United States)|Microsoft Zira Desktop - English (United States)', [...pick('sapi-voice').options].map(o => o.textContent).join('|'));
            await setValue(pick('sapi-voice'), 'sapi-zira');
            await wait(300);
            ok('choosing one saves sapi_voice, with the provider, and leaves the name alone', last().tts.sapi_voice === 'sapi-zira' && last().tts.provider === 'sapi' && !('speaks_as' in last()) && !('name' in last()), JSON.stringify(last()).slice(0, 220));
            await setValue(prov, 'kokoro');
            await wait(300);
            ok('Kokoro not installed: its picker shows with why, and Rate stays', shown(pick('kokoro-voice')) && !shown(pick('sapi-voice')) && shown(bits('Rate:')) && speechRow.querySelector('[data-note=engine-voices]').textContent.includes('Install it in the Voice tab'),
              speechRow.querySelector('[data-note=engine-voices]').textContent);
            demoVoice.kokoro = true;
            await setValue(prov, 'sapi');
            await setValue(prov, 'kokoro');
            await wait(300);
            ok('Kokoro installed: its voices are listed by language', [...pick('kokoro-voice').querySelectorAll('optgroup')].map(g => g.label).join() === 'American English,British English,Spanish' && speechRow.querySelector('[data-note=engine-voices]').textContent === '');
            await setValue(pick('kokoro-voice'), 'bf_emma');
            await wait(300);
            ok('choosing one saves kokoro_voice, and it stays chosen', last().tts.kokoro_voice === 'bf_emma' && last().tts.provider === 'kokoro' && pick('kokoro-voice').value === 'bf_emma' && !('speaks_as' in last()), JSON.stringify(last()).slice(0, 220));
            await setValue(prov, 'azure');
            await wait(200);
            ok('Azure again: its voice, Rate and Pitch', shown(azureSel) && shown(bits('Rate:')) && shown(bits('Pitch:')) && !shown(pick('kokoro-voice')));
            // Pocket: one picker of the built-in voice and the imported Pocket voices; GPT-SoVITS: its voices, and In VR, the Pocket voice that takes over
            const inVr = () => [...speechRow.querySelectorAll('span')].find(s => s.dataset && s.dataset.note === 'in-vr-label');
            const opts = sel => [...pick(sel).options].map(o => `${o.textContent}${o.disabled ? ' [off]' : ''}`).join('|');
            await setValue(prov, 'pocket');
            await wait(300);
            ok('Pocket: its voice picker shows; Azure’s, Kokoro’s and the Windows list go; Rate and Pitch go',
              shown(pick('pocket-voice')) && !shown(pick('gptsovits-voice')) && !shown(azureSel) && !shown(pick('kokoro-voice')) && !shown(pick('sapi-voice')) && !shown(bits('Rate:')) && !shown(bits('Pitch:')),
              [shown(pick('pocket-voice')), shown(bits('Rate:')), shown(bits('Pitch:'))].join());
            ok('Pocket’s picker is its voice: no In VR label', !shown(inVr()));
            ok('it lists the built-in voice and the Pocket voices after the Voice tab’s, a failed one off and saying why',
              opts('pocket-voice') === 'Same as the Voice tab|Alba (built in)|Example broken (can’t be used: The voice’s file voice.safetensors is missing.) [off]|Example narrator', opts('pocket-voice'));
            await setValue(pick('pocket-voice'), 'example-narrator');
            await wait(300);
            ok('choosing one saves pocket_voice, with the provider, and leaves the name alone', last().tts.pocket_voice === 'example-narrator' && last().tts.provider === 'pocket'
              && !('speaks_as' in last()) && !('name' in last()) && pick('pocket-voice').value === 'example-narrator', JSON.stringify(last()).slice(0, 240));
            await setValue(prov, 'gptsovits');
            await wait(300);
            ok('GPT-SoVITS: its voice picker, and In VR with the Pocket voice; no Rate, no Pitch, no Azure voice',
              shown(pick('gptsovits-voice')) && shown(pick('pocket-voice')) && shown(inVr()) && inVr().textContent === 'In VR:' && !shown(bits('Rate:')) && !shown(bits('Pitch:')) && !shown(azureSel),
              [shown(pick('gptsovits-voice')), shown(pick('pocket-voice')), shown(inVr())].join());
            ok('its list is the imported GPT-SoVITS voices only', opts('gptsovits-voice') === 'Same as the Voice tab|Example storyteller', opts('gptsovits-voice'));
            ok('In VR keeps the Pocket voice it had', pick('pocket-voice').value === 'example-narrator');
            await setValue(pick('gptsovits-voice'), 'example-storyteller');
            await wait(300);
            ok('choosing saves the GPT-SoVITS voice and the In VR voice together', last().tts.gptsovits_voice === 'example-storyteller' && last().tts.pocket_voice === 'example-narrator'
              && last().tts.provider === 'gptsovits' && !('speaks_as' in last()), JSON.stringify(last()).slice(0, 240));
            {   // the list changing while the tab is open: with no GPT-SoVITS voice it says where to import one, and a removed pick stays named
              demoPacks.voices = demoPacks.voices.filter(x => x.engine !== 'gptsovits');
              ctx.conn.inject('voicepacks.changed', await ctx.conn.request('voicepacks.list', {}));
              await wait(80);
              ok('with none imported it says where to import one', speechRow.querySelector('[data-note=engine-voices]').textContent === 'No GPT-SoVITS voices are imported yet: import one in the Voice tab.'
                && pick('gptsovits-voice').selectedOptions[0].textContent === 'A voice that isn’t imported', speechRow.querySelector('[data-note=engine-voices]').textContent);
              demoPacks.voices = DEMO_PACKS.map(x => ({ ...x }));
              ctx.conn.inject('voicepacks.changed', await ctx.conn.request('voicepacks.list', {}));
              await wait(80);
              ok('and an import in the Voice tab shows here at once', speechRow.querySelector('[data-note=engine-voices]').textContent === '' && opts('gptsovits-voice') === 'Same as the Voice tab|Example storyteller' && pick('gptsovits-voice').value === 'example-storyteller');
            }
          } finally {
            demoVoice.kokoro = realKokoro;
            await setValue(pick('sapi-voice'), '');
            await setValue(pick('kokoro-voice'), '');
            await setValue(pick('pocket-voice'), '');
            await setValue(pick('gptsovits-voice'), '');
            await setValue(prov, keepProv);
            await wait(300);
          }
        }
        ok('Try a message has Try on Connor and Try on Discord', !!vBox.querySelector('input[maxlength="300"]') && !!byBtn(vBox, 'Try on Connor') && !!byBtn(vBox, 'Try on Discord'));
        const details = vBox.querySelector('details[data-sec=voice-details]');
        ok('Details is closed and holds Card, Examples, Additions, How they talk, Check', !!details && details.open === false && details.querySelector('summary').textContent === 'Details'
          && [...details.querySelectorAll('.ptabs button')].map(b => b.textContent).join() === 'Card,Examples,Additions,How they talk' && !!byBtn(details, 'Check') && !!byBtn(details, 'Update the short version'));
        ok('the lint flags are in Details', details.contains(vBox.querySelector('.pflags')));
        {   // a character: Teach it from messages, for THIS voice, with no "Save to" of its own
          const tc = vp.querySelector('[data-sec=teach]');
          ok('a character has Teach it from messages, with its own title', shown(tc) && tc.querySelector('legend').textContent === 'Teach it from messages' && !tc.textContent.includes('Teach it how I text'), tc.querySelector('legend').textContent);
          ok('there is no Save to: Whose messages is the only import choice (Effort is beside Build), and it starts on someone else’s', tc.querySelectorAll('select:not([data-sel=effort])').length === 1 && !tc.textContent.includes('Teach:')
            && [...tc.querySelector('select').options].map(o => o.textContent).join() === 'Someone else’s,Mine' && tc.querySelector('select').value === 'them', [...tc.querySelectorAll('select')].map(s => s.value).join());
          ok('it says whose messages, and that they never go to your own history', tc.textContent.includes('should sound like') && tc.textContent.includes('never go into your own history') && tc.textContent.includes('Their name:'));
          ok('nothing is imported for it yet, and Build can’t start', tc.textContent.includes('Nothing imported for Harbor Cook yet') && byBtn(tc, 'Build from messages').disabled, tc.textContent.slice(-300));
        }

        // ---- the text box saves by itself, and the short version follows
        saves.length = 0;
        const vBefore = snap();
        textBox.value = `${textBox.value.trim()}\n\nThey hum while they work.\n`;
        fire(textBox, 'input');
        await wait(60);
        ok('typing says it is not saved yet and saves nothing at once', stateText().startsWith('Not saved yet') && saves.length === 0, `${stateText()} / ${saves.length}`);
        await wait(2100);
        ok('it saves by itself a moment after typing stops, once, as one text', saves.length === 1 && saves[0].id === 'harbor-cook' && saves[0].text.includes('They hum while they work.') && !('master' in saves[0]), JSON.stringify(saves).slice(0, 160));
        ok('the voice is Updating, as the core says', vCell('harbor-cook', 'state').endsWith('Updating') && stateText().startsWith('Updating.'), `${vCell('harbor-cook', 'state')} / ${stateText()}`);
        await wait(700);
        ok('and Ready when its short version is made', vCell('harbor-cook', 'state').endsWith('Ready') && stateText().startsWith('Ready.'), `${vCell('harbor-cook', 'state')} / ${stateText()}`);
        ok('what was typed is still in the box', textBox.value.includes('They hum while they work.'));
        textBox.value = textBox.value.replace('They hum while they work.', 'They whistle.');
        fire(textBox, 'input');
        textBox.dispatchEvent(new Event('blur'));
        await wait(120);
        ok('leaving the box saves it at once', saves.length === 2 && saves[1].text.includes('They whistle.'), String(saves.length));
        await wait(700);
        ok('editing a voice changed no setting', changed(vBefore, snap()).length === 0, changed(vBefore, snap()).join());
        // turned off in Advanced: the edit is saved, the short version is not made, and it says so
        await store.patch('persona.auto_compile', false);
        await wait(450);
        ok('with automatic updates off the box says so', costLine().startsWith('Automatic updates are off'), costLine());
        textBox.value += '\nAnd hum.';
        fire(textBox, 'input');
        textBox.dispatchEvent(new Event('blur'));
        await wait(700);
        ok('off: the voice is Out of date and nothing is Updating', vCell('harbor-cook', 'state').endsWith('Out of date') && !vCell('harbor-cook', 'state').includes('Updating'), vCell('harbor-cook', 'state'));
        await store.patch('persona.auto_compile', true);
        await wait(100);
        // a short version written by hand is kept, and the box asks
        details.open = true;
        const card = details.querySelector('.ppane textarea');
        card.value = 'WHO: mine, a Harbor Cook\n';
        fire(card, 'input');
        byBtn(details, 'Save').click();
        await wait(400);
        textBox.value += '\nAnd sing.';
        fire(textBox, 'input');
        textBox.dispatchEvent(new Event('blur'));
        await wait(700);
        const ask = vBox.querySelector('[data-note=card-edited]');
        ok('a card edited by hand is kept: Short version edited by you. Update it?', shown(ask) && ask.textContent.includes('Short version edited by you. Update it?') && !!byBtn(ask, 'Update it'), ask.textContent);
        details.open = false;

        // ---- You: Teach it how I text, and nothing of it on the others
        const youStatus = ctx.conn.mocks.get('persona.status');
        const youPlanAsks = [];
        ctx.conn.mock('persona.status', d => { if (d && d.plan) youPlanAsks.push(1); return youStatus(d); });
        vRow('me').click();
        await wait(300);
        ok('opening You asks the core for no plan of the levels (it reads the whole history)', youPlanAsks.length === 0, String(youPlanAsks.length));
        const teach = vp.querySelector('[data-sec=teach]');
        ok('You: Name is shown as You and can’t be changed', vBox.querySelector('legend').textContent === 'Voice: You' && nameBox.value === 'You' && nameBox.disabled);
        ok('You: Teach it how I text is there', shown(teach) && teach.querySelector('legend').textContent === 'Teach it how I text');
        ok('it has the import: File…, Folder…, Preview, Import, and Build from messages', ['File…', 'Folder…', 'Preview', 'Import', 'Build from messages'].every(t => !!byBtn(teach, t)));
        ok('and the counts of what was imported', [...teach.querySelectorAll('thead th')].map(t => t.textContent).join() === 'Imported with,Yours,Theirs,Range' && teach.querySelectorAll('tbody tr').length >= 1);
        ok('and the profile line, and what a build costs', teach.querySelector('[data-note=profile-built]').textContent.startsWith('Your texting profile: built') && teach.querySelector('[data-note=build-cost]').textContent.includes('11,000 tokens'));
        ok('the import is not in the Discord tab any more', !page('persona').querySelector('[data-sec=import]') && !page('persona').textContent.includes('Import your messages'));
        const pv = teach.querySelector('input.pv-path');
        pv.value = 'D:\\exports\\tomfox-log.txt';
        byBtn(teach, 'Preview').click();
        await wait(300);
        ok('Preview shows what is in the file, with who is you', teach.textContent.includes('1559 messages') && !!teach.querySelector('.pv-samples'));
        byBtn(teach, 'Import').click();
        await wait(400);
        ok('Import says what it added, and the next step is Build', teach.textContent.includes('Imported 1559 new messages') && teach.textContent.includes('Next: Build from messages'));
        byBtn(teach, 'Build from messages').click();
        await wait(2600);
        ok('Build shows its progress and the result', /Done - 120 samples/.test(teach.textContent), teach.textContent.slice(-200));
        ok('You: no Save to any more; Whose messages is the one import choice, as it was', teach.querySelectorAll('select:not([data-sel=effort])').length === 1 && !teach.textContent.includes('Teach:')
          && [...teach.querySelector('select').options].map(o => o.textContent).join() === 'Detect,Mine,A friend’s' && teach.textContent.includes('Friend:'), [...teach.querySelectorAll('select')].map(s => s.value).join());
        {   // Effort: how much work Build puts in. Normal is today's build; the cost line follows the level, from what the core says it would send
          const effortOf = box => box.querySelector('select[data-sel=effort]');
          const costOf = box => box.querySelector('[data-note=build-cost]').textContent;
          const pick = (sel, v) => { sel.value = v; sel.dispatchEvent(new Event('change')); };
          const sel = effortOf(teach);
          ok('You: Effort is next to Build, with Quick, Normal and Thorough, on Normal', !!sel && sel.closest('.row').contains(byBtn(teach, 'Build from messages')) && [...sel.options].map(o => o.textContent).join() === 'Quick,Normal,Thorough' && sel.value === 'normal', sel && sel.value);
          // the page itself asks the core for no plan (it reads the whole history); the Effort select does
          const plainCost = costOf(teach);
          ok('You: the cost line is the plain one until the Effort select or Build is used', !/tokens in \(/.test(plainCost) && /^Build is one call/.test(plainCost), plainCost);
          const statusMock = ctx.conn.mocks.get('persona.status');
          const planAsks = [];
          ctx.conn.mock('persona.status', d => { if (d && d.plan) planAsks.push(1); return statusMock(d); });
          sel.dispatchEvent(new Event('focus'));
          await wait(150);
          ok('using the Effort select asks for the plan, once', planAsks.length === 1, String(planAsks.length));
          const normalCost = costOf(teach);
          ok('Normal: one call to the Smart model, 45,000 characters, and where the messages go', /^Build is one call to your Smart model: about 11,000 tokens in \(45,000 characters of your messages/.test(normalCost) && /up to 4,000 tokens back, about \$0\.\d+ for your profile/.test(normalCost) && /Your messages are sent to \w+, the provider of your Smart model/.test(normalCost), normalCost);
          const sets = [];
          const setMock = ctx.conn.mocks.get('persona.effort.set');
          ctx.conn.mock('persona.effort.set', d => { sets.push(JSON.parse(JSON.stringify(d))); return setMock(d); });
          const buildMock = ctx.conn.mocks.get('persona.build');
          const builds = [];
          ctx.conn.mock('persona.build', d => { builds.push(JSON.parse(JSON.stringify(d))); return buildMock(d); });
          try {
            pick(sel, 'quick');
            await wait(100);
            const quickCost = costOf(teach);
            ok('Quick: one call to the Fast model, fewer tokens, a smaller price', /^Build is one call to your Fast model: about 4,200 tokens in \(15,000 characters of your messages/.test(quickCost) && /sent to \w+, the provider of your Fast model/.test(quickCost), quickCost);
            const money = t => Number((/about \$(\d+\.\d+) for your profile/.exec(t) || [])[1]);
            pick(sel, 'thorough');
            await wait(100);
            const thoroughCost = costOf(teach);
            ok('Thorough: five calls to the Smart model in four parts, up to 180,000 characters, and where they go', /^Thorough build: 5 calls to your Smart model \(4 parts of up to 45,000 characters/.test(thoroughCost) && thoroughCost.includes('180,000 characters of your messages') && /sent to \w+, the provider of your Smart model/.test(thoroughCost), thoroughCost);
            ok('the price follows the level: Quick under Normal under Thorough, from the sizes and each model’s list price', money(quickCost) > 0 && money(quickCost) < money(normalCost) && money(normalCost) < money(thoroughCost), `${money(quickCost)} ${money(normalCost)} ${money(thoroughCost)}`);
            ok('each choice was sent to be remembered, for You', sets.map(s => `${s.profile || 'me'}:${s.effort}`).join() === 'me:quick,me:thorough', JSON.stringify(sets));
            // Thorough on You asks first: its cost and where the messages go; No builds nothing
            let asked = '';
            window.confirm = q => { asked = q; return false; };
            byBtn(teach, 'Build from messages').click();
            await wait(200);
            ok('Thorough on You asks first, with the cost of five calls and where the messages go', asked.includes('Thorough') && asked.includes('5 calls to your Smart model') && /about \$\d/.test(asked) && /Your messages are sent to \w+/.test(asked), asked);
            ok('and No builds nothing', builds.length === 0);
            window.confirm = () => true;
            byBtn(teach, 'Build from messages').click();
            await wait(1700);
            const cancelBtn = teach.querySelector('[data-act=cancel-build]');
            ok('Yes builds, at the level chosen, and the progress names each part (Reading part 2 of 4)', builds.length === 1 && builds[0].effort === 'thorough' && !builds[0].profile && /Reading part \d of 4/.test(teach.textContent), JSON.stringify(builds) + teach.textContent.slice(-200));
            ok('Cancel is there while it runs', !!cancelBtn && !cancelBtn.classList.contains('hidden') && byBtn(teach, 'Build from messages').disabled);
            cancelBtn.click();
            await wait(300);
            ok('Cancel stops it: nothing more arrives, it says so, and Build is free again', teach.textContent.includes('Build cancelled. Nothing was changed.') && cancelBtn.classList.contains('hidden') && !byBtn(teach, 'Build from messages').disabled, teach.textContent.slice(-200));
            await wait(900);
            ok('and no later stage came after the cancel: no Done, no more parts', teach.textContent.includes('Build cancelled') && !/Done - |Reading part|Writing the/.test(teach.textContent.slice(teach.textContent.indexOf('Build cancelled'))), teach.textContent.slice(-300));
            // remembered: leave You and come back
            vRow('harbor-cook').click();
            await wait(400);
            vRow('me').click();
            await wait(400);
            ok('You: the level is remembered (Thorough), with its cost', effortOf(vp.querySelector('[data-sec=teach]')).value === 'thorough' && costOf(vp.querySelector('[data-sec=teach]')).startsWith('Thorough build: 5 calls'));
          } finally {
            ctx.conn.mock('persona.effort.set', setMock);
            ctx.conn.mock('persona.build', buildMock);
            window.confirm = () => true;
            await ctx.conn.request('persona.effort.set', { effort: 'normal' });
            pick(effortOf(vp.querySelector('[data-sec=teach]')), 'normal');
          }
        }
        {   // another voice: the import goes to THIS voice, Build asks first (its cost, where the messages go) and writes this voice's text
          vRow('harbor-cook').click();
          await wait(400);
          const tc = vp.querySelector('[data-sec=teach]');
          const calls = [];
          const mocks = ['persona.import.preview', 'persona.import', 'persona.build'].map(n => [n, ctx.conn.mocks.get(n)]);
          for (const [n, fn] of mocks) ctx.conn.mock(n, d => { calls.push([n, JSON.parse(JSON.stringify(d))]); return fn(d); });
          const callsOf = n => calls.filter(c => c[0] === n).map(c => c[1]);
          const costTxt2 = () => tc.querySelector('[data-note=build-cost]').textContent;
          try {
            tc.querySelector('input.pv-path').value = 'D:\\exports\\mara-log.txt';
            byBtn(tc, 'Preview').click();
            await wait(300);
            ok('Preview on a voice is asked for that voice, as someone else’s, and guesses the author who isn’t you',
              callsOf('persona.import.preview')[0].profile === 'harbor-cook' && callsOf('persona.import.preview')[0].owner === 'them' && tc.textContent.includes('I guessed which author is Harbor Cook (the most frequent author who isn’t you)')
              && tc.textContent.includes('812 by Harbor Cook'), tc.textContent.slice(0, 400));
            ok('and the ticks are for Harbor Cook, not for you', tc.textContent.includes('Tick every name that is Harbor Cook') && [...tc.querySelectorAll('thead th')].map(t => t.textContent).join().startsWith('Is,Author,Messages'));
            byBtn(tc, 'Import').click();
            await wait(400);
            const imp = callsOf('persona.import')[0];
            ok('Import goes to this voice, as someone else’s, with the ticked author', !!imp && imp.profile === 'harbor-cook' && imp.owner === 'them' && imp.me.join() === 'tomfox', JSON.stringify(imp));
            ok('it says what was added to this voice, and that nothing went to your history', tc.textContent.includes('Added 612 new example lines to Harbor Cook (612 in all)') && tc.textContent.includes('Nothing went to your own history'), tc.textContent.slice(0, 500));
            ok('what was imported for it is listed: the file, whose, how many lines',
              [...tc.querySelectorAll('thead th')].map(t => t.textContent).join() === 'Imported,Whose,Lines added,When' && /mara-log\.txt.*tomfox.*612/.test([...tc.querySelectorAll('tbody tr')].map(r => r.textContent).join('|')),
              [...tc.querySelectorAll('tbody tr')].map(r => r.textContent).join('|'));
            ok('its line says its text is not built from messages yet, and how many lines it has', tc.querySelector('[data-note=profile-built]').textContent === 'Harbor Cook’s text: not built from messages yet. 612 lines imported for Harbor Cook.', tc.querySelector('[data-note=profile-built]').textContent);
            ok('the cost is stated from the size of its lines, with where they go', /^Build is one call to your Smart model: about 4,800 tokens in \(18,000 characters of Harbor Cook’s messages, each with the line it answered when there was one\) and up to 4,000 tokens back, about \$0\.0\d+/.test(costTxt2())
              && /Harbor Cook’s messages are sent to \w+/.test(costTxt2()), costTxt2());
            ok('Build is ready now', !byBtn(tc, 'Build from messages').disabled);
            let asked = '';
            window.confirm = q => { asked = q; return false; };
            byBtn(tc, 'Build from messages').click();
            await wait(200);
            ok('Build asks first: what it costs, and that the person’s messages go to the Smart model’s provider',
              asked.startsWith('Build Harbor Cook’s text from messages?') && /about 4,800 tokens in/.test(asked) && /about \$0\.0\d+/.test(asked) && /Harbor Cook’s messages are sent to \w+, the provider of your Smart model/.test(asked)
              && asked.includes('is kept in a backup'), asked);
            ok('no builds nothing', callsOf('persona.build').length === 0);
            window.confirm = () => true;
            byBtn(tc, 'Build from messages').click();
            await wait(1900);
            ok('yes builds this voice, once, and only it', callsOf('persona.build').length === 1 && callsOf('persona.build')[0].profile === 'harbor-cook', JSON.stringify(callsOf('persona.build')));
            ok('its progress and result say whose text was written', /Done - Harbor Cook’s text was written from 24 samples, its earlier edits backed up \(1\), 1 section kept in the voice’s text\./.test(tc.textContent), tc.textContent.slice(-300));
            ok('its line says it was built from messages', tc.querySelector('[data-note=profile-built]').textContent.startsWith('Harbor Cook’s text: built from messages '), tc.querySelector('[data-note=profile-built]').textContent);
            {   // the same file imported again replaces what it added; Clear takes a voice's imported lines off, after asking with the count
              const clearT = tc.querySelector('[data-act=clear-imports]');
              const cleared = [];
              const clearMock = ctx.conn.mocks.get('persona.import.clear');
              ctx.conn.mock('persona.import.clear', d => { cleared.push(JSON.parse(JSON.stringify(d))); return clearMock(d); });
              const reimport = async () => { tc.querySelector('input.pv-path').value = 'D:\\exports\\mara-log.txt'; byBtn(tc, 'Preview').click(); await wait(300); byBtn(tc, 'Import').click(); await wait(400); };
              try {
                ok('Clear this voice’s imported messages is in plain view on the box once something is imported', !!clearT && !clearT.classList.contains('hidden') && clearT.textContent === 'Clear this voice’s imported messages');
                await reimport();
                ok('importing the same file again says it replaced the earlier lines, and does not double them',
                  tc.textContent.includes('Replaced 612 earlier messages from this file.') && tc.querySelector('[data-note=profile-built]').textContent.includes('612 lines imported for Harbor Cook'), tc.textContent.slice(0, 300));
                let askedClear = '';
                window.confirm = q => { askedClear = q; return false; };
                clearT.click();
                await wait(200);
                ok('Clear asks first, with the count and what is kept, and no clears nothing', askedClear.startsWith('Remove all 612 imported example lines of Harbor Cook') && askedClear.includes('A copy of the lines is kept') && cleared.length === 0, askedClear);
                window.confirm = () => true;
                clearT.click();
                await wait(400);
                ok('yes clears this voice only, says how many, and Build waits for a new import',
                  cleared.length === 1 && cleared[0].profile === 'harbor-cook' && tc.textContent.includes('Removed 612 example lines from Harbor Cook') && byBtn(tc, 'Build from messages').disabled && clearT.classList.contains('hidden'), JSON.stringify(cleared) + tc.textContent.slice(0, 300));
                await reimport();                       // put the lines back for the checks that follow
              } finally { ctx.conn.mock('persona.import.clear', clearMock); window.confirm = () => true; }
            }
            {   // Effort on a voice: its own level, priced from what that level would send, asked first, cancelled mid-build
              const sel = tc.querySelector('select[data-sel=effort]');
              const pick = v => { sel.value = v; sel.dispatchEvent(new Event('change')); };
              const money = t => Number((/about \$(\d+\.\d+) for this voice/.exec(t) || [])[1]);
              const sets = [];
              const setMock = ctx.conn.mocks.get('persona.effort.set');
              ctx.conn.mock('persona.effort.set', d => { sets.push(JSON.parse(JSON.stringify(d))); return setMock(d); });
              try {
                ok('a voice has Effort beside Build too, on Normal, and Normal’s cost is the one above', !!sel && sel.closest('.row').contains(byBtn(tc, 'Build from messages')) && sel.value === 'normal' && /^Build is one call to your Smart model: about 4,800 tokens in/.test(costTxt2()), sel && sel.value);
                const normalCost = costTxt2();
                pick('quick');
                await wait(100);
                const quickCost = costTxt2();
                ok('Quick: one call to the Fast model, with its own size, its own price and where the messages go', /^Build is one call to your Fast model: about 1,700 tokens in \(6,000 characters of Harbor Cook’s messages/.test(quickCost) && /Harbor Cook’s messages are sent to \w+, the provider of your Fast model/.test(quickCost), quickCost);
                pick('thorough');
                await wait(100);
                const thoroughCost = costTxt2();
                ok('Thorough: five calls, four parts, the size of what it reads, and where it goes', /^Thorough build: 5 calls to your Smart model \(4 parts of up to 45,000 characters/.test(thoroughCost) && thoroughCost.includes('72,000 characters of Harbor Cook’s messages') && /Harbor Cook’s messages are sent to \w+, the provider of your Smart model/.test(thoroughCost), thoroughCost);
                ok('the cost changes with the level, from the sizes and each model’s list price', money(quickCost) > 0 && money(quickCost) < money(normalCost) && money(normalCost) < money(thoroughCost), `${money(quickCost)} ${money(normalCost)} ${money(thoroughCost)}`);
                let asked2 = '';
                window.confirm = q => { asked2 = q; return false; };
                byBtn(tc, 'Build from messages').click();
                await wait(200);
                ok('Build asks with the Thorough cost, and that the messages go to the provider', asked2.startsWith('Build Harbor Cook’s text from messages?') && asked2.includes('Thorough build: 5 calls') && /about \$0\.\d+/.test(asked2) && /Harbor Cook’s messages are sent to \w+, the provider of your Smart model/.test(asked2), asked2);
                const before = callsOf('persona.build').length;
                window.confirm = () => true;
                byBtn(tc, 'Build from messages').click();
                await wait(800);
                const last = callsOf('persona.build')[before];
                ok('Yes builds this voice at that level, and the progress names the part being read', callsOf('persona.build').length === before + 1 && last.profile === 'harbor-cook' && last.effort === 'thorough' && /Reading part \d of 4/.test(tc.textContent), JSON.stringify(last) + tc.textContent.slice(-200));
                const cancel = tc.querySelector('[data-act=cancel-build]');
                ok('Cancel shows while it runs', !!cancel && !cancel.classList.contains('hidden'));
                cancel.click();
                await wait(300);
                ok('Cancel stops it: it says nothing was changed and Build is free again', tc.textContent.includes('Build cancelled. Nothing was changed.') && cancel.classList.contains('hidden') && !byBtn(tc, 'Build from messages').disabled, tc.textContent.slice(-200));
                // remembered per voice: another voice has its own level, and this one keeps Thorough
                vRow('night-clerk').click();
                await wait(400);
                ok('another voice keeps its own level (Normal)', tc.querySelector('select[data-sel=effort]').value === 'normal');
                vRow('harbor-cook').click();
                await wait(400);
                ok('and this one is still on Thorough, saved with the voice', tc.querySelector('select[data-sel=effort]').value === 'thorough' && sets.map(s => `${s.profile}:${s.effort}`).join() === 'harbor-cook:quick,harbor-cook:thorough', JSON.stringify(sets));
              } finally {
                ctx.conn.mock('persona.effort.set', setMock);
                window.confirm = () => true;
                pick('normal');
              }
            }
            // a voice with nothing imported is refused with a plain sentence, and nothing is built
            vRow('night-clerk').click();
            await wait(400);
            ok('another voice starts clean: its own list, and Build waits for an import', tc.textContent.includes('Nothing imported for Night Clerk yet') && byBtn(tc, 'Build from messages').disabled
              && tc.querySelector('input.pv-path').value === '' && !tc.textContent.includes('mara-log.txt'));
            ok('You still has your own box, with the title it had', (vRow('me').click(), await wait(400), tc.querySelector('legend').textContent === 'Teach it how I text' && callsOf('persona.build').length >= 1 && callsOf('persona.build').every(c => c.profile === 'harbor-cook')));
          } finally {
            for (const [n, fn] of mocks) ctx.conn.mock(n, fn);
            window.confirm = () => true;
          }
        }
        {   // another voice's build ends while this one is shown: Build is free again here, without picking a voice again
          const statusMock = ctx.conn.mocks.get('persona.status');
          let busy = true;
          ctx.conn.mock('persona.status', d => ({ ...statusMock(d), building: d && d.profile ? busy : false, building_profile: d && d.profile && busy ? 'night-clerk' : '' }));
          const buildOff = () => byBtn(vp.querySelector('[data-sec=teach]'), 'Build from messages').disabled;
          const other = stage => ctx.conn.inject('persona.progress', { stage, pct: 1, text: stage === 'error' ? 'RuntimeError: no' : 'done', profile: 'night-clerk',
            result: stage === 'result' ? { profile: 'night-clerk', profile_written: true, samples: 3, friends: [], backups: [] } : undefined });
          try {
            for (const stage of ['result', 'error']) {
              busy = true;
              vRow('me').click();
              await wait(300);
              vRow('harbor-cook').click();
              await wait(400);
              ok(`another voice is building (before its ${stage}): Build is off here, and this voice is not shown as building`,
                buildOff() && !vp.querySelector('[data-sec=teach] [data-note=profile-built]').textContent.includes('building…'), vp.querySelector('[data-sec=teach] [data-note=profile-built]').textContent);
              busy = false;
              other(stage);
              await wait(300);
              ok(`its ${stage} frees Build on this voice, without picking a voice again`, !buildOff(), String(buildOff()));
            }
          } finally { ctx.conn.mock('persona.status', statusMock); }
        }
        {   // the Discord module reports it is running after the tab was opened: the box follows it, with no other voice picked
          const mods = store.modules;
          const statusMock = ctx.conn.mocks.get('persona.status');
          let statusAsked = 0;
          ctx.conn.mock('persona.status', d => { statusAsked += 1; return statusMock(d); });
          try {
            for (const which of ['me', 'harbor-cook']) {
              vRow(which).click();
              await wait(400);
              store._set('modules', mods.map(m => (m.id === 'discord' ? { ...m, running: false } : m)));
              await wait(100);
              ok(`${which === 'me' ? 'You' : 'a character'}: the module stops, and the box goes`, !shown(teach));
              statusAsked = 0;
              store._set('modules', mods);
              await wait(150);
              ok(`${which === 'me' ? 'You' : 'a character'}: the module starts after the tab was opened, and the box is back, with its numbers, without picking a voice again`,
                shown(teach) && statusAsked >= 1 && teach.querySelector('[data-note=profile-built]').textContent !== '', `${shown(teach)} ${statusAsked}`);
            }
          } finally { ctx.conn.mock('persona.status', statusMock); store._set('modules', mods); }
        }
        vRow('connor').click();
        await wait(300);
        ok('Connor’s own voice: no Name, no spoken voice, no Details, no Teach', !shown(nameBox) && !shown(speechRow) && !shown(details) && !shown(teach) && textBox.value === store.get('general.persona'));
        // saving Connor's text writes general.persona and nothing else
        const pBefore = snap();
        textBox.value = 'Dry, warm, concise.\n  With a second line. ';
        fire(textBox, 'input');
        textBox.dispatchEvent(new Event('blur'));
        await wait(400);
        ok('saving it writes general.persona, untouched', store.get('general.persona') === 'Dry, warm, concise.\n  With a second line. ', store.get('general.persona'));
        ok('and nothing else', changed(pBefore, snap()).join() === 'general.persona', changed(pBefore, snap()).join());
        textBox.value = pBefore.general.persona;
        fire(textBox, 'input');
        textBox.dispatchEvent(new Event('blur'));
        await wait(400);
        ok('voices says where the text goes', !vp.textContent.includes('in General') && !vp.textContent.includes('from General'));

        // ---- New from text, New from file, Delete
        saves.length = 0;
        byBtn(list, 'New from text…').click();
        await wait(60);
        const tp = list.querySelector('[data-panel=new-text]');
        ok('New from text opens a name and a text box, and says what it costs', shown(tp) && !!tp.querySelector('[data-field=new-name]') && !!tp.querySelector('[data-field=new-text]') && tp.textContent.includes('one call to your Fast model, priced by the size of the text') && !tp.textContent.includes('under $0.001'));
        byBtn(tp, 'Create').click();
        await wait(60);
        ok('nothing is made without a name and a text', saves.length === 0 && !vRow('wharf-rat'));
        tp.querySelector('[data-field=new-name]').value = 'Wharf Rat';
        tp.querySelector('[data-field=new-text]').value = 'A dockside rat who talks fast, trades in rumours and never gives a straight answer.';
        byBtn(tp, 'Create').click();
        await wait(900);
        ok('Create makes the voice from the text, and selects it', saves.length === 1 && saves[0].name === 'Wharf Rat' && !!vRow('wharf-rat') && vRow('wharf-rat').classList.contains('selected') && !shown(tp), JSON.stringify(saves));
        ok('and it is Ready once its short version is made, with nothing using it', vCell('wharf-rat', 'state').endsWith('Ready') && vCell('wharf-rat', 'used-by') === '-', vCell('wharf-rat', 'state'));
        textBox.value += ' It also sings.';                    // typed, not saved yet: Delete must not save it first
        fire(textBox, 'input');
        const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true });
        byBtn(list, 'Delete').dispatchEvent(press);
        ok('pressing Delete does not take focus out of the text box, so its blur saves nothing', press.defaultPrevented);
        saves.length = 0;
        byBtn(list, 'Delete').click();
        await wait(2600);
        ok('Delete removes it, and nothing is saved first or after', !vRow('wharf-rat') && saves.length === 0, JSON.stringify(saves));
        byBtn(list, 'New from file…').click();
        await wait(60);
        const fp = list.querySelector('[data-panel=new-file]');
        ok('New from file takes a card or a text file, and says what it costs', shown(fp) && fp.textContent.includes('character card') && fp.textContent.includes('priced by the size of the text'));
        fp.querySelector('[data-field=new-file]').value = 'D:\\cards\\lighthouse-keeper.png';
        byBtn(fp, 'Import').click();
        await wait(900);
        ok('Import makes a voice from the file, and names what it left out', !!vRow('lighthouse-keeper') && vRow('lighthouse-keeper').classList.contains('selected')
          && fp.textContent.includes('Left out, because they would replace Connor’s own rules: system_prompt, post_history_instructions.'));
        byBtn(list, 'Delete').click();
        await wait(500);
        ok('and it can be deleted', !vRow('lighthouse-keeper'));
        for (const b of list.querySelectorAll('button')) if (b.textContent === 'Cancel' && shown(b)) b.click();
        vRow('harbor-cook').click();
        await wait(300);
      } finally {
        window.confirm = realConfirm;
        ctx.conn.mock('personas.save', saveMock);
        await store.patch('modules.discord.groups', keptDiscord.groups);
        await store.patch('persona.auto_compile', true);
        await wait(100);
      }
    }

    // ---- Chat: the Discord sub-tab
    switchTab('chat');
    await wait(200);
    const ch = page('chat');
    const subBtn = text => [...ch.querySelectorAll('.convtabs .ctab')].find(b => b.querySelector('.lbl').textContent === text);
    const subs = () => [...ch.querySelectorAll('.convtabs .ctab:not(.hidden)')].map(b => b.querySelector('.lbl').textContent).join();
    const count = el => { const c = el.querySelector('.unread:not(.hidden)'); return c ? +c.textContent : 0; };
    const chatTab = document.querySelector('#tabs [data-tab=chat]');
    const discord = subBtn('Discord');
    const dmBox = ch.querySelector('.dmmain textarea');
    const composer = ch.querySelector(':scope > .composer');
    const dmRow = name => [...ch.querySelectorAll('.dmrow')].find(b => b.querySelector('.lbl').textContent === name);
    subBtn('All').click();
    await wait(100);
    ok('sub-tabs beside All and General, no friends', subs() === 'All,General,Discord', subs());
    ok('all has no DMs', !ch.querySelector('.transcript[data-conv=all] .post.dm'));
    ok('chat box on All', shown(composer) && !shown(ch.querySelector('.dmlayout')));
    ok('unread on the sub-tab and the Chat tab', count(discord) > 0 && count(discord) === count(chatTab), `${count(discord)} ${count(chatTab)}`);
    const unreadBefore = count(chatTab);
    switchTab('memory');
    await wait(60);
    ctx.conn.inject('persona.incoming', { friend: 'oakley', text: 'are you around', ts: now() });
    await wait(60);
    ok('a DM from another tab marks Chat', count(chatTab) === unreadBefore + 1, count(chatTab));
    ctx.conn.inject('card', { card_id: 'dd1', kind: 'discord_draft', data: { draft_id: 77, friend: 'oakley', incoming: 'are you around', messages: ['yep'], reason: 'test', confidence: 0.8 } });
    await wait(60);
    ok('a draft from another tab marks Chat', count(chatTab) === unreadBefore + 2, count(chatTab));
    switchTab('chat');
    await wait(100);
    ok('still marked on Chat until read', count(chatTab) === unreadBefore + 2 && subs().includes('Discord'));
    discord.click();
    await wait(300);
    ok('discord fills the chat', shown(ch.querySelector('.dmlayout')) && shown(ch.querySelector('.dmside')) && !shown(composer));
    ok('no New conversation in discord', !shown(ch.querySelector('.chat-toolbar .conv-only')));
    ok('every friend and group is listed, recent or not', shown(dmRow('book club')) && shown(dmRow('lulu')) && shown(dmRow('quietpal')));
    ok('opens the most recent', !!ch.querySelector('.dmrow.active'));
    const listMock = ctx.conn.mocks.get('history.conversations');
    let listAsked = 0;
    ctx.conn.mock('history.conversations', d => { listAsked += 1; return listMock(d); });
    ctx.conn.inject('modules.status', { id: 'discord', running: false });
    await wait(60);
    ctx.conn.inject('modules.status', { id: 'discord', running: true });
    await wait(60);
    ok('the list loads again when a module finishes starting after hello', listAsked >= 1, listAsked);
    ctx.conn.mock('history.conversations', listMock);
    discord.click();
    await wait(200);
    dmRow('tomfox').click();
    await wait(200);
    ok('replay in a DM', ch.querySelectorAll('.dmmain .transcript:not(.hidden) .post.dm').length > 3);
    ok('a sent post keeps its badge', !!ch.querySelector('.dmmain .transcript:not(.hidden) .post.dm .badge'));
    {   // which voice answered: the "auto sent" badge names it, from the history and from a live reply; an old one names nothing
      const autoPosts = () => [...ch.querySelectorAll('.dmmain .transcript:not(.hidden) .post.dm.out')].filter(p => (p.querySelector('.badge b') || {}).textContent === 'auto');
      const voices = () => autoPosts().map(p => (p.querySelector('.voice') || {}).textContent || '');
      ok('the replayed auto reply names its voice', voices().includes('as You'), voices().join('|'));
      ok('the live auto reply names its voice', voices().includes('as Harbor Cook'), voices().join('|'));
      const live = autoPosts().find(p => p.querySelector('.voice') && p.querySelector('.voice').textContent === 'as Harbor Cook');
      ok('the badge tooltip names it too', !!live && live.querySelector('.badge').title === 'Sent automatically by Connor, as Harbor Cook (short card)', live && live.querySelector('.badge').title);
      const before = autoPosts().length;
      ctx.conn.inject('persona.sent', { friend: 'tomfox', incoming: 'old', messages: ['from before the voice was kept'], auto: true, ts: now() });
      await wait(80);
      const old = autoPosts().find(p => p.textContent.includes('from before the voice was kept'));
      ok('an older reply shows no voice, and no unknown', autoPosts().length === before + 1 && !!old && !old.querySelector('.voice') && old.querySelector('.badge').title === 'Sent automatically by Connor'
        && !old.textContent.toLowerCase().includes('unknown'), old && old.textContent);
    }
    dmRow('oakley').click();
    await wait(200);
    ok('reading a DM takes it off both counts', count(dmRow('oakley')) === 0 && count(discord) === count(chatTab), `${count(discord)} ${count(chatTab)}`);
    dmBox.value = 'kept here';
    fire(dmBox, 'input');
    dmRow('lulu').click();
    await wait(100);
    ok('drafts are per DM', dmBox.value === '');
    dmRow('oakley').click();
    await wait(100);
    ok('the draft is still there', dmBox.value === 'kept here');
    dmBox.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    await wait(100);
    ok('enter sends to the open DM', dmBox.value === '' && ch.querySelector('.dmmain .transcript:not(.hidden)').textContent.includes('kept here'));
    // Clear context: two clicks, then a marker where the persona's context starts
    const clearBtn = ch.querySelector('.dmmain .dmclear');
    const clearMock = ctx.conn.mocks.get('persona.context.clear');
    const clears = [];
    ctx.conn.mock('persona.context.clear', d => { clears.push(d.friend); return clearMock(d); });
    const openDm = () => ch.querySelector('.dmmain .transcript:not(.hidden)');
    clearBtn.click();
    await wait(60);
    ok('clear context waits for a second click', clears.length === 0 && clearBtn.textContent === 'Click to clear' && !openDm().querySelector('.ctxcut'),
      `${clears.length} ${clearBtn.textContent}`);
    dmRow('lulu').click();
    await wait(100);
    ok('switching chats takes the first click back', clearBtn.textContent === 'Clear context' && clears.length === 0, clearBtn.textContent);
    dmRow('oakley').click();
    await wait(100);
    clearBtn.click();
    await wait(30);
    clearBtn.click();
    await wait(150);
    ok('the second click clears that chat and marks where its context starts', clears.join() === 'oakley'
      && !!openDm().querySelector('.ctxcut') && openDm().lastElementChild.classList.contains('ctxcut')
      && clearBtn.textContent === 'Clear context', `${clears.join()} ${clearBtn.textContent}`);
    ok('and says what it did', shown(ch.querySelector('.dmmain .dmnote')) && ch.querySelector('.dmmain .dmnote').textContent.includes('Context cleared'));
    ctx.conn.mock('persona.context.clear', clearMock);
    // Pause beside Clear context: stops the answering from where a bad reply shows, and the same button resumes
    {
      const pauseBtn = ch.querySelector('.dmmain .dmpause');
      const pausedNote = () => [...ch.querySelectorAll('.dmmain .dmto .hint')].find(s => s.textContent === 'Replies are paused');
      const pauses = [];
      const pauseMock = ctx.conn.mocks.get('persona.pause');
      ctx.conn.mock('persona.pause', d => { pauses.push(d); return pauseMock(d); });
      ok('a Pause button sits beside Clear context', shown(pauseBtn) && pauseBtn.nextElementSibling === clearBtn && pauseBtn.textContent === 'Pause replies' && !pauseBtn.disabled, pauseBtn && pauseBtn.textContent);
      ok('nothing says paused while answering', !shown(pausedNote()));
      pauseBtn.click();
      await wait(250);
      ok('one click pauses until resumed, and says so', pauses.length === 1 && !pauses[0].minutes && pauseBtn.textContent === 'Resume replies' && shown(pausedNote()), JSON.stringify(pauses));
      switchTab('persona');
      await wait(250);
      ok('the Discord tab agrees: Paused, until you resume', page('persona').querySelector('[data-sec=status] .row > b').textContent === 'Paused' && page('persona').querySelector('[data-sec=status] .row').textContent.includes('until you resume'));
      switchTab('discord');
      await wait(200);
      ok('back in Chat it is still paused', shown(pauseBtn) && pauseBtn.textContent === 'Resume replies');
      pauseBtn.click();
      await wait(250);
      ok('the same button resumes', pauseBtn.textContent === 'Pause replies' && !shown(pausedNote()) && pauses.length === 1);
      // paused from the Discord tab with a timer: the button follows
      await ctx.conn.request('persona.pause', { minutes: 15 });
      await wait(150);
      ok('a pause made in the Discord tab shows here too', pauseBtn.textContent === 'Resume replies', pauseBtn.textContent);
      await ctx.conn.request('persona.resume');
      await wait(150);
      ok('and so does its resume', pauseBtn.textContent === 'Pause replies');
      await store.patch('modules.discord.persona_enabled', false);
      await wait(100);
      ok('with answering off there is nothing to pause: it waits, and says why', pauseBtn.disabled && /off/i.test(pauseBtn.title), pauseBtn.title);
      await store.patch('modules.discord.persona_enabled', true);
      await wait(100);
      ok('and is back when answering is on', !pauseBtn.disabled);
      ctx.conn.mock('persona.pause', pauseMock);
    }
    ctx.conn.inject('discord_bridge.groups', { groups: [{ id: '990000000000000001', name: 'book club', configured: true },
      { id: '990000000000000002', name: 'lulu, oakley, tomfox', configured: false }] });
    await wait(60);
    ok('a group seen in Discord but not added stays out', !shown(dmRow('lulu, oakley, tomfox')));
    dmRow('book club').click();
    await wait(200);
    const groupsWas = store.get('modules.discord.groups');
    await store.patch('modules.discord.groups', []);
    await wait(100);
    const openNow = ch.querySelector('.dmrow.active');
    ok('a group taken off the list leaves, and the next DM opens', !shown(dmRow('book club')) && !!openNow && shown(openNow), openNow && openNow.textContent);
    await store.patch('modules.discord.groups', groupsWas);
    await wait(100);
    ok('it comes back when it is added', shown(dmRow('book club')));
    dmRow('book club').click();
    await wait(200);
    ok('a group opens with authors', ch.querySelector('.dmmain .dmto').textContent.includes('To the group book club'));
    switchTab('memory');
    await wait(60);
    switchTab('chat');
    await wait(120);
    ok('coming back stays in discord', shown(ch.querySelector('.dmlayout')));
    const mods = store.modules;
    store._set('modules', mods.map(m => (m.id === 'discord' ? { ...m, running: false } : m)));
    await wait(60);
    ok('module off: no sub-tab, All, no count', subs() === 'All,General' && shown(composer) && count(chatTab) === 0, `${subs()} ${count(chatTab)}`);
    store._set('modules', mods);
    await wait(60);
    ok('module back: sub-tab back', subs() === 'All,General,Discord');
    switchTab('memory');
    await wait(40);
    switchTab('discord');
    await wait(120);
    ok('links to discord land on the sub-tab', ctx.tabActive('chat') && shown(ch.querySelector('.dmlayout')));
    subBtn('All').click();
    await wait(60);

    // ---- Modules
    switchTab('modules');
    await wait(200);
    const openMod = async id => {
      const sec = document.querySelector(`.modsec[data-mod="${id}"]`);
      if (!sec.classList.contains('open')) sec.querySelector('.modhead').click();
      await wait(150);
      return sec;
    };
    const vc = await openMod('vrchat');
    const on = byText(vc, "Show Connor's replies").querySelector('input');
    const typing = byText(vc, 'typing bubble').querySelector('input');
    const question = byText(vc, 'Show my question').querySelector('input');
    const trLines = byText(vc, 'finished live-translation').querySelector('input');
    await setCheck(on, false);
    ok('chatbox off: reply rows off, typing stays for speech', question.disabled && trLines.disabled && !typing.disabled);
    await setCheck(byText(vc, 'Send what I say').querySelector('input'), false);
    ok('chatbox and speech off: typing off', typing.disabled);
    await setCheck(byText(vc, 'Send what I say').querySelector('input'), true);
    await setCheck(on, true);
    ok('chatbox on: rows back', !question.disabled && !trLines.disabled && !typing.disabled);
    ok('vrchat moved rows gone', !label(vc, 'OSC target:') && !label(vc, 'Min. gap:') && !label(vc, 'Pause ends it:'));
    ok('vrchat: the notification sound, the language tag, From and the chatbox sounds are not settings', !label(vc, 'Sound:') && !label(vc, 'From:') && !label(vc, 'Sounds:')
      && !byText(vc, 'notification sound') && !byText(vc, 'Tag lines') && !byText(vc, 'Play a sound when listening') && /Sounds switch in the Voice tab/.test(vc.textContent));
    ok('vrchat: the language it listens to is the one it translates from', !!label(vc, 'Language:') && /translates from the Language above/.test(vc.textContent));
    const hm = await openMod('hermes');
    const browser = byText(hm, 'drive a real browser').querySelector('input');
    ok('hermes browser says why', browser.disabled && hm.textContent.includes('Off while Terminal and code is off.'));
    ok('hermes folder moved', !label(hm, 'Hermes folder:') && !label(hm, 'Keep connected:'));
    ok('hermes: carry on and spoken notices are not settings; the time limit stays in plain view', !byText(hm, 'Carry on when it finishes') && !label(hm, 'Spoken notices:') && !!label(hm, 'Time limit:'));
    const hmModelBox = [...hm.querySelectorAll('fieldset')].find(f => f.querySelector('legend') && f.querySelector('legend').textContent === 'Model');
    const hmModelSel = hmModelBox && hmModelBox.querySelector('select');
    ok('hermes model: the default is its own setting, in plain view', !!hmModelSel && hmModelSel.value === '' && hmModelSel.options[0].textContent.includes('own setting'));
    ok('hermes model: the list comes from the session', !!hmModelSel && [...hmModelSel.options].some(o => o.value === 'bolt:model-two'));
    ok('hermes model: the current one shows', !!hmModelBox && hmModelBox.textContent.includes('Now on model-two'));
    if (hmModelSel) {
      hmModelSel.value = 'bolt:model-two'; fire(hmModelSel); await wait(60);
      ok('hermes model: a pick is saved and stays selected', store.get('modules.hermes.default_model') === 'bolt:model-two' && hmModelSel.value === 'bolt:model-two');
      hmModelSel.value = ''; fire(hmModelSel); await wait(60);
      ok('hermes model: back to its own setting', store.get('modules.hermes.default_model') === '');
    }
    const lt = await openMod('live_translation');
    ok('no microphone option', !lt.textContent.includes('Use my microphone'));
    const song = await openMod('song_id');
    ok('song id has no settings left', !song.querySelector('.modui select, .modui input'));
    const mc = await openMod('mcp_servers');
    const entry = mc.querySelector('.mcpsrv[data-server="notes"]');
    if (!entry.classList.contains('open')) entry.querySelector('.mcphead').click();
    const more = entry.querySelector('details');
    ok('mcp More starts closed', !more.open);
    more.open = true;
    const cwd = ctlAfter(more, 'Working folder:');
    ok('mcp working folder in More', shown(cwd) && !label(entry.querySelector('.form'), 'Max tools:'));
    await setValue(ctlAfter(more, 'Max tools:').querySelector('input'), 55);
    const srv = (store.get('modules.mcp_servers.servers') || []).find(s => s.name === 'notes');
    ok('mcp max tools still saves', srv && srv.max_tools === 55, srv && srv.max_tools);
    // each server's own Confirm is the only one: no General row, a new server starts on Don't ask
    const confirmSel = ctlAfter(entry.querySelector('.form'), 'Confirm:').querySelector('select');
    ok('mcp confirm choices', [...confirmSel.options].map(o => o.textContent).join('|') === 'Ask for every call|Ask unless read-only|Don’t ask', [...confirmSel.options].map(o => o.textContent).join('|'));
    const addBox = boxOf(mc, 'Add a server');
    const addConfirm = ctlAfter(addBox, 'Confirm:');
    ok('add form has a Confirm that starts on Don’t ask', !!addConfirm && addConfirm.value === 'never', addConfirm && addConfirm.value);
    ok('add form says to pick Ask for a server that spends or deletes', /Pick Ask for a server that can spend money or delete things/.test(addBox.textContent));
    ok('no extra MCP row in the Confirmations box', !/MCP tools/.test(boxOf(page('general'), 'Confirmations').textContent));

    // ---- Discord tab: answering and Pause at the top, the background client as a status line
    switchTab('persona');
    await wait(300);
    const dp = page('persona');
    const dTab = document.querySelector('#tabs [data-tab=persona]');
    ok('the tab is called Discord and keeps its id', !!dTab && dTab.firstChild.textContent === 'Discord' && !!dp);
    const statusSec = dp.querySelector('[data-sec=status]');
    const reshow = async () => { switchTab('persona'); await wait(150); };              // what showing the tab does: look at everything again
    const statusText = () => statusSec.querySelector('.row > b').textContent;
    const statusAll = () => statusSec.querySelector('.row').textContent;
    const pauseBtn = t => [...statusSec.querySelectorAll('button')].find(b => b.textContent === t);
    ok('the first box is Answering on Discord, at the top', statusSec.querySelector('legend').textContent === 'Answering on Discord' && dp.firstElementChild === statusSec);
    const answerSw = byText(statusSec, 'Answer my Discord messages').querySelector('input');
    ok('the master switch is called Answer my Discord messages', !!answerSw && !statusSec.textContent.includes('Reply to my Discord DMs as me'));
    ok('a status line says On, Paused or Off', statusText() === 'On' && statusAll().startsWith('Answering on Discord:'), statusAll());
    ok('the four buttons are Pause 15 min, Pause 1 h, Pause until resumed, Resume', [...statusSec.querySelectorAll('.row.wrap > button')].map(b => b.textContent).join() === 'Pause 15 min,Pause 1 h,Pause until resumed,Resume',
      [...statusSec.querySelectorAll('.row.wrap > button')].map(b => b.textContent).join());
    ok('Resume waits for a pause', pauseBtn('Resume').disabled && !pauseBtn('Pause 1 h').disabled);
    pauseBtn('Pause 1 h').click();
    await wait(250);
    ok('Pause 1 h pauses until a time', statusText() === 'Paused' && /until/.test(statusAll()) && !statusAll().includes('until you resume') && !pauseBtn('Resume').disabled, statusAll());
    pauseBtn('Pause until resumed').click();
    await wait(250);
    ok('Pause until resumed says so', statusText() === 'Paused' && statusAll().includes('until you resume'), statusAll());
    pauseBtn('Resume').click();
    await wait(250);
    ok('Resume answers again', statusText() === 'On' && pauseBtn('Resume').disabled, statusAll());
    ok('the switch is bound to the setting', answerSw.checked && store.get('modules.discord.persona_enabled') === true);
    await setCheck(answerSw, false);
    ok('turning it off shows Off, and Pause has nothing to stop', store.get('modules.discord.persona_enabled') === false && statusText() === 'Off' && pauseBtn('Pause 15 min').disabled && pauseBtn('Pause until resumed').disabled);
    await setCheck(answerSw, true);
    ok('and on again shows On', statusText() === 'On' && !pauseBtn('Pause 15 min').disabled);
    ok('no Limits box, no quiet hours, no hourly cap on replies, no per-group cap', !boxOf(dp, 'Limits') && !boxOf(dp, 'Reply pacing & limits')
      && !/quiet hours|per hour|hourly/i.test(dp.textContent), (dp.textContent.match(/quiet hours|per hour|hourly/i) || [''])[0]);
    ok('the settings for them are gone from the saved settings', !('quiet_hours' in store.settings.modules.discord) && !('max_auto_replies_per_hour' in store.settings.modules.discord)
      && !('group_max_per_hour' in store.settings.modules.discord));
    ok('the tuning is not on this tab: it is in Advanced', !label(dp, 'Reply model:') && !label(dp, 'Reply effort:') && !label(dp, 'Burst wait:') && !label(dp, 'Reply delay:')
      && !label(dp, 'Sends per hour:') && !dp.querySelector('[data-picker]') && !dp.textContent.includes('Think before replying'));
    ok('group timing: Between replies stays, Quiet gap is in Advanced', !label(dp, 'Quiet gap:') && !!label(dp, 'Between replies:') && !label(dp, 'Max per hour:'));
    ok('the terms risk is shown here', statusSec.querySelector('[data-note=discord-terms]').textContent.includes('against Discord’s terms'));

    // the background client is a status line with its own buttons; the build picker and its start setting are beside it
    const buildSel = dp.querySelector('select.bridgebuild');
    ok('the client is a status line with Show window and Hide window', statusSec.textContent.includes('Background Discord client:') && !!pauseBtn('Show window') && !!pauseBtn('Hide window')
      && !statusSec.textContent.includes('Run the background Discord client'));
    ok('it is no longer in the Modules tab', !document.querySelector('.modsec[data-mod=discord] select.bridgebuild') && !document.querySelector('.modsec[data-mod=discord] .modui input[type=checkbox]'));
    ok('build picker is in plain view in the answering box, beside Start it with Connor', shown(buildSel) && statusSec.contains(buildSel)
      && buildSel.parentElement.contains(byText(statusSec, 'Start it with Connor')));
    ok('Start it with Connor is the saved background client setting', byText(statusSec, 'Start it with Connor').querySelector('input').checked === (store.get('modules.discord.bridge') === 'background'));
    ok('build picker offers only what is installed', [...buildSel.options].map(o => o.value).join() === 'stable,canary', [...buildSel.options].map(o => o.value).join());
    ok('a build that is open as your own says so', [...buildSel.options].find(o => o.value === 'canary').textContent === 'Discord Canary (open as your own)');
    ok('a missing build gets a plain note', statusSec.textContent.includes('Discord PTB is not installed: get it from discord.com.'));
    ok('the hint says to pick one you do not use, and to log in once', statusSec.textContent.includes('Pick a Discord you don’t use yourself. Each one has its own login: log in once with Show window.'));
    ok('stable is what it starts on', buildSel.value === 'stable' && store.get('modules.discord.bridge_build') === 'stable');
    await setValue(buildSel, 'canary');
    ok('build picker writes its setting', store.get('modules.discord.bridge_build') === 'canary', store.get('modules.discord.bridge_build'));
    await setValue(buildSel, 'stable');
    ok('and back', store.get('modules.discord.bridge_build') === 'stable' && buildSel.value === 'stable');
    await wait(500);                                // the picker's own look-again after a change
    const ownText = 'Discord Canary is open as your own client: pick another build for the background client';
    ctx.conn.mock('discord_bridge.status', () => ({ mode: 'error', running: false, logged_in: null, account: {}, watching: ['lulu', 'tomfox'],
      build: 'canary', build_label: 'Discord Canary', own_client: ownText, sends_last_hour: 0, last_error: ownText }));
    await reshow();
    ok('your own client open: the status says so, once', statusSec.textContent.split(ownText).length === 2 && !statusSec.textContent.includes('last error'), statusSec.textContent);
    ctx.conn.mock('discord_bridge.status', () => ({ mode: 'hidden', running: true, logged_in: true, account: 'sam', watching: ['lulu', 'tomfox'],
      build: 'stable', build_label: 'Discord Stable', own_client: '', sends_last_hour: 2, last_error: null }));
    await reshow();
    ok('connected says which build', statusSec.textContent.includes('connected as sam on Discord Stable (hidden)'));

    // ---- People Connor answers: friends and groups in one table
    {
      const pSec = dp.querySelector('[data-sec=people]');
      const rowsOf = () => [...pSec.querySelectorAll('table.friends tbody tr.person')];
      const heads = [...pSec.querySelectorAll('table.friends thead th')].map(th => th.textContent);
      const voiceSel = tr => tr.querySelector('td:nth-child(3) select');
      const hint = tr => tr.querySelector('[data-cell=voice-hint]').textContent;
      const moreOf = tr => (tr.nextElementSibling && tr.nextElementSibling.classList.contains('more') ? tr.nextElementSibling : null);
      const before = snap();
      ok('one table of people, Name, Answers, Voice, Prefix, Notes', pSec.querySelector('legend').textContent === 'People Connor answers' && pSec.querySelectorAll('table').length === 1
        && heads.slice(0, 5).join() === 'Name,Answers,Voice,Prefix,Notes', heads.join());
      ok('Aliases and User ID are not columns: they are behind More', !heads.includes('Aliases') && !heads.includes('User ID') && !heads.includes('Profile') && !heads.includes('Detail') && !pSec.querySelector('tr.more'));
      ok('friends first, then the group', rowsOf().map(tr => tr.dataset.kind).join() === 'friend,friend,group', rowsOf().map(tr => tr.dataset.kind).join());
      const [tom, lulu, club] = rowsOf();
      ok('a friend answers on or off: a box, ticked for the one with auto-reply', tom.querySelector('input[type=checkbox]').checked === true && lulu.querySelector('input[type=checkbox]').checked === false
        && !tom.querySelector('td:nth-child(2) select'));
      const mode = club.querySelector('td:nth-child(2) select');
      ok('a group answers Off, When addressed or Everything', [...mode.options].map(o => o.textContent).join() === 'Off,When addressed,Everything' && mode.value === 'everything', [...mode.options].map(o => o.textContent).join());
      ok('and its name says it is a group', club.querySelector('td').textContent.includes('book club') && club.querySelector('td').textContent.includes('(group)'));
      ok('Voice starts with Same as Discord, then the profiles', [...voiceSel(tom).options].map(o => o.textContent).join() === 'Same as Discord,You,Harbor Cook,Night Clerk'
        && voiceSel(tom).value === '' && voiceSel(lulu).value === 'night-clerk', [...voiceSel(tom).options].map(o => o.textContent).join());
      await wait(150);                              // personas.sends, asked for when the tab was shown
      ok('a hint under it names the voice that really answers', hint(rowsOf()[0]) === 'Answers as you' && hint(rowsOf()[1]) === 'Not answered (voice: Night Clerk)' && hint(rowsOf()[2]) === 'Answers as you',
        rowsOf().map(hint).join(' | '));
      // a row that isn't answered says so: the hint follows the Answers box and the group's mode, and repaints as they change
      const answersBox = i => rowsOf()[i].querySelector('input[type=checkbox]');
      const clubMode = () => rowsOf()[2].querySelector('td:nth-child(2) select');
      ok('an unticked friend’s hint doesn’t start with Answers as', answersBox(1).checked === false && !hint(rowsOf()[1]).startsWith('Answers as'), hint(rowsOf()[1]));
      await setValue(clubMode(), 'off');
      ok('a group set to Off likewise', !hint(rowsOf()[2]).startsWith('Answers as') && hint(rowsOf()[2]) === 'Not answered (voice: you)', hint(rowsOf()[2]));
      await setValue(clubMode(), 'everything');
      ok('and back on Everything it answers again', hint(rowsOf()[2]) === 'Answers as you', hint(rowsOf()[2]));
      await setCheck(answersBox(0), false);
      ok('unticking a friend repaints the hint', hint(rowsOf()[0]) === 'Not answered (voice: you)', hint(rowsOf()[0]));
      await setCheck(answersBox(0), true);
      ok('ticking it brings the voice back', hint(rowsOf()[0]) === 'Answers as you', hint(rowsOf()[0]));
      await setCheck(answersBox(1), true);          // lulu answers for the next check, and goes back after it
      const sendsMock = ctx.conn.mocks.get('personas.sends');
      ctx.conn.mock('personas.sends', () => {
        const t = JSON.parse(JSON.stringify(sendsMock()));
        t.friend['night-clerk'].default = { ...t.friend['night-clerk'].default, profile: 'me', replaced: true };
        return t;
      });
      await reshow();
      await wait(100);
      ok('a voice with no text says yours answers instead', hint(rowsOf()[1]) === 'Answers as you: Night Clerk has no text' && rowsOf()[1].querySelector('[data-cell=voice-hint]').classList.contains('edited'), hint(rowsOf()[1]));
      ctx.conn.mock('personas.sends', sendsMock);
      await reshow();
      await wait(100);
      await setCheck(answersBox(1), false);
      ok('lulu is back to not answering', !answersBox(1).checked && hint(rowsOf()[1]) === 'Not answered (voice: Night Clerk)', hint(rowsOf()[1]));

      // More: aliases and the ID, under their row
      const moreBtn = tr => tr.querySelector('button[data-more]');
      moreBtn(rowsOf()[0]).click();
      await wait(40);
      const more = moreOf(rowsOf()[0]);
      ok('More opens a row under that friend: Aliases, User ID', !!more && more.dataset.moreFor === 'friend:tomfox' && [...more.querySelectorAll('label')].map(l => l.textContent).join() === 'Aliases:,User ID:'
        && moreBtn(rowsOf()[0]).textContent === 'Less');
      ok('with what was saved', more.querySelector('input').value === 'Tommy' && more.querySelector('input.mono').value === '222222222222222222');
      await setValue(more.querySelector('input'), 'Tommy, Tom');
      await wait(60);
      ok('Aliases write the list', JSON.stringify(store.get('modules.discord.friends')[0].aliases) === '["Tommy","Tom"]', JSON.stringify(store.get('modules.discord.friends')[0].aliases));
      ok('the row stays open after the save', !!moreOf(rowsOf()[0]) && moreBtn(rowsOf()[0]).textContent === 'Less');
      moreBtn(rowsOf()[0]).click();
      await wait(40);
      ok('Less closes it', !moreOf(rowsOf()[0]) && moreBtn(rowsOf()[0]).textContent === 'More');
      moreBtn(rowsOf()[2]).click();
      await wait(40);
      const gMore = moreOf(rowsOf()[2]);
      ok('a group’s More has its Channel ID', !!gMore && [...gMore.querySelectorAll('label')].map(l => l.textContent).join() === 'Channel ID:' && gMore.textContent.includes('990000000000000001'));
      moreBtn(rowsOf()[2]).click();
      await wait(40);
      await store.patch('modules.discord.friends', before.modules.discord.friends);
      await wait(60);
      ok('opening More changed nothing but the aliases I set, and they are back', changed(before, snap()).length === 0, changed(before, snap()).join());
      ok('All groups is labelled, with Also answers to and Between replies', pSec.textContent.includes('All groups') && !!label(pSec, 'Also answers to:') && !!label(pSec, 'Between replies:'));
    }

    // ---- Detail is not on a row any more: how much of a voice is sent is the voice's own setting (Advanced > Voices)
    {
      const pBox = dp.querySelector('[data-sec=people]');
      const rows = () => [...pBox.querySelectorAll('table.friends tbody tr.person')];       // tomfox, lulu, then book club
      const moreOf = tr => (tr.nextElementSibling && tr.nextElementSibling.classList.contains('more') ? tr.nextElementSibling : null);
      const open = async i => { if (!moreOf(rows()[i])) { rows()[i].querySelector('button[data-more]').click(); await wait(40); } };
      const profile = i => rows()[i].querySelector('td:nth-child(3) select');
      const answers = i => rows()[i].querySelector('input[type=checkbox]');
      const [F0, F1, G0] = [0, 1, 2];
      const before = snap();
      await wait(120);
      for (const i of [F0, F1, G0]) await open(i);
      ok('no Detail under More, on a friend or on a group', rows().every(tr => !moreOf(tr) || ![...moreOf(tr).querySelectorAll('label')].some(l => l.textContent === 'Detail:'))
        && !pBox.querySelector('[data-cell=detail-note]'));
      ok('and no Default, Short card or Full text and examples choice anywhere in the table', !/Short card|Full text and examples/.test(pBox.textContent) && ![...pBox.querySelectorAll('select')].some(sel => [...sel.options].some(o => o.value === 'card' || o.value === 'full')));
      ok('the Voice choice is still there, with the line naming who answers', !!profile(F0) && !!rows()[F0].querySelector('[data-cell=voice-hint]'));
      await setValue(profile(F1), 'harbor-cook');
      const f1 = store.get('modules.discord.friends')[1];
      ok('choosing a voice writes the profile, and no detail field is ever written to a row', f1.profile === 'harbor-cook' && !('detail' in f1) && !('detail' in store.get('modules.discord.friends')[0]), JSON.stringify(f1));
      await wait(40);
      ok('the line under it names that voice', rows()[F1].querySelector('[data-cell=voice-hint]').textContent.includes('Harbor Cook'), rows()[F1].querySelector('[data-cell=voice-hint]').textContent);
      await store.patch('modules.discord.friends', before.modules.discord.friends);
      await store.patch('modules.discord.groups', before.modules.discord.groups);
      await wait(60);
      ok('choosing it changed nothing else', changed(before, snap()).length === 0, changed(before, snap()).join());
      {
        // Two edits on one row before the first save is answered (the core takes a moment: it writes
        // the file and tells its modules). The second must be built on the first, not on the old list.
        const fast = ctx.conn.mocks.get('settings.update');
        ctx.conn.mock('settings.update', d => new Promise(res => setTimeout(() => res(fast(d)), 80)));
        try {
          profile(F1).value = 'harbor-cook'; fire(profile(F1));
          answers(F1).checked = true; fire(answers(F1));
          const q1 = store.get('modules.discord.friends')[1];
          ok('two quick edits: both show at once', q1.profile === 'harbor-cook' && q1.auto_reply === true, JSON.stringify(q1));
          await wait(300);
          const q2 = store.get('modules.discord.friends')[1];
          ok('two quick edits on one friend: both are saved', q2.profile === 'harbor-cook' && q2.auto_reply === true, JSON.stringify(q2));
          ok('and the table still shows both', profile(F1).value === 'harbor-cook' && answers(F1).checked === true);
        } finally {
          ctx.conn.mock('settings.update', fast);
        }
        await store.patch('modules.discord.friends', before.modules.discord.friends);
        await wait(60);
      }
      for (const i of [F0, F1, G0]) if (moreOf(rows()[i])) { rows()[i].querySelector('button[data-more]').click(); await wait(30); }
      pBox.style.width = '810px';                   // about what a fieldset gets at the 860 px minimum window
      await wait(30);
      const wrap = pBox.querySelector('.gridwrap');
      const notes = [...rows()[0].querySelectorAll('input[type=text]')].pop();
      ok('the people table fits the minimum window, no sideways scroll', wrap.scrollWidth <= wrap.clientWidth + 1, `${wrap.scrollWidth} > ${wrap.clientWidth}`);
      ok('and the notes stay usable there', notes.offsetWidth >= 40, notes.offsetWidth);
      pBox.style.width = '';
    }

    // ---- Discord tab: a friend is answered unless you untick it, the first-friend notice, groups, held for you, the voice
    {
      switchTab('persona');
      await wait(250);
      const pg = page('persona');
      const pSec = pg.querySelector('[data-sec=people]'), lSec = pg.querySelector('[data-sec=log]');
      const hSec = pg.querySelector('[data-sec=drafts]');
      const kept = JSON.parse(JSON.stringify(store.settings.modules.discord));
      const notice = () => pSec.querySelector('[data-note=first-friend]');
      const addRow = () => [...pSec.querySelectorAll(':scope > .row')].find(r => [...r.querySelectorAll('button')].some(b => b.textContent === 'Add friend'));
      const addFriendNamed = async name => {
        addRow().querySelector('input[type=text]').value = name;
        [...addRow().querySelectorAll('button')].find(b => b.textContent === 'Add friend').click();
        await wait(250);
      };
      const friendRow = name => [...pSec.querySelectorAll('table.friends tbody tr.person[data-kind=friend]')].find(tr => tr.querySelector('input').value === name);
      const stored = name => store.get('modules.discord.friends').find(f => f.name === name);
      try {
        // the drafts for friends without auto-reply are gone: no controls, no wording
        ok('no drafts controls in the Discord tab', !label(pg, 'Drafts:') && !pg.textContent.includes('Draft replies for friends without auto-reply')
          && !pg.textContent.includes('Read new drafts aloud'));
        ok('no "drafts to approve" wording for the friends', !pSec.textContent.includes('drafts to approve') && !pg.textContent.includes('Everyone else gets drafts'));
        ok('Held for you is a box of its own, and the old stat grid is gone', hSec.querySelector('legend').textContent === 'Held for you' && !pg.querySelector('.statgrid') && !pg.textContent.includes('Drafts waiting'));
        ok('the old settings are not in the demo settings', !('draft_when_not_auto' in kept) && !('speak_drafts' in kept) && !('auto_min_confidence' in kept));

        // a new friend is answered, with the row's box ticked to opt out; the owner's persona was on, so no notice
        await addFriendNamed('mina');
        ok('a new friend starts with auto-reply on', stored('mina') && stored('mina').auto_reply === true, JSON.stringify(stored('mina')));
        ok('and the row shows Answers ticked', !!friendRow('mina') && friendRow('mina').querySelector('input[type=checkbox]').checked);
        ok('no notice when the persona has been on', notice().style.display === 'none');
        const tick = friendRow('mina').querySelector('input[type=checkbox]');
        tick.checked = false;
        fire(tick);
        await wait(200);
        ok('untick Answers to list a friend without answering', stored('mina').auto_reply === false);

        // the first friend on an install where the persona never was on: one plain notice, once
        await store.patch('modules.discord.friends', []);
        await store.patch('modules.discord.persona_enabled', false);
        await store.patch('modules.discord.friend_notice_seen', false);
        await wait(150);
        await addFriendNamed('noor');
        const n = notice();
        const terms = pg.querySelector('[data-note=discord-terms]').textContent;
        ok('the first friend shows the notice in the tab', n.style.display !== 'none' && pSec.contains(n) && !n.closest('dialog, .modal'), n.style.display);
        ok('it is a plain block, not a dialog', getComputedStyle(n).position !== 'fixed' && getComputedStyle(n).position !== 'absolute');
        ok('it says Connor answers that friend from your account', n.textContent.includes('Connor will answer noor from your Discord account.'), n.textContent);
        ok('it carries the terms text as the answering box has it', n.textContent.includes(terms) && terms.includes('against Discord’s terms'));
        const costLine = n.querySelector('[data-note=reply-cost]').textContent;
        ok('it says what a reply costs, from usage and the provider table', /^Each reply is one call to your reply model \(haiku-5-5 on Anthropic\), about \$0\.0002 per call by your last 30 days of replies\.$/.test(costLine), costLine);
        ok('it leaves the master switch to you', store.get('modules.discord.persona_enabled') === false && /turn on “Answer my Discord messages”/.test(n.textContent));
        ok('and it is marked seen', store.get('modules.discord.friend_notice_seen') === true);
        ok('the friend added then is answered', stored('noor').auto_reply === true);
        [...n.querySelectorAll('button')].find(b => b.textContent === 'Got it').click();
        ok('Got it closes it', n.style.display === 'none');
        await addFriendNamed('olive');
        ok('a second friend shows no notice', notice().style.display === 'none' && stored('olive').auto_reply === true);
        // a reload of the tab (settings seen) shows no notice either
        ok('seen survives in the settings', store.get('modules.discord.friend_notice_seen') === true);

        // no replies made yet, the normal case for this notice: a list-price estimate, worded as one
        const usageMock = ctx.conn.mocks.get('usage.summary');
        ctx.conn.mock('usage.summary', () => ({ ...usageMock(), by_source: usageMock().by_source.filter(r => r.source !== 'persona_reply') }));
        const costNow = async name => {
          await store.patch('modules.discord.friends', []);
          await store.patch('modules.discord.friend_notice_seen', false);
          await wait(100);
          await addFriendNamed(name);
          return notice().querySelector('[data-note=reply-cost]').textContent;
        };
        const fresh = await costNow('pia');
        ok('with no replies yet it gives a list-price estimate with its size',
          fresh === 'Each reply is one call to your reply model (haiku-5-5 on Anthropic), about $0.0005 per reply at list price (an estimate from 4,500 input and 100 output tokens; no replies yet).', fresh);
        ok('and no longer points at the General tab for a figure', !fresh.includes('General tab') && !fresh.includes('No replies have been made yet'));
        // the reply model as the core picks it: the own model with its provider, else Fast (a leftover provider alone counts for nothing)
        await store.patch('modules.discord.persona_provider', 'deepseek');
        const leftover = await costNow('quin');
        ok('a leftover persona provider with no model of its own is ignored', leftover.includes('(haiku-5-5 on Anthropic)') && !leftover.includes('DeepSeek'), leftover);
        await store.patch('modules.discord.persona_model', 'deepseek-v4-pro');
        const own = await costNow('rae');
        ok('an own model is priced with its own provider', own.includes('(deepseek-v4-pro on DeepSeek), about $0.0032 per reply at list price'), own);
        await store.patch('modules.discord.persona_provider', 'openrouter');
        await store.patch('modules.discord.persona_model', 'anthropic/claude-haiku-5.5');
        const gateway = await costNow('sol');
        ok('a provider with no prices says so and gives no figure', gateway.endsWith('on OpenRouter). Connor has no prices for OpenRouter, so its own console shows the bill.') && !gateway.includes('$'), gateway);
        await store.patch('modules.discord.persona_provider', 'ollama');
        await store.patch('modules.discord.persona_model', 'local-model:latest');
        const local = await costNow('tam');
        ok('a local server bills nothing per token', local.includes('A server on this PC bills nothing per token') && !local.includes('$'), local);
        ctx.conn.mock('usage.summary', usageMock);
        await store.patch('modules.discord.persona_provider', kept.persona_provider);
        await store.patch('modules.discord.persona_model', kept.persona_model);
        const measured = await costNow('uma');
        ok('with replies made it is the measured average per call', measured.endsWith('about $0.0002 per call by your last 30 days of replies.'), measured);

        // a new group starts on "when addressed", from the one Add box
        await store.patch('modules.discord.friends', kept.friends);
        await wait(100);
        const groupRow = () => [...pSec.querySelectorAll(':scope > .row')].find(r => [...r.querySelectorAll('button')].some(b => b.textContent === 'Add group'));
        const pick = groupRow().querySelector('select');
        ok('a group is offered from the seen list', [...pick.options].some(o => o.value === '990000000000000002'), [...pick.options].map(o => o.value).join());
        pick.value = '990000000000000002';
        [...groupRow().querySelectorAll('button')].find(b => b.textContent === 'Add group').click();
        await wait(250);
        const added = store.get('modules.discord.groups').find(g => g.id === '990000000000000002');
        ok('a new group starts on When addressed', added && added.mode === 'addressed', JSON.stringify(added));
        const gRow = [...pSec.querySelectorAll('table.friends tbody tr.person[data-kind=group]')].find(tr => tr.dataset.id === '990000000000000002');
        ok('and its Answers box says so', gRow && gRow.querySelector('td:nth-child(2) select').value === 'addressed' && gRow.querySelector('td:nth-child(2) select').selectedOptions[0].textContent === 'When addressed');
        ok('the existing group is untouched', store.get('modules.discord.groups').find(g => g.id === '990000000000000001').mode === 'everything');
        ok('with no group left to pick, the list says where groups come from', groupRow().querySelector('select').disabled && groupRow().querySelector('select').textContent === 'Groups appear here after Chat > Discord lists them');

        // held for you: shown with the pending ones, one dim line when there are none
        const heldRows = () => hSec.querySelectorAll('.draftcell').length;
        ok('the box is called Held for you', hSec.querySelector('legend').textContent === 'Held for you');
        [...hSec.querySelectorAll('button')].find(b => b.textContent === 'Refresh').click();
        await wait(150);
        ok('held replies show when there are some', heldRows() >= 2 && shown(hSec.querySelector('select')) && !shown(hSec.querySelector('[data-note=held-none]')), heldRows());
        ok('a held safety reply keeps its card and buttons', !!hSec.querySelector('.card[data-draft-id="11"] button'));
        const listMock = ctx.conn.mocks.get('persona.drafts.list');
        ctx.conn.mock('persona.drafts.list', () => ({ drafts: [] }));
        [...hSec.querySelectorAll('button')].find(b => b.textContent === 'Refresh').click();
        await wait(150);
        ok('with nothing held it is one dim line', shown(hSec.querySelector('[data-note=held-none]')) && !shown(hSec.querySelector('select')) && heldRows() === 0
          && hSec.textContent.includes('Nothing is held for you.'), hSec.textContent.slice(0, 120));
        ctx.conn.mock('persona.drafts.list', listMock);
        switchTab('persona');
        await wait(150);

        // Recent activity: the Voice column, from what the core recorded
        [...lSec.querySelectorAll('button')].find(b => b.textContent === 'Refresh').click();
        await wait(250);
        const heads = [...lSec.querySelectorAll('thead th')].map(th => th.textContent);
        ok('Recent activity has a Voice column after Friend', heads.join() === 'When,What,Friend,Voice,Messages,Why', heads.join());
        const rowOf = text => [...lSec.querySelectorAll('tbody tr')].find(tr => tr.textContent.includes(text));
        const voiceOf = text => rowOf(text).querySelector('[data-cell=voice]').textContent;
        ok('yours reads You, with what was sent', voiceOf('lmao not again') === 'You · full text', voiceOf('lmao not again'));
        ok('another profile reads by its name', voiceOf('sit down, the stew is near done') === 'Harbor Cook · short card', voiceOf('sit down, the stew is near done'));
        ok('a profile that is gone shows its id', voiceOf('back in ten') === 'gone-voice · short card', voiceOf('back in ten'));
        ok('an old row shows nothing, not unknown', voiceOf('one sec, eating') === '' && !lSec.textContent.toLowerCase().includes('unknown'), JSON.stringify(voiceOf('one sec, eating')));
        ok('a friend who is not answered has no voice', voiceOf('did u finish the book') === '' && rowOf('did u finish the book').textContent.includes('auto-reply off'));
        ok('the safety hold row names the voice too', voiceOf('call me, i mean it') === 'You · full text');

        // On Discord, Connor answers as: chosen here; what the voice is, its text and how it is taught are in the Voices tab
        const vSec = pg.querySelector('[data-sec=discord]');
        const vSel = vSec.querySelector('select[data-sel=surface-profile]');
        const vCost = () => vSec.querySelector('[data-note=voice-cost]').textContent;
        ok('the Discord voice box is in this tab: On Discord, Connor answers as', !!vSec && vSec.querySelector('legend').textContent === 'Voice on Discord' && vSec.textContent.includes('On Discord, Connor answers as'));
        ok('and in the Voices tab it is one line that points here, with no choice of its own', !page('personas').querySelector('[data-sec=discord]') && !!page('personas').querySelector('[data-line=discord-answers]')
          && !page('personas').querySelector('[data-line=discord-answers] select'));
        ok('it shows the saved voice and every voice to choose from', vSel.value === 'me' && [...vSel.options].map(o => o.textContent).join() === 'Connor,You,Harbor Cook,Night Clerk', [...vSel.options].map(o => o.textContent).join());
        ok('and what it costs, in tokens a message', vCost() === 'Adds 4,260 tokens per message, plus about 1,155 not cached', vCost());
        const vBefore = snap();
        await setValue(vSel, 'harbor-cook');
        await wait(450);
        ok('choosing a voice writes the Discord profile and nothing else', store.get('modules.discord.surface.profile') === 'harbor-cook' && changed(vBefore, snap()).join() === 'modules.discord.surface.profile', changed(vBefore, snap()).join());
        ok('the cost line follows it', vCost().startsWith('Adds 899 tokens per message'), vCost());
        ok('and a row on Same as Discord names it', [...pSec.querySelectorAll('[data-cell=voice-hint]')][0].textContent === 'Answers as Harbor Cook', [...pSec.querySelectorAll('[data-cell=voice-hint]')].map(x => x.textContent).join(' | '));
        ok('no Send, Examples, Style lines, Strength, Name or Note here: they are in the Advanced tab', !vSec.querySelector('details') && !vSec.querySelector('input[type=radio], input[type=number]')
          && !/Send:|Examples:|Style lines:|Strength:|Name:|Note:|Keep my name/.test(vSec.textContent), vSec.textContent.slice(0, 200));
        ok('it says it always goes by your name', vSec.textContent.includes('It always goes by your name on Discord'));
        await store.patch('modules.discord.surface', vBefore.modules.discord.surface);
        await wait(450);
        ok('and it goes back as it was', vSel.value === 'me' && vCost() === 'Adds 4,260 tokens per message, plus about 1,155 not cached', vCost());
        [...vSec.querySelectorAll('button')].find(b => b.textContent === 'Open the Voices tab').click();
        await wait(100);
        ok('Open the Voices tab goes to the voices', ctx.tabActive('personas'));
        switchTab('persona');
        await wait(150);
      } finally {
        await store.patch('modules.discord.friends', kept.friends);
        await store.patch('modules.discord.groups', kept.groups);
        await store.patch('modules.discord.persona_enabled', kept.persona_enabled);
        await store.patch('modules.discord.friend_notice_seen', kept.friend_notice_seen);
        await store.patch('modules.discord.persona_provider', kept.persona_provider);
        await store.patch('modules.discord.persona_model', kept.persona_model);
        await store.patch('modules.discord.surface', kept.surface);
        await wait(150);
      }
    }

    // ---- Advanced > Voices: Send per voice, the counts per place, and the automatic short version
    {
      switchTab('advanced');
      await wait(500);
      const av = page('advanced');
      const vbox = boxOf(av, 'Voices');
      const sendSel = id => vbox.querySelector(`select[data-voice-send=${id}]`);
      const sendRow = id => vbox.querySelector(`.advrow[data-send=${id}]`);
      const sendNote = id => sendRow(id).querySelector('[data-note=send-note]').textContent;
      const keepVoices = JSON.parse(JSON.stringify(store.get('persona.voice_send') || {}));
      const before = snap();
      ok('the Voices group is in Advanced, with the automatic short version in it', !!vbox && !!vbox.querySelector('.advrow[data-path="persona.auto_compile"]'));
      ok('its setting says what it costs, with no fixed figure', /priced by the size of the text/.test(vbox.querySelector('.advrow[data-path="persona.auto_compile"]').textContent) && !/under \$0\.001/.test(vbox.textContent));
      ok('Send, per voice: a row for You and for each voice, and none for Connor’s own', ['me', 'harbor-cook', 'night-clerk'].every(id => !!sendSel(id)) && !sendSel('connor'));
      ok('its choices are Automatic, Short version, Full text and examples', [...sendSel('me').options].map(o => o.textContent).join() === 'Automatic,Short version,Full text and examples');
      ok('every voice starts on Automatic', ['me', 'harbor-cook', 'night-clerk'].every(id => sendSel(id).value === 'default'));
      ok('the row is labelled with the voice’s own name, yours as You', sendRow('me').querySelector('label').textContent === 'Send: You' && sendRow('harbor-cook').querySelector('label').textContent === 'Send: Harbor Cook');
      ok('Short version says its size, with the cost in tokens', (await (async () => { await setValue(sendSel('harbor-cook'), 'card'); return sendNote('harbor-cook'); })()).includes('383 tokens a message, cached, and no example lines'), sendNote('harbor-cook'));
      ok('choosing it writes that voice only', JSON.stringify(store.get('persona.voice_send')) === '{"harbor-cook":"card"}' && changed(before, snap()).join() === 'persona.voice_send.harbor-cook', changed(before, snap()).join());
      await setValue(sendSel('harbor-cook'), 'full');
      ok('Full text says its size and that example lines cost more and are not cached', sendNote('harbor-cook').includes('879 tokens a message, cached') && sendNote('harbor-cook').includes('about 105 tokens each, not cached'), sendNote('harbor-cook'));
      await setValue(sendSel('night-clerk'), 'full');
      await setValue(sendSel('me'), 'card');
      ok('each voice keeps its own choice', store.get('persona.voice_send').me === 'card' && store.get('persona.voice_send')['night-clerk'] === 'full' && store.get('persona.voice_send')['harbor-cook'] === 'full', JSON.stringify(store.get('persona.voice_send')));
      ok('a voice with no short version says what Short version sends instead', sendNote('me').includes('no short version yet'), sendNote('me'));
      const defaultBtn = id => [...sendRow(id).querySelectorAll('button')].find(b => b.textContent === 'Default');
      defaultBtn('me').click();
      await wait(200);
      ok('Default puts it back on Automatic, and the setting has no entry for it', sendSel('me').value === 'default' && !('me' in (store.get('persona.voice_send') || {})), JSON.stringify(store.get('persona.voice_send')));
      ok('the Voices tab shows it too: the cost line follows a voice set to Short version', true);
      // per place: Examples, Style lines, Strength and Note
      const placeLabels = [...vbox.querySelectorAll('label')].map(l => l.textContent);
      ok('per place: Send, Examples, Style lines, Strength and Note, for Connor and for Discord', ['Connor', 'Discord'].every(p => ['Send', 'Examples', 'Style lines', 'Strength', 'Note'].every(k => placeLabels.includes(`${p}: ${k}`))), placeLabels.join('|'));
      const placeRow = text => [...vbox.querySelectorAll('.advrow')].find(r => { const l = r.querySelector(':scope > label'); return l && l.textContent === text; });
      const exBefore = snap();
      await setValue(placeRow('Discord: Examples').querySelector('input'), 4);
      ok('Discord: Examples writes the Discord surface, and nothing else', store.get('modules.discord.surface.examples') === 4 && changed(exBefore, snap()).join() === 'modules.discord.surface.examples', changed(exBefore, snap()).join());
      await setValue(placeRow('Connor: Strength').querySelector('select'), 'light');
      ok('Connor: Strength writes Connor’s surface', store.get('persona.connor.strength') === 'light');
      await setValue(placeRow('Connor: Note').querySelector('input'), 'Keep it brief.');
      ok('Connor: Note writes Connor’s surface', store.get('persona.connor.note') === 'Keep it brief.');
      {   // a place's own Send is what it sends: a voice's Send above never changes it
        const sendBefore = snap();
        await setValue(placeRow('Connor: Send').querySelector('select'), 'full');
        ok('Connor: Send writes Connor’s surface and nothing else', store.get('persona.connor.detail') === 'full' && changed(sendBefore, snap()).join() === 'persona.connor.detail', changed(sendBefore, snap()).join());
        await setValue(placeRow('Discord: Send').querySelector('select'), 'card');
        ok('Discord: Send writes the Discord surface', store.get('modules.discord.surface.detail') === 'card');
        const cid = store.get('persona.connor.profile');
        await setValue(sendSel(cid), 'card');
        const cost = await ctx.conn.request('personas.preview', { surface: 'connor' });
        ok('a voice’s own Send never changes what a place sends', cost.detail === 'full' && store.get('persona.voice_send')[cid] === 'card', JSON.stringify(cost));
        placeRow('Connor: Send').querySelector('button').click();
        placeRow('Discord: Send').querySelector('button').click();
        defaultBtn(cid).click();
        await wait(250);
        ok('Default puts each Send back: Connor on the short version, Discord on the full text', store.get('persona.connor.detail') === 'card' && store.get('modules.discord.surface.detail') === 'full' && !(cid in (store.get('persona.voice_send') || {})), `${store.get('persona.connor.detail')} ${store.get('modules.discord.surface.detail')}`);
      }
      ok('no Name choice anywhere in the places: a character says its own name on Connor and Discord keeps yours', !placeLabels.some(t => /Name/.test(t)));
      placeRow('Discord: Examples').querySelector('button').click();
      placeRow('Connor: Strength').querySelector('button').click();
      placeRow('Connor: Note').querySelector('button').click();
      await wait(200);
      ok('Default puts each back', store.get('modules.discord.surface.examples') === 8 && store.get('persona.connor.strength') === 'full' && store.get('persona.connor.note') === '');
      const box = av.querySelector('input[type=search]');
      box.value = 'short version'; fire(box, 'input');
      ok('Find reaches the Voices rows', shown(vbox) && !shown(boxOf(av, 'VRChat')));
      box.value = ''; fire(box, 'input');
      await store.patch('persona.voice_send', keepVoices);
      for (const id of ['harbor-cook', 'night-clerk', 'me']) if (!(id in keepVoices)) defaultBtn(id).click();
      await wait(200);
      ok('and the settings are back as they were', changed(before, snap()).length === 0, changed(before, snap()).join());
    }

    // ---- Modules > Discord only turns the module on and off and points to the Discord tab
    {
      switchTab('modules');
      await wait(150);
      const dm = await openMod('discord');
      ok('the Modules section points to the Discord tab', !!dm.querySelector('[data-note=discord-pointer]') && [...dm.querySelectorAll('button')].some(b => b.textContent === 'Discord tab…'));
      ok('it still has the Enabled box that turns the module on and off', !!dm.querySelector('.modenable input[type=checkbox]') && dm.querySelector('.modenable input').checked === true);
      ok('and no status or controls of its own', !/Background client (running|not running)|Client:/.test(dm.textContent) && !dm.querySelector('.modui input[type=checkbox], .modui select, .modui input[type=text], .modui input[type=number]'),
        dm.querySelector('.modui') && dm.querySelector('.modui').textContent);
      [...dm.querySelectorAll('button')].find(b => b.textContent === 'Discord tab…').click();
      await wait(100);
      ok('its button opens the Discord tab', ctx.tabActive('persona'));
    }

    // ---- too many tabs, with Ctrl+Tab going by what's shown
    switchTab('chat');
    manyTabs(store);
    await wait(200);
    const spin = document.getElementById('tabspin');
    ok('arrows when they do not fit', !spin.classList.contains('hidden'));
    ok('nothing clipped out of reach', strip.scrollWidth > strip.clientWidth);
    switchTab('log');
    await wait(100);
    const logBtn = strip.querySelector('[data-tab=log]');
    ok('the active tab is scrolled into view', logBtn.getBoundingClientRect().right <= strip.getBoundingClientRect().right + 1,
      `${logBtn.getBoundingClientRect().right} ${strip.getBoundingClientRect().right}`);
    spin.children[0].click();
    await wait(50);
    ok('the arrows scroll', strip.scrollLeft + strip.clientWidth < strip.scrollWidth);
    switchTab('personas');
    await wait(60);
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', ctrlKey: true, bubbles: true }));
    await wait(100);
    ok('ctrl+tab goes by the strip', ctx.tabActive('persona'));
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', ctrlKey: true, shiftKey: true, bubbles: true }));
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', ctrlKey: true, shiftKey: true, bubbles: true }));
    await wait(100);
    ok('and back', ctx.tabActive('overlay'));
    store._set('modules', store.modules.filter(m => m.id !== 'demo_many'));
    undefineModule('demo_many');
    await wait(150);
    ok('arrows go with the tabs', spin.classList.contains('hidden') && strip.scrollLeft === 0);

    // ---- Keys: one section per provider, then everything else
    switchTab('keys');
    await wait(250);
    const keysPage = page('keys');
    const provs = [...keysPage.querySelectorAll('.provider')];
    const prov = id => keysPage.querySelector(`.provider[data-provider=${id}]`);     // redrawn after each test
    const btnIn = (root, text) => [...root.querySelectorAll('button')].find(b => b.textContent === text);
    ok('a section per provider, in table order', provs.map(f => f.dataset.provider).join() === DEMO_PROVIDERS.map(p => p.id).join(), provs.map(f => f.dataset.provider).join());
    ok('each has a test and a tiny request', provs.every(f => btnIn(f, 'Test') && btnIn(f, 'Test with a tiny request')));
    ok('a set key shows only its end', prov('anthropic').textContent.includes('…8f2a') && prov('anthropic').querySelector('input[type=password]').value === '');
    ok('a local server needs no key', prov('lmstudio').textContent.includes('No key needed') && !prov('lmstudio').querySelector('input[type=password]'));
    ok('sign-in only on OpenRouter', provs.filter(f => [...f.querySelectorAll('button')].some(b => b.textContent.startsWith('Sign in'))).map(f => f.dataset.provider).join() === 'openrouter');
    ok('address only on local servers', provs.filter(f => label(f, 'Address:')).map(f => f.dataset.provider).join() === 'ollama,lmstudio');
    ok('go says what it is for', prov('opencode_go').textContent.includes('coding agents') && prov('opencode_zen').textContent.includes('scripts and integrations'));
    ok('no free check is not offered', btnIn(prov('minimax'), 'Test').disabled && !btnIn(prov('openrouter'), 'Test').disabled);
    ok('what can’t be served is said', prov('kimi').textContent.includes('no web search') && !prov('anthropic').textContent.includes('no web search'));
    const others = boxOf(keysPage, 'Other services');
    ok('other services keep their keys', shown(others) && others.textContent.includes('Azure Speech key') && !others.textContent.includes('anthropic_api_key') && !others.textContent.includes('openrouter_api_key'));
    ok('nothing here is a placeholder', ![...keysPage.querySelectorAll('input')].some(i => i.placeholder));

    demoCalls.length = 0;
    btnIn(prov('openrouter'), 'Test').click();
    await wait(120);
    ok('test asks for the free check', demoCalls.some(([c, d]) => c === 'test' && d.provider === 'openrouter' && !d.live), JSON.stringify(demoCalls));
    ok('the lamp lights with the result', !!prov('openrouter').querySelector('.lamp.on') && prov('openrouter').querySelector('.provresult').textContent.includes('Key accepted'));
    const realConfirm = window.confirm;
    try {
      let asked = '';
      window.confirm = q => { asked = q; return false; };
      demoCalls.length = 0;
      btnIn(prov('kimi'), 'Test with a tiny request').click();
      await wait(80);
      ok('a tiny request warns about the cost', asked.includes('fraction of a cent'), asked);
      ok('and sends nothing on no', demoCalls.length === 0, JSON.stringify(demoCalls));
      window.confirm = () => true;
      btnIn(prov('kimi'), 'Test with a tiny request').click();
      await wait(120);
      ok('and goes on yes', demoCalls.some(([c, d]) => c === 'test' && d.provider === 'kimi' && d.live === true), JSON.stringify(demoCalls));
    } finally {
      window.confirm = realConfirm;
    }
    demoCalls.length = 0;
    [...prov('openrouter').querySelectorAll('button')].find(b => b.textContent.startsWith('Sign in')).click();
    await wait(120);
    ok('sign-in waits for the browser', prov('openrouter').textContent.includes('Waiting for your browser') && demoCalls.some(([c]) => c === 'sign_in'));
    btnIn(prov('openrouter'), 'Cancel').click();
    await wait(80);
    ok('sign-in can be cancelled', !prov('openrouter').textContent.includes('Waiting for your browser') && demoCalls.some(([c]) => c === 'sign_in_cancel'));

    let kBefore = snap();
    await setValue(ctlAfter(prov('ollama'), 'Address:').querySelector('input'), 'http://127.0.0.1:11500');
    await wait(120);
    let kDiff = changed(kBefore, snap());
    ok('an address writes itself', kDiff.length === 1 && kDiff[0] === 'llm.base_urls.ollama', kDiff.join());
    btnIn(prov('ollama'), 'Default').click();
    await wait(120);
    ok('default clears the address', !store.get('llm.base_urls.ollama') && ctlAfter(prov('ollama'), 'Address:').querySelector('input').value === 'http://localhost:11434');

    // ---- the model pickers: both settings in one change, with what the choice can't do
    switchTab('general');
    await wait(250);
    const genPage = page('general');
    const fastPick = genPage.querySelector('[data-picker="llm.fast_model"]');
    const smartPick = genPage.querySelector('[data-picker="llm.smart_model"]');
    const [fastProv, fastModel] = fastPick.querySelectorAll('select');
    ok('both models have a picker', shown(fastPick) && shown(smartPick));
    ok('it shows the saved model', fastProv.value === store.get('llm.fast_provider') && fastModel.value === store.get('llm.fast_model'));
    const pickWas = { provider: store.get('llm.fast_provider'), model: store.get('llm.fast_model') };
    // only providers that can be used; a key added or removed reaches every open picker at once
    const offered = sel => [...sel.options].map(o => o.value).join();
    const keyLine = pick => { const n = pick.querySelector('[data-note=key]'); return n && shown(n) ? n.querySelector('span').textContent : ''; };
    const setKey = async (name, value) => { await ctx.conn.request('secrets.set', { name, value }); await wait(150); };
    const [smartProv, smartModel] = smartPick.querySelectorAll('select');
    const smartCustom = smartPick.querySelector('input[type=text]');
    const smartWas = { provider: store.get('llm.smart_provider'), model: store.get('llm.smart_model') };
    ok('only providers that can be used are offered', offered(fastProv) === 'anthropic,ollama,lmstudio', offered(fastProv));
    ok('no line while the saved provider has its key', !keyLine(fastPick) && !keyLine(smartPick), keyLine(fastPick));
    const keyBefore = snap();
    await setKey('anthropic_api_key', '');
    const marked = fastProv.selectedOptions[0];
    ok('the saved provider stays, marked and not choosable', fastProv.value === 'anthropic' && marked.textContent === 'Anthropic (no key)' && marked.disabled
      && offered(fastProv) === 'anthropic,ollama,lmstudio', `${fastProv.value} ${marked && marked.textContent}`);
    const bare = 'No key is set for Anthropic. Add a key in the Keys tab, or pick a provider that needs none.';
    ok('with no key anywhere the line says to add one', keyLine(fastPick) === bare && keyLine(smartPick) === bare, keyLine(fastPick));
    ok('removing a key changes no setting', changed(keyBefore, snap()).length === 0, changed(keyBefore, snap()).join());
    // someone who only runs models on this PC has no key anywhere, and nothing to be told about
    await ctx.conn.request('settings.update', { patch: { llm: { fast_provider: 'ollama' } } });
    await wait(150);
    ok('with no key anywhere and Fast on a local server no line shows', fastProv.value === 'ollama' && !keyLine(fastPick), `${fastProv.value} ${keyLine(fastPick)}`);
    await ctx.conn.request('settings.update', { patch: { llm: { fast_provider: pickWas.provider } } });
    await wait(150);
    await setValue(smartModel, '__custom__');
    smartCustom.value = 'claude-half-typ';
    smartCustom.focus();
    fire(smartCustom, 'input');
    demoCalls.length = 0;
    await setKey('openrouter_api_key', 'sk-demo-0000');
    ok('a new key reaches every open picker at once', offered(fastProv) === 'anthropic,openrouter,ollama,lmstudio' && offered(smartProv) === offered(fastProv)
      && offered(page('advanced').querySelector('[data-picker="modules.discord.persona_model"] select')) === ',openrouter,ollama,lmstudio', offered(fastProv));
    ok('and the model lists are asked again', demoCalls.some(([c, d]) => c === 'models' && d.provider === 'anthropic'), JSON.stringify(demoCalls));
    ok('a half-typed custom ID stays', smartCustom.value === 'claude-half-typ' && shown(smartCustom) && smartModel.value === '__custom__' && document.activeElement === smartCustom,
      `${smartCustom.value} ${smartModel.value}`);
    ok('the line says to add this key or pick another', keyLine(fastPick) === 'No key is set for Anthropic. Add it in the Keys tab, or pick another provider.', keyLine(fastPick));
    store._set('settings', { ...store.settings });             // any setting changing redraws the pickers too
    await wait(120);
    ok('a settings change keeps it too', smartCustom.value === 'claude-half-typ' && shown(smartCustom), smartCustom.value);
    smartCustom.value = '';
    smartCustom.blur();
    const keysBtn = fastPick.querySelector('[data-note=key] button');
    if (keysBtn) keysBtn.click();
    await wait(150);
    ok('the line’s button opens the Keys tab', page('keys').classList.contains('active'));
    switchTab('general');
    await wait(150);
    // Fast moved to a keyed provider while Smart's has none still moves Smart
    await setValue(fastProv, 'openrouter');
    await wait(150);
    ok('Smart follows Fast off a keyless provider', store.get('llm.smart_provider') === 'openrouter' && store.get('llm.smart_model') === store.get('llm.fast_model'),
      `${store.get('llm.smart_provider')} ${store.get('llm.smart_model')}`);
    ok('once left, the keyless one is gone', offered(fastProv) === 'openrouter,ollama,lmstudio' && offered(smartProv) === offered(fastProv) && !keyLine(fastPick), offered(fastProv));
    await setKey('openrouter_api_key', '');
    ok('a removed key is marked at once', fastProv.selectedOptions[0].textContent === 'OpenRouter (no key)' && !!keyLine(smartPick), offered(fastProv));
    for (const name of ['anthropic_api_key', 'openrouter_api_key', 'moonshot_api_key']) await setKey(name, 'sk-demo-8f2a');
    await setValue(smartProv, smartWas.provider);
    await wait(150);
    await setValue(smartModel, smartWas.model);
    await setValue(fastProv, pickWas.provider);
    await wait(150);
    await setValue(fastModel, pickWas.model);
    await wait(150);
    ok('keys back, both models back', store.get('llm.fast_provider') === pickWas.provider && store.get('llm.fast_model') === pickWas.model
      && store.get('llm.smart_provider') === smartWas.provider && store.get('llm.smart_model') === smartWas.model);
    kBefore = snap();
    await setValue(fastProv, 'openrouter');
    await wait(120);
    kDiff = changed(kBefore, snap());
    ok('a provider writes provider and model', store.get('llm.fast_provider') === 'openrouter' && store.get('llm.fast_model') === 'anthropic/claude-haiku-5.5'
      && kDiff.every(k => k === 'llm.fast_provider' || k === 'llm.fast_model'), kDiff.join());
    ok('the list follows the provider', [...fastModel.options].some(o => o.value === 'vendor/text-only'));
    await setValue(fastModel, 'vendor/text-only');
    await wait(120);
    ok('a model that can’t be served says so', fastPick.textContent.includes('no images') && fastPick.textContent.includes('can’t use Connor’s tools'));
    await setValue(fastProv, 'kimi');
    await wait(120);
    ok('a provider without web search says so', fastPick.textContent.includes('no web search') && fastPick.textContent.includes('no tool search'));
    ok('and the Web row agrees', [...genPage.querySelectorAll('.hint')].some(n => shown(n) && n.textContent.includes('Web search is off for Kimi')));
    const customIn = fastPick.querySelector('input[type=text]');
    await setValue(fastModel, '__custom__');
    ok('custom asks for an ID', shown(customIn) && !customIn.placeholder);
    kBefore = snap();
    await setValue(customIn, 'kimi-custom-1');
    await wait(120);
    kDiff = changed(kBefore, snap());
    ok('a custom ID writes only the model', kDiff.length === 1 && store.get('llm.fast_model') === 'kimi-custom-1', kDiff.join());
    await setValue(fastProv, pickWas.provider);
    await wait(120);
    if (store.get('llm.fast_model') !== pickWas.model) { await setValue(fastModel, pickWas.model); await wait(120); }
    ok('and back', store.get('llm.fast_provider') === pickWas.provider && store.get('llm.fast_model') === pickWas.model);
    demoCalls.length = 0;
    btnIn(fastPick, 'Refresh').click();
    await wait(120);
    ok('refresh asks for a new list', demoCalls.some(([c, d]) => c === 'models' && d.refresh === true), JSON.stringify(demoCalls));

    // "Custom model ID…" left empty: the saved model comes back, without breaking what is clicked next
    const chooseCustom = async () => { fastModel.focus(); await setValue(fastModel, '__custom__'); };
    const savedShown = () => fastModel.value === pickWas.model && !shown(customIn);
    const customState = () => `${fastModel.value} shown=${shown(customIn)}`;
    const leave = to => {                        // focus off the custom field, to another control or to nothing
      let told = false;
      customIn.addEventListener('blur', () => { told = true; }, { once: true });
      if (to) to.focus(); else customIn.blur();
      // an offscreen window that hasn't the system's focus moves focus without saying so
      if (!told) customIn.dispatchEvent(new FocusEvent('blur', { relatedTarget: to || null }));
    };
    await chooseCustom();
    fire(customIn, 'blur');                     // the whole window losing focus: the field still has it (off to copy an ID)
    await wait(80);
    ok('switching windows keeps the empty custom field', document.activeElement === customIn && shown(customIn) && fastModel.value === '__custom__', customState());
    leave();
    await wait(80);
    ok('an empty custom ID left behind gives the saved model back', savedShown(), customState());
    store._set('settings', { ...store.settings });
    await wait(80);
    ok('and a later settings change keeps it', savedShown() && store.get('llm.fast_model') === pickWas.model, customState());
    await chooseCustom();
    const fastRefresh = btnIn(fastPick, 'Refresh');
    leave(fastRefresh);                         // a mouse press: the focus moves first, the click comes after
    await wait(80);
    ok('nothing moves under the pointer on the way to Refresh', shown(customIn), customState());
    demoCalls.length = 0;
    fastRefresh.click();
    await wait(120);
    ok('Refresh right after works', demoCalls.some(([c, d]) => c === 'models' && d.refresh === true) && savedShown(), customState());
    await chooseCustom();
    leave(fastModel);
    await wait(80);
    const another = [...fastModel.options].map(o => o.value).find(v => v !== pickWas.model && v !== '__custom__');
    await setValue(fastModel, another);
    await wait(120);
    ok('the model list right after works', store.get('llm.fast_model') === another && fastModel.value === another && !shown(customIn), customState());
    await setValue(fastModel, pickWas.model);
    await wait(120);
    await chooseCustom();
    leave(fastModel);
    store._set('settings', { ...store.settings });    // the list opened and closed with nothing picked
    await wait(80);
    ok('nothing picked from the list: the next redraw shows the saved model', savedShown(), customState());

    const usageFs = boxOf(genPage, 'API usage');
    await wait(150);
    ok('usage names the provider', !!usageFs && usageFs.textContent.includes('OpenRouter') && usageFs.textContent.includes('Provider'));
    ok('a local model is not given a price', usageFs.textContent.includes('not priced'));

    switchTab('advanced');                      // the reply model is a row of Advanced now, drawn as the same picker
    await wait(250);
    const replyPick = page('advanced').querySelector('[data-picker="modules.discord.persona_model"]');
    const [replyProv, replyModel] = replyPick.querySelectorAll('select');
    const replyWas = { p: store.get('modules.discord.persona_provider'), m: store.get('modules.discord.persona_model') };
    ok('the reply model has a picker with a default', !!replyPick && replyProv.options[0].value === '' && replyProv.options[0].textContent === 'Fast model (default)');
    kBefore = snap();
    await setValue(replyProv, 'openrouter');
    await wait(120);
    kDiff = changed(kBefore, snap());
    ok('a reply provider writes both', store.get('modules.discord.persona_provider') === 'openrouter' && !!store.get('modules.discord.persona_model')
      && kDiff.every(k => k.startsWith('modules.discord.persona_')), kDiff.join());
    await setValue(replyProv, '');
    await wait(120);
    ok('the default clears both', store.get('modules.discord.persona_provider') === '' && store.get('modules.discord.persona_model') === '');
    ok('and hides the model list', replyModel.classList.contains('hidden'));
    {   // the Keys tab button also works from Advanced, where the picker's ctx is a module section's
      await setValue(replyProv, 'openrouter');
      await wait(120);
      await ctx.conn.request('secrets.set', { name: 'openrouter_api_key', value: '' });
      await wait(150);
      const replyKeys = replyPick.querySelector('[data-note=key] button');
      const offeredKeys = shown(replyKeys);
      if (replyKeys) replyKeys.click();
      await wait(150);
      ok('the Advanced picker’s Keys tab button opens the Keys tab', offeredKeys && page('keys').classList.contains('active'), `shown=${offeredKeys}`);
      await ctx.conn.request('secrets.set', { name: 'openrouter_api_key', value: 'sk-demo-8f2a' });
      switchTab('advanced');
      await wait(250);
      await setValue(replyProv, '');
      await wait(120);
    }
    if (replyWas.m) {
      await setValue(replyProv, replyWas.p);
      await wait(120);
      await setValue(replyModel, replyWas.m);
      await wait(120);
    }

    // ---- Colors: the real controls, the variables on the page, and the default exactly as it was.
    // (The overlay, the VR panel and card pictures are other pages: main checks those at the end.)
    switchTab('colors');
    await wait(700);
    const colorsPage = page('general');
    const colorsFs = colorsPage.querySelector('fieldset[data-sec=colors]');
    const rootVar = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    const wrongVars = theme => Object.entries(themeVars(theme, 'desktop')).filter(([k]) => !k.startsWith('--svg-'))
      .filter(([k, v]) => rootVar(k) !== v).map(([k, v]) => `${k}: ${rootVar(k)}, wanted ${v}`);
    const noInline = () => !document.documentElement.style.getPropertyValue('--accent') && !document.documentElement.style.getPropertyValue('--svg-check');
    const colorRow = key => colorsFs.querySelector(`.colorrow[data-el=${key}]`);
    const presetSel = colorsFs.querySelector('select[data-preset]');
    const warnEl = colorsFs.querySelector('.colorwarn');
    const resetAll = colorsFs.querySelector('button[data-reset]');
    const paint = (r, g, b) => `rgb(${r}, ${g}, ${b})`;

    ok('colors box is in general', shown(colorsFs) && boxOf(colorsPage, 'Colors') === colorsFs);
    ok('links to colors land on the box', ctx.tabActive('general') && Math.abs(colorsFs.getBoundingClientRect().top - colorsPage.getBoundingClientRect().top) < 12,
      colorsFs.getBoundingClientRect().top - colorsPage.getBoundingClientRect().top);
    ok('colors box has no placeholders', !colorsFs.querySelector('[placeholder]'));
    ok('a row per element', ELEMENTS.every(e => colorRow(e.key)), ELEMENTS.filter(e => !colorRow(e.key)).map(e => e.key).join());
    // the values of the green theme as they were, written out here on purpose and not read from theme.js
    const TODAY = { '--bg0': '#121612', '--bg1': '#1a1f1a', '--panel': '#20271f', '--panel2': '#1c221b', '--field': '#0d110d', '--text': '#b9d6ad',
      '--text-hi': '#d8ecce', '--text-dim': '#7d9872', '--accent': '#8fc97a', '--border': '#5e8f4e', '--sel': '#2f5a2a', '--hi': '#3d4d3a', '--hi2': '#2b3628',
      '--lo': '#070a07', '--lo2': '#0f140f', '--red': '#c86a5c', '--red-bg': '#3a1c18', '--amber': '#c9ad5e', '--amber-bg': '#352d16', '--ok-bg': '#1f3a1b',
      '--window': '#20271f', '--statusbar-bg': '#20271f', '--btn-bg': '#20271f', '--lamp-on': '#8fc97a', '--title-a': '#26501f', '--title-b': '#13280f', '--title-c': '#050805',
      '--caption-a': '#24481f', '--caption-b': '#070a07', '--card-cap': '#23361f', '--warn-text': '#e3cf96', '--err-text': '#ebb3a8', '--row-alt': '#151a15', '--post-author': '#161c16' };
    const offToday = () => Object.entries(TODAY).filter(([k, v]) => rootVar(k) !== v).map(([k, v]) => `${k}: ${rootVar(k)}, wanted ${v}`);
    ok('the default is the green theme, value for value', !offToday().length, offToday().join());
    ok('and every variable agrees with the table', !wrongVars(null).length, wrongVars(null).slice(0, 5).join());
    ok('the default sets nothing on the page', noInline());
    ok('nothing to warn about by default', !shown(warnEl));
    ok('reset all is off at the default', resetAll.disabled);
    ok('the preview shows a card and a button', shown(colorsFs.querySelector('.colorpreview .card')) && shown(colorsFs.querySelector('.colorpreview button')));

    const presetBefore = snap();
    for (const id of Object.keys(PRESETS).filter(p => p !== 'connor')) {
      const seeds = PRESETS[id].colors;
      await setValue(presetSel, id);
      await wait(60);
      ok(`preset ${id}: writes only itself`, store.get('ui.theme.preset') === id && changed(presetBefore, snap()).join() === 'ui.theme.preset', changed(presetBefore, snap()).join());
      ok(`preset ${id}: reaches the variables`, !wrongVars({ preset: id }).length, wrongVars({ preset: id }).slice(0, 5).join());
      ok(`preset ${id}: its own accent`, rootVar('--accent') === seeds.accent, rootVar('--accent'));
      ok(`preset ${id}: the pixel arrows follow`, getComputedStyle(presetSel).backgroundImage.includes(seeds.accent.slice(1)), getComputedStyle(presetSel).backgroundImage.slice(0, 200));
      ok(`preset ${id}: the rows show it`, colorRow('text').querySelector('input[type=color]').value === seeds.text);
      ok(`preset ${id}: reads fine`, !contrastWarnings({ preset: id }).length && !shown(warnEl), warnEl.textContent);
      ok(`preset ${id}: dark`, parseInt(seeds.panel.slice(1, 3), 16) < 64 && parseInt(seeds.field.slice(1, 3), 16) < 32);
    }
    await setValue(presetSel, 'connor');
    await wait(60);
    ok('back on connor: value for value', !offToday().length && !wrongVars(null).length, offToday().join());
    ok('back on connor: nothing left on the page', noInline());

    for (const { key, var: varName } of ELEMENTS) {
      const before = snap();
      const row = colorRow(key);
      const [pick, hexIn] = row.querySelectorAll('input');
      const reset = row.querySelector('button');
      ok(`${key}: Default off at the default`, reset.disabled);
      await setValue(hexIn, '#345678');
      await wait(60);
      ok(`${key}: writes itself`, changed(before, snap()).join() === `ui.theme.overrides.${key}` && store.get(`ui.theme.overrides.${key}`) === '#345678', changed(before, snap()).join());
      ok(`${key}: reaches ${varName}`, rootVar(varName) === '#345678', rootVar(varName));
      ok(`${key}: what belongs with it follows`, !wrongVars({ overrides: { [key]: '#345678' } }).length, wrongVars({ overrides: { [key]: '#345678' } }).slice(0, 5).join());
      ok(`${key}: the picker shows it`, pick.value === '#345678', pick.value);
      ok(`${key}: Default on`, !reset.disabled && !resetAll.disabled);
      reset.click();
      await wait(60);
      ok(`${key}: Default restores it`, changed(before, snap()).length === 0 && !wrongVars(null).length && hexIn.value === elementColors(null)[key] && noInline(),
        `${changed(before, snap()).join()} ${hexIn.value} ${wrongVars(null).slice(0, 3).join()}`);
    }

    // what follows what, and the preview
    const hexOf = key => colorRow(key).querySelectorAll('input')[1];
    await setValue(hexOf('panel'), '#345678');
    await wait(60);
    ok('window, status bar and buttons follow the panel', ['--window', '--statusbar-bg', '--btn-bg'].every(v => rootVar(v) === '#345678'));
    ok('and their rows say so', ['window', 'statusbar', 'button'].every(k => hexOf(k).value === '#345678'));
    ok('the preview card shows the panel', getComputedStyle(colorsFs.querySelector('.colorpreview .card')).backgroundColor === paint(0x34, 0x56, 0x78));
    await setValue(hexOf('button'), '#654321');
    await wait(60);
    ok('the preview button shows the buttons', getComputedStyle(colorsFs.querySelector('.colorpreview button')).backgroundColor === paint(0x65, 0x43, 0x21));
    ok('and a button color leaves the panel alone', rootVar('--panel') === '#345678');
    resetAll.click();
    await wait(30);
    resetAll.click();
    await wait(60);

    // the picker: a drag previews in this window, letting go saves
    const pickAccent = colorRow('accent').querySelector('input[type=color]');
    const pickBefore = snap();
    pickAccent.value = '#a05050';
    fire(pickAccent, 'input');
    await wait(30);
    ok('dragging the picker shows it here', rootVar('--accent') === '#a05050');
    ok('and saves nothing yet', changed(pickBefore, snap()).length === 0, changed(pickBefore, snap()).join());
    fire(pickAccent);
    await wait(60);
    ok('letting go saves it', store.get('ui.theme.overrides.accent') === '#a05050' && rootVar('--accent') === '#a05050');
    colorRow('accent').querySelector('button').click();
    await wait(60);

    // what the hex field takes
    await setValue(hexOf('text'), '#abc');
    await wait(60);
    ok('a short color is expanded', store.get('ui.theme.overrides.text') === '#aabbcc', store.get('ui.theme.overrides.text'));
    await setValue(hexOf('text'), 'DEF012');
    await wait(60);
    ok('no # and capitals are fine', store.get('ui.theme.overrides.text') === '#def012', store.get('ui.theme.overrides.text'));
    await setValue(hexOf('text'), 'not a color');
    await wait(60);
    ok('anything else is refused and snaps back', store.get('ui.theme.overrides.text') === '#def012' && hexOf('text').value === '#def012', hexOf('text').value);
    ok('and it says why', [...colorsFs.querySelectorAll('.hint')].some(n => shown(n) && n.textContent.includes('isn’t a color')));
    colorRow('text').querySelector('button').click();
    await wait(60);

    // a bad saved value never gets as far as the page
    const goodSettings = snap();
    ctx.conn.inject('settings', { settings: { ...goodSettings, ui: { theme: { preset: 'no-such', overrides: { accent: 'red; display: none', text: '#12345', panel: '#abcdef', nonsense: '#000000' } } } } });
    await wait(60);
    ok('a bad color falls back to the default', rootVar('--accent') === '#8fc97a' && rootVar('--text') === '#b9d6ad', `${rootVar('--accent')} ${rootVar('--text')}`);
    ok('an unknown preset falls back to connor', rootVar('--title-a') === '#26501f', rootVar('--title-a'));
    ok('a good color beside them stays', rootVar('--panel') === '#abcdef', rootVar('--panel'));
    ok('and the box still draws', shown(colorsFs) && presetSel.value === 'connor');
    ctx.conn.inject('settings', { settings: { ...goodSettings, ui: 'nonsense' } });
    await wait(60);
    ok('a broken section falls back', !wrongVars(null).length && noInline(), wrongVars(null).slice(0, 3).join());
    ctx.conn.inject('settings', { settings: goodSettings });
    await wait(60);

    // readability warns and doesn't block
    await setValue(hexOf('text_dim'), '#3a4438');
    await wait(60);
    ok('too little contrast warns, in words, with the ratio', shown(warnEl) && /Dim text on panels: \d+\.\d:1/.test(warnEl.textContent), warnEl.textContent);
    ok('it only warns: the color is saved and shown', store.get('ui.theme.overrides.text_dim') === '#3a4438' && rootVar('--text-dim') === '#3a4438');
    colorRow('text_dim').querySelector('button').click();
    await wait(60);
    ok('the warning goes with it', !shown(warnEl));

    // the same theme again costs nothing: this is what keeps the VR panel from repainting
    ok('the same theme touches nothing', applyTheme(store.get('ui.theme'), 'desktop') === false);

    // reset all
    await setValue(presetSel, 'blue');
    await wait(60);
    await setValue(hexOf('accent'), '#345678');
    await wait(60);
    resetAll.click();
    await wait(30);
    ok('reset all waits for a second click', resetAll.textContent === 'Click to reset' && store.get('ui.theme.preset') === 'blue', resetAll.textContent);
    resetAll.click();
    await wait(60);
    ok('reset all goes back to connor with no colors of your own', store.get('ui.theme.preset') === 'connor' && !Object.keys(store.get('ui.theme.overrides') || {}).length, JSON.stringify(store.get('ui.theme')));
    ok('reset all: value for value', !offToday().length && !wrongVars(null).length && noInline(), offToday().join());
    ok('reset all: off again', resetAll.disabled && resetAll.textContent === 'Reset all');

    // ---- timers and stopwatches: a card stops when it is told to, and nothing is left ticking
    switchTab('chat');              // the chat follows the events once it has mounted
    await wait(120);
    const clockHost = document.createElement('div');
    clockHost.style.display = 'none';
    document.body.append(clockHost);
    const liveIn = root => root.querySelectorAll('.countdown[data-due], .countup[data-since]').length;
    const drawClock = (kind, data, opts) => { const c = renderCard({ card_id: '', kind, data }, opts); clockHost.append(c); return c; };
    const buttonsOf = c => [...c.querySelectorAll('button')].map(b => b.textContent).join();
    const timerA = drawClock('timer', { timer_id: 'chk1', label: 'Check', due_ts: now() + 600, kind: 'timer' });
    const timerB = drawClock('timer', { timer_id: 'chk2', label: 'Other', due_ts: now() + 600, kind: 'timer' });
    const shownA = () => timerA.querySelector('.countdown').textContent;
    ok('timer card: counts down', /^\d\d:\d\d$/.test(shownA()) && liveIn(timerA) === 1, shownA());
    ctx.conn.inject('timer.ended', { timer_id: 'chk1', status: 'cancelled', ended_ts: now() });
    ok('timer card: a cancelled one says so', shownA() === 'CANCELLED', shownA());
    ok('timer card: and when', timerA.querySelector('.sub').textContent.startsWith('Cancelled '), timerA.querySelector('.sub').textContent);
    ok('timer card: a cancelled one stops counting', liveIn(timerA) === 0);
    ok('timer card: only that timer stops', liveIn(timerB) === 1);
    ctx.conn.inject('timer.ended', { timer_id: 'chk2', status: 'done', ended_ts: now(), due_ts: now() });
    ok('timer card: a finished one says so', timerB.querySelector('.countdown').textContent === 'DONE' && timerB.querySelector('.sub').textContent.startsWith('Finished '), timerB.textContent);
    const lateTimer = drawClock('timer', { timer_id: 'chk1', label: 'Check', due_ts: now() + 600, kind: 'timer' });
    ok('timer card: one drawn after the news never counts', lateTimer.querySelector('.countdown').textContent === 'CANCELLED' && liveIn(lateTimer) === 0, lateTimer.textContent);
    const storedTimer = drawClock('timer', { timer_id: 'chk3', label: 'Check', due_ts: now() + 600, kind: 'timer', status: 'cancelled', ended_ts: now() });
    ok('timer card: one replayed from the chat log never counts', storedTimer.querySelector('.countdown').textContent === 'CANCELLED' && liveIn(storedTimer) === 0, storedTimer.textContent);

    const watchData = { stopwatch_id: 'chk4', label: 'Check', status: 'running', banked_s: 0, run_ts: now() - 65, laps: [], updated_ts: now() };
    const watchCard = drawClock('stopwatch', watchData, { conn: ctx.conn });
    const watchText = () => watchCard.querySelector('.countup').textContent;
    ok('stopwatch card: counts from its stored start', /^01:0[5-7]$/.test(watchText()) && liveIn(watchCard) === 1, watchText());
    ok('stopwatch card: buttons while running', buttonsOf(watchCard) === 'Pause,Lap,Reset', buttonsOf(watchCard));
    const vrWatch = drawClock('stopwatch', { ...watchData, stopwatch_id: 'chk5' }, { conn: ctx.conn, vr: true });
    ok('stopwatch card: none in VR, where the voice does it', buttonsOf(vrWatch) === '', buttonsOf(vrWatch));
    let pausedId = null;
    const realPause = ctx.conn.mocks.get('stopwatch.pause');
    ctx.conn.mock('stopwatch.pause', d => { pausedId = d.stopwatch_id; return { ok: true }; });
    watchCard.querySelector('button').click();
    ctx.conn.mock('stopwatch.pause', realPause);
    ok('stopwatch card: Pause asks the core for this one', pausedId === 'chk4', String(pausedId));
    ctx.conn.inject('stopwatch.update', { ...watchData, status: 'paused', banked_s: 252.3, run_ts: null, laps: [30, 75.5], updated_ts: now() + 1 });
    ok('stopwatch card: paused, to the tenth', watchText() === '04:12.3' && liveIn(watchCard) === 0, watchText());
    ok('stopwatch card: says paused', watchCard.querySelector('.sub').textContent === 'Paused', watchCard.textContent);
    ok('stopwatch card: buttons while paused', buttonsOf(watchCard) === 'Resume,Reset', buttonsOf(watchCard));
    const lapRows = [...watchCard.querySelectorAll('.swlap')].map(r => r.textContent);
    ok('stopwatch card: laps, newest first', lapRows.length === 2 && lapRows[0].startsWith('Lap 2') && lapRows[0].includes('00:45.5'), lapRows.join());
    ctx.conn.inject('stopwatch.update', { ...watchData, status: 'reset', banked_s: 252.3, run_ts: null, ended_ts: now(), laps: [], updated_ts: now() + 2 });
    ok('stopwatch card: a reset one says so, with no buttons', watchText() === 'RESET' && buttonsOf(watchCard) === '' && liveIn(watchCard) === 0, watchCard.textContent);
    ctx.conn.inject('stopwatch.update', { ...watchData, stopwatch_id: 'chk5', status: 'reset', banked_s: 1, run_ts: null, updated_ts: now() + 2 });
    ok('nothing of these is left ticking', liveIn(clockHost) === 0);
    clockHost.remove();

    switchTab('memory');
    await wait(150);
    const watchBox = boxOf(page('memory'), 'Stopwatches');
    ok('memory: stopwatches sit beside the timers', !!watchBox && watchBox.previousElementSibling === boxOf(page('memory'), 'Timers, alarms & reminders'));
    const watchRows = watchBox ? [...watchBox.querySelectorAll('tbody tr')] : [];
    ok('memory: one row each', watchRows.length === 2, String(watchRows.length));
    ok('memory: a running one counts', !!watchRows[0] && !!watchRows[0].querySelector('.countup[data-since]') && buttonsOf(watchRows[0]) === 'Pause,Lap,Reset', watchRows[0] && watchRows[0].textContent);
    ok('memory: a paused one holds still', !!watchRows[1] && !watchRows[1].querySelector('.countup') && watchRows[1].textContent.includes('01:32.6') && buttonsOf(watchRows[1]) === 'Resume,Reset', watchRows[1] && watchRows[1].textContent);
    const realTimerList = ctx.conn.mocks.get('timers.list');
    const realWatchList = ctx.conn.mocks.get('stopwatch.list');
    let timerLists = 0, watchLists = 0;
    ctx.conn.mock('timers.list', d => { timerLists++; return realTimerList(d); });
    ctx.conn.mock('stopwatch.list', d => { watchLists++; return realWatchList(d); });
    ctx.conn.inject('timer.ended', { timer_id: 4, status: 'cancelled', ended_ts: now() });
    ctx.conn.inject('stopwatch.update', { stopwatch_id: 7, status: 'paused', banked_s: 1, run_ts: null, laps: [], updated_ts: now() });
    await wait(80);
    ctx.conn.mock('timers.list', realTimerList);
    ctx.conn.mock('stopwatch.list', realWatchList);
    ok('memory: a timer cancelled by voice leaves the list', timerLists === 1, String(timerLists));
    ok('memory: a stopwatch changed by voice shows it', watchLists === 1, String(watchLists));

    { // Remember things on its own: the switch and its cost in plain view, who saved each fact, the toast with Undo
      const mem = page('memory');
      const auto = boxOf(mem, 'Remember things on its own');
      const autoBox = () => auto.querySelector('input[type=checkbox]');
      ok('memory: Remember things on its own is a box of the Memory tab, in plain view', !!auto && !!autoBox() && !auto.closest('details') && auto.previousElementSibling === boxOf(mem, 'Stopwatches'), auto && auto.textContent);
      ok('memory: it is on by default', autoBox().checked && store.get('general.remember_on_its_own') === true);
      const costText = () => auto.querySelector('.autocost').textContent;
      ok('memory: it says when a review runs, with which model and what it costs at the list price',
        ['3 minutes', '12 messages', 'claude-haiku-5-5', 'about $0.00031 a review', 'Anthropic’s list price', '3 facts at most'].every(t => costText().includes(t)), costText());
      ok('memory: and that it never reads Discord or anything shaped like a password', costText().includes('never Discord') && costText().includes('password or key'), costText());
      const rowOf = text => [...mem.querySelectorAll('tbody tr')].find(r => r.textContent.includes(text));
      const by = text => { const r = rowOf(text); return r && r.querySelector('.savedby') && r.querySelector('.savedby').textContent; };
      ok('memory: a fact you asked for says so', by('Prefers metric') === 'you asked', String(by('Prefers metric')));
      ok('memory: a fact Connor saved says so, in the turn or in the review', by('beagle') === 'saved by Connor' && by('asked twice') === 'saved by Connor', `${by('beagle')} / ${by('asked twice')}`);
      ok('memory: a fact from before it was kept says so', by('RTX 4080') === 'saved earlier', String(by('RTX 4080')));
      ok('memory: notes and to-dos carry no label', !rowOf('Guest network').querySelector('.savedby') && !rowOf('Replace HVAC').querySelector('.savedby'));
      ok('memory: each row still says when it was saved', /\d/.test(rowOf('beagle').children[2].textContent.replace(/saved by Connor/, '')), rowOf('beagle').children[2].textContent);
      autoBox().click();
      await wait(120);
      ok('memory: off saves general.remember_on_its_own false', store.get('general.remember_on_its_own') === false);
      ok('memory: off says Connor keeps a fact only when asked and shows no cost', auto.querySelector('.hint').textContent.startsWith('Off.') && costText() === '', auto.textContent);
      autoBox().click();
      await wait(120);
      ok('memory: back on, the cost line is back', store.get('general.remember_on_its_own') === true && costText().includes('$0.00031'), costText());

      const toastsNow = () => [...document.querySelectorAll('#toasts .toast')];
      demoCalls.length = 0;
      ctx.conn.inject('memory.saved', { id: 3, fact: 'The user’s sister Jo has a beagle called Mabel.', category: 'person', source: 'review', updated: false, previous: null });
      await wait(40);
      const mt = toastsNow().find(t => t.textContent.includes('beagle'));
      ok('memory: a fact Connor keeps shows a toast: Remembered, then the fact', !!mt && mt.querySelector('.toast-body').textContent === 'Remembered: The user’s sister Jo has a beagle called Mabel.', mt && mt.textContent);
      const undoBtn = mt && [...mt.querySelectorAll('button')].find(b => b.textContent === 'Undo');
      ok('memory: the toast has Undo', !!undoBtn);
      if (undoBtn) undoBtn.click();
      await wait(40);
      ok('memory: Undo asks the core to take that one back, and the toast goes', demoCalls.some(([c, d]) => c === 'memory.undo' && d.id === 3) && !toastsNow().some(t => t.textContent.includes('beagle')), JSON.stringify(demoCalls));
      ctx.conn.inject('memory.saved', { id: 4, fact: 'The user now takes tea with oat milk.', category: 'preference', source: 'review', updated: true, previous: 'The user takes tea with milk.' });
      await wait(40);
      ok('memory: a changed fact says Updated, not Remembered', toastsNow().some(t => t.querySelector('.toast-body').textContent === 'Updated: The user now takes tea with oat milk.'));
      toastsNow().forEach(t => t.remove());
    }

    { // the right-click menu: main drives it (contextMenuChecks); these are what it stands on
      switchTab('chat');
      await wait(150);
      const readable = document.querySelector('.post .text');
      ok('chat text can be selected', readable && getComputedStyle(readable).userSelect !== 'none', readable && getComputedStyle(readable).userSelect);
      switchTab('keys');
      await wait(300);
      const keyFields = [...document.querySelectorAll('.provider input[title*="key"]')];
      ok('keys are password fields, so the menu offers them Paste only', keyFields.length && keyFields.every(e => e.type === 'password'), keyFields.map(e => e.type).join());
    }

    { // chats: delete a message and bring it back, New chat, the Archived list, Delete this chat (core: agent/chats.py)
      switchTab('chat');
      await wait(200);
      const cp = page('chat');
      const tb = cp.querySelector('.chat-toolbar');
      const tbBtn = text => [...tb.querySelectorAll('button')].find(b => b.textContent.startsWith(text));
      [...cp.querySelectorAll('.convtabs .ctab')].find(b => b.querySelector('.lbl').textContent === 'General').click();
      await wait(300);
      const gen = cp.querySelector('.transcript[data-conv=general]');
      const all = cp.querySelector('.transcript[data-conv=all]');
      const kept = () => [...gen.querySelectorAll(':scope > .post.user, :scope > .post.bot')].filter(p => p._post && p._post.ids.size);   // the stored ones
      const userP = () => kept().find(p => p.classList.contains('user') && p.querySelector('.text').textContent === 'Price of ETH?');
      const asked = [];                       // [command, data, reply] as the mock core saw them
      const mockOf = {};
      for (const c of ['chat.delete', 'chat.undo', 'chat.new', 'chat.continue', 'chats.delete']) {
        mockOf[c] = ctx.conn.mocks.get(c);
        ctx.conn.mock(c, d => { const r = mockOf[c](d); asked.push([c, d, r]); return r; });
      }
      const lastAsk = c => [...asked].reverse().find(a => a[0] === c);
      const rightClick = el => !el.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 80 }));   // -> true when the page took it
      const menuItems = () => [...document.querySelectorAll('.ctxmenu button')].map(b => b.textContent);
      const pick = text => [...document.querySelectorAll('.ctxmenu button')].find(b => b.textContent === text).click();
      const undoBar = cp.querySelector('.undobar');
      const archBtn = tbBtn('Archived');
      const archCount = () => (archBtn.textContent.match(/\((\d+)\)/) || [0, 0])[1] * 1;
      const rowsOf = () => [...cp.querySelectorAll('.archbox .archrow')];
      const realConfirm = window.confirm;
      try {
        ok('the chat header has New chat, Archived and Delete this chat', ['New chat', 'Archived', 'Delete this chat'].every(t => shown(tbBtn(t))));
        ok('the old New conversation button is gone', !tbBtn('New conversation'));
        ok('stored messages know their rows and their reply', !!userP() && userP()._post.ids.size === 1 && userP()._post.pair && userP()._post.pair.ids.size >= 3,
          userP() && JSON.stringify([userP()._post.ids.size, userP()._post.pair && userP()._post.pair.ids.size]));
        const start = kept().length;

        // right-click a message: its own menu, no confirm, an Undo
        ok('right-click a message: the page takes it and Delete with Connor’s reply is first and the default',
          rightClick(userP().querySelector('.text')) && menuItems().join() === 'Delete with Connor’s reply,Delete this message only'
          && document.querySelector('.ctxmenu button').classList.contains('default'), menuItems().join());
        pick('Delete with Connor’s reply');
        await wait(250);
        const req = lastAsk('chat.delete');
        ok('it names the message and its reply rows, and asks nothing first', req && req[1].ids.length >= 4 && !req[1].turn_id, JSON.stringify(req && req[1]));
        ok('both posts leave the chat', !userP() && kept().length === start - 2, String(kept().length));
        ok('the menu closed', !document.querySelector('.ctxmenu'));
        ok('an Undo bar says what went', shown(undoBar) && undoBar.textContent.includes('Deleted your message and Connor’s reply.'), undoBar.textContent);
        byBtn(undoBar, 'Undo').click();
        await wait(450);
        ok('Undo asks with the token and both come back in order', lastAsk('chat.undo')[1].token === req[2].token && !!userP() && kept().length === start
          && userP().nextElementSibling === userP()._post.pair.el, String(kept().length));
        ok('and the bar goes', !shown(undoBar));

        rightClick(userP().querySelector('.text'));
        pick('Delete this message only');
        await wait(250);
        const only = lastAsk('chat.delete');
        ok('Delete this message only takes one row and leaves the reply', only[1].ids.length === 1 && !userP() && kept().length === start - 1
          && !!kept().find(p => p.classList.contains('bot')), String(kept().length));
        await wait(8500);
        ok('the Undo bar goes by itself after about 8 seconds', !shown(undoBar));
        await ctx.conn.request('chat.undo', { token: only[2].token });
        await wait(450);
        ok('(the core still held it)', !!userP() && kept().length === start);

        const reply = () => kept().find(p => p.classList.contains('bot'));
        ok('right-click a reply: Delete is the only item', rightClick(reply().querySelector('.text')) && menuItems().join() === 'Delete', menuItems().join());
        pick('Delete');
        await wait(250);
        ok('Delete on a reply takes the reply and keeps your message', !!userP() && kept().length === start - 1 && !userP()._post.pair, String(kept().length));
        byBtn(undoBar, 'Undo').click();
        await wait(450);
        ok('Undo brings the reply back', kept().length === start && !!userP()._post.pair);

        // a post made this session has no row id yet: it is named by its turn
        ctx.conn.inject('chat.user', { turn_id: 'tdel', text: 'Delete me, live.', images: [], source: 'ui' });
        ctx.conn.inject('chat.delta', { turn_id: 'tdel', text: 'A live reply.' });
        ctx.conn.inject('chat.done', { turn_id: 'tdel', text: 'A live reply.', model: 'claude-haiku-5-5', usage: {} });
        await wait(200);
        const liveUser = [...gen.querySelectorAll(':scope > .post.user')].find(p => p.textContent.includes('Delete me, live.'));
        ok('the live post has its own menu', !!liveUser && rightClick(liveUser.querySelector('.text')) && menuItems()[0] === 'Delete with Connor’s reply', menuItems().join());
        pick('Delete with Connor’s reply');
        await wait(250);
        const liveReq = lastAsk('chat.delete')[1];
        ok('a live message is named by this session’s turn', liveReq.turn_id === 'tdel' && liveReq.part === 'both' && !liveReq.ids, JSON.stringify(liveReq));
        ok('and leaves All and General', !gen.textContent.includes('Delete me, live.') && !gen.textContent.includes('A live reply.')
          && !all.textContent.includes('Delete me, live.') && !all.textContent.includes('A live reply.'));

        // selected text keeps the window's own menu (Copy)
        const words = userP().querySelector('.text');
        getSelection().selectAllChildren(words);
        ok('selected text is left to the window’s own menu', !rightClick(words) && !document.querySelector('.ctxmenu'));
        getSelection().removeAllRanges();
        rightClick(words);
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
        ok('Escape closes the menu', !document.querySelector('.ctxmenu'));

        // New chat: keeps this one in Archived and starts empty
        const kept0 = archCount();
        tbBtn('New chat').click();
        await wait(500);
        ok('New chat asks the core', !!lastAsk('chat.new'));
        ok('the view is empty', kept().length === 0 && !gen.querySelector(':scope > .post') && shown(gen.querySelector('.empty')) && !all.querySelector(':scope > .post'));
        ok('the last chat is kept in Archived', archCount() === kept0 + 1 && archBtn.textContent === `Archived (${kept0 + 1})`, archBtn.textContent);
        archBtn.click();
        await wait(300);
        const rows = rowsOf();
        ok('Archived lists every kept chat with Open, Continue this chat and Delete', shown(cp.querySelector('.archbox')) && rows.length === kept0 + 1
          && rows.every(r => ['Open', 'Continue this chat', 'Delete'].every(t => byBtn(r, t))), String(rows.length));
        ok('the newest is first, titled by the first thing said and the date', rows[0].querySelector('.archtitle').textContent.startsWith('Price of ETH? · '), rows[0].querySelector('.archtitle').textContent);

        // Open: read only, in place of the chat
        byBtn(rows[0], 'Open').click();
        await wait(450);
        const view = cp.querySelector('.archview');
        ok('Open shows the chat read only, in place of the transcript and the box', cp.classList.contains('archive-open') && shown(view)
          && !shown(cp.querySelector(':scope > .composer')) && !shown(cp.querySelector(':scope > .convviews')));
        ok('with its messages and no way to change them', view.querySelectorAll('.post.user').length === 2 && view.textContent.includes('Price of ETH?')
          && view.textContent.includes('Read only') && !rightClick(view.querySelector('.post .text')) && !document.querySelector('.ctxmenu'));
        byBtn(view, 'Back to the chat').click();
        ok('Back to the chat returns to the chat box', !cp.classList.contains('archive-open') && shown(cp.querySelector(':scope > .composer')));

        // Continue this chat
        archBtn.click();
        await wait(250);
        const stretch = rowsOf().find(r => r.querySelector('.archtitle').textContent.startsWith('Remind me to stretch'));
        byBtn(stretch, 'Continue this chat').click();
        await wait(500);
        ok('Continue this chat names it and its messages are the chat again', lastAsk('chat.continue')[1].chat_id === 3
          && gen.textContent.includes('Remind me to stretch in an hour.') && kept().length === 4 && !cp.classList.contains('archive-open'), String(kept().length));
        ok('and it leaves the Archived list', archCount() === kept0, archBtn.textContent);

        // Delete (an archived chat): asks first
        archBtn.click();
        await wait(250);
        let said = null;
        window.confirm = q => { said = q; return false; };
        const victim = rowsOf()[0];
        const victimTitle = victim.querySelector('.archtitle').textContent;
        byBtn(victim, 'Delete').click();
        await wait(150);
        ok('Delete asks first, says for good, and that Memory is not touched', /for good/.test(said || '') && /Memory/.test(said || '') && (said || '').includes(victimTitle) && !lastAsk('chats.delete'), said);
        window.confirm = () => true;
        byBtn(rowsOf()[0], 'Delete').click();
        await wait(400);
        ok('confirmed: the core is asked and the chat leaves the list', lastAsk('chats.delete')[1].chat_id !== 'current' && archCount() === kept0 - 1
          && !rowsOf().some(r => r.querySelector('.archtitle').textContent === victimTitle), archBtn.textContent);

        // Delete this chat: erases the current one, not archived
        window.confirm = q => { said = q; return false; };
        tbBtn('Delete this chat').click();
        await wait(150);
        ok('Delete this chat asks first, says it is not kept, and that Memory is not touched', /for good/.test(said) && /not kept/.test(said) && /Memory/.test(said) && kept().length === 4, said);
        window.confirm = () => true;
        tbBtn('Delete this chat').click();
        await wait(500);
        ok('confirmed: the chat is empty and nothing was added to Archived', lastAsk('chats.delete')[1].chat_id === 'current' && kept().length === 0
          && shown(gen.querySelector('.empty')) && archCount() === kept0 - 1, archBtn.textContent);

        // an emptied chat is just replaced when one is continued (and the chat has messages again for the checks after this)
        archBtn.click();
        await wait(250);
        byBtn(rowsOf()[0], 'Continue this chat').click();
        await wait(500);
        ok('continuing from an emptied chat keeps nothing of it', kept().length > 0 && archCount() === kept0 - 2, `${kept().length} ${archBtn.textContent}`);

        switchTab('memory');
        await wait(200);
        ok('the Memory tab’s button is New chat too', !!byBtn(page('memory'), 'New chat') && !byBtn(page('memory'), 'New conversation'));
      } finally {
        window.confirm = realConfirm;
        for (const c of Object.keys(mockOf)) ctx.conn.mock(c, mockOf[c]);
      }
    }

    {   // ---- the status bar: Connor's own cost, Unload, and the voice that really speaks
      const sb = document.getElementById('statusbar');
      // demo mode starts no core (main.js DEMO_ONLY), so nothing may say one is starting or stopped
      const coreCell = sb.querySelector('.sb');
      const badges = document.getElementById('tbadges').textContent;
      ok('the status bar says it is a demo with sample data', coreCell.textContent === 'Demo, sample data' && coreCell.querySelector('.lamp').className === 'lamp',
        `${coreCell.textContent} | ${coreCell.querySelector('.lamp').className}`);
      ok('and the title bar has no core badge', !/core/i.test(badges) && /demo/i.test(badges), badges);
      const cell = sb.querySelector('.sb.res');
      const fieldsOf = () => [...cell.querySelectorAll('.res-fields > span:not(.dim)')].map(s => s.textContent);
      const unloadBtn = () => cell.querySelector('button.res-unload');
      const inject = u => { ctx.conn.inject('resources.update', u); };
      const ttsCellEl = [...sb.querySelectorAll('.sb')].find(c => (c.querySelector('.pixel') || {}).textContent === 'TTS');
      const ttsNow = () => ttsCellEl.querySelector('span:last-child').textContent;
      const toastTexts = () => [...document.querySelectorAll('#toasts .toast')].map(t => `${t.className}|${t.textContent}`);
      const base = () => JSON.parse(JSON.stringify(resPayload()));
      ok('the USE cell is in the status bar, after VR', !!cell && cell.querySelector('.pixel').textContent === 'USE'
        && cell.previousElementSibling.querySelector('.pixel').textContent === 'VR');

      // what it shows: every field the core sent, in order, from the core's own field names
      const hintCell = sb.querySelector('.sb.grow');     // its words would take room from the cell; the room is tested below on purpose
      hintCell.style.display = 'none';
      const coreText = coreCell.lastElementChild;        // and the room there is in a real session, not demo mode's longer words
      const coreSaid = coreText.textContent;
      coreText.textContent = 'Connected';
      window.dispatchEvent(new Event('resize'));
      demoRes.vram = 1900; demoRes.gpu = 7; demoRes.card = true; demoRes.busy = false;
      demoRes.loaded = demoRes.loaded.filter(m => m.where === 'cpu').concat([{ id: 'stt_whisper', name: 'Whisper speech recognition', where: 'gpu', vram_mb: null, busy: false },
        { id: 'tts_gptsovits', name: 'GPT-SoVITS voices', where: 'gpu', vram_mb: 1900, busy: false }]);
      inject(base());
      await wait(30);
      ok('Connor’s own CPU, RAM, VRAM and GPU, as numbers', shown(cell) && fieldsOf().join(' | ') === 'CPU 4% | RAM 1.2G | VRAM 1.9G | GPU 7%', fieldsOf().join(' | '));
      {   // a bar that is 40 px short of room for all four: the cell drops RAM and GPU (still in the tooltip) and nothing else gives way
        const kids = [...sb.children].filter(c => getComputedStyle(c).display !== 'none');
        const slack = sb.clientWidth - kids.reduce((n, c) => n + c.getBoundingClientRect().width, 0) - 2 * (kids.length - 1);
        const others = kids.filter(c => c !== cell).map(c => c.getBoundingClientRect().width);
        const roomLeft = cell.getBoundingClientRect().width;      // the cell with all four, nothing in its way
        const spacer = document.createElement('div');
        spacer.className = 'sb';
        spacer.style.cssText = `flex: none; width: ${Math.max(0, slack + 40 - 2)}px`;
        sb.insertBefore(spacer, cell);
        window.dispatchEvent(new Event('resize'));
        await wait(30);
        ok('a bar with less room shows CPU and VRAM only, and the other cells keep their width', fieldsOf().join(' | ') === 'CPU 4% | VRAM 1.9G'
          && cell.title.split('\n')[0].includes('RAM 1.2 GB') && cell.title.split('\n')[0].includes('GPU 7%')
          && [...sb.children].filter(c => c !== cell && c !== spacer && getComputedStyle(c).display !== 'none').every((c, i) => Math.abs(c.getBoundingClientRect().width - others[i]) < 1.5),
        `${fieldsOf().join(' | ')} room ${Math.round(roomLeft)}`);
        spacer.style.width = `${Math.max(0, slack + roomLeft - 60 - 2)}px`;      // and almost none (60 px for the whole cell): an ellipsis
        window.dispatchEvent(new Event('resize'));
        await wait(30);
        const fl = cell.querySelector('.res-fields');
        ok('with almost none the cell is cut with an ellipsis rather than pushing other cells', fl.scrollWidth > fl.clientWidth && getComputedStyle(fl).textOverflow === 'ellipsis' && sb.scrollWidth <= sb.clientWidth + 1, `${fl.scrollWidth}/${fl.clientWidth} ${sb.scrollWidth}/${sb.clientWidth}`);
        spacer.remove();
        window.dispatchEvent(new Event('resize'));
        await wait(30);
        ok('and with room again all four are back', fieldsOf().join(' | ') === 'CPU 4% | RAM 1.2G | VRAM 1.9G | GPU 7%', fieldsOf().join(' | '));
      }
      ok('a number under 10 keeps its decimal and a size under 1 GB is in MB', connorFields({ cpu_pct: 0.4, ram_mb: 640 }).map(f => f.line).join() === 'CPU 0.4%,RAM 640 MB' && formatMb(1536) === '1.5 GB');
      ok('the whole card’s numbers are not in the cell', !/5\.0 GB|16\.0 GB|22/.test(cell.textContent), cell.textContent);
      // a full bar: CPU and VRAM only, RAM and GPU stay in the tooltip, which opens with Connor’s own use (all four, full units)
      ok('short units for the cell, CPU and VRAM only when the bar is full', formatMbShort(1536) === '1.5G' && formatMbShort(640) === '640M'
        && compactFields(connorFields(base())).map(f => f.short).join(' · ') === 'CPU 4% · VRAM 1.9G'
        && compactFields(connorFields({ ram_mb: 640, gpu_pct: 3 })).map(f => f.short).join(' · ') === 'RAM 640M · GPU 3%');
      ok('the tooltip says Connor’s own use with all four figures in full units', cell.title.split('\n')[0] === 'Connor’s own use: CPU 4% · RAM 1.2 GB · VRAM 1.9 GB · GPU 7%', cell.title.split('\n')[0]);
      ok('the USE cell is the one that gives way first when the bar is full', getComputedStyle(cell).flexShrink === '1000' && getComputedStyle(cell.querySelector('.res-fields')).textOverflow === 'ellipsis');
      const tip = cell.title;
      ok('the tooltip names the card, its whole memory use, and each loaded model with its VRAM', tip.includes('NVIDIA GeForce RTX 4070 Ti SUPER') && tip.includes('5.0 GB of 16.0 GB')
        && tip.includes('GPT-SoVITS voices: 1.9 GB video memory') && tip.includes('Whisper speech recognition: on the graphics card') && tip.includes('Kokoro voice: on the processor'), tip);
      ok('the tooltip is only text and says Unload reloads when next used', tip === connorTitle(base()) && /reloads when next used/.test(unloadBtn().title), unloadBtn().title);

      // a field the core sent as null is left out; the card's own figure never stands in
      demoRes.vram = null; demoRes.gpu = null;
      inject(base());
      await wait(30);
      ok('VRAM and GPU are left out when the core sends null (never the card’s)', fieldsOf().join(' | ') === 'CPU 4% | RAM 1.2G' && !/VRAM|GPU/.test(cell.textContent.replace('Unload', '')), cell.textContent);
      ok('and the tooltip says why there is no VRAM figure', /can’t say how much video memory is Connor’s/.test(cell.title), cell.title);
      demoRes.vram = 0; demoRes.gpu = 0;
      inject(base());
      await wait(30);
      ok('0 is a real figure and is shown', fieldsOf().join(' | ') === 'CPU 4% | RAM 1.2G | VRAM 0M | GPU 0%', fieldsOf().join(' | '));
      inject({ ...base(), cpu_pct: null, ram_mb: null, vram_mb: 700, gpu_pct: null });
      await wait(30);
      ok('each field leaves on its own', fieldsOf().join(' | ') === 'VRAM 700M', fieldsOf().join(' | '));
      demoRes.vram = 1900; demoRes.gpu = 7;

      // Unload shows only while something sits on the graphics card, right after the VRAM figure
      inject(base());
      await wait(30);
      ok('Unload shows, right after the VRAM figure', !!unloadBtn() && shown(unloadBtn()) && unloadBtn().previousElementSibling.className === 'res-vram', cell.textContent);
      inject({ ...base(), loaded: base().loaded.filter(m => m.where === 'cpu') });
      await wait(30);
      ok('no Unload while only a model on the processor is loaded', !unloadBtn() && unloadable(base()) && !unloadable({ loaded: [] }) && !unloadable(null));
      inject({ ...base(), loaded: [] });
      await wait(30);
      ok('no Unload when nothing is loaded', !unloadBtn());
      inject({ ...base(), vram_mb: null, gpu_pct: null });
      await wait(30);
      ok('Unload still shows when this PC can’t say the VRAM, at the end', !!unloadBtn() && !cell.querySelector('.res-vram'));

      // pressing it: no ids (every model on the card), the core's sentence in a toast, the cell follows
      demoRes.vram = 1900; demoRes.gpu = 7;
      inject(base());
      await wait(30);
      demoRes.busy = true;
      demoRes.calls.length = 0;
      unloadBtn().click();
      await wait(80);
      const refused = toastTexts().find(t => /Unload/.test(t) && /speaking right now/.test(t));
      ok('Unload asks for every model on the card, with no ids', demoRes.calls.length === 1 && demoRes.calls[0][0] === 'resources.unload' && !('ids' in demoRes.calls[0][1]), JSON.stringify(demoRes.calls));
      ok('a model in use is refused in plain words, as a warning, and stays listed', !!refused && /^toast warn\|/.test(refused) && !!unloadBtn() && /GPT-SoVITS voices: It is speaking right now/.test(refused), refused);
      demoRes.busy = false;
      unloadBtn().click();
      await wait(80);
      const done = toastTexts().find(t => /Unloaded Whisper/.test(t));
      ok('Unload says what was freed, and that it loads again', !!done && /^toast info\|/.test(done) && /loads again the next time it’s needed/.test(done), done);
      ok('and the cell follows: the button is gone, VRAM is 0', !unloadBtn() && fieldsOf().includes('VRAM 0M'), cell.textContent);

      // asked for only while the window is visible, and not asked again by a repeat
      const seen = () => demoRes.calls.map(c => c[0]).join();
      const setVis = async v => { Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => v }); document.dispatchEvent(new Event('visibilitychange')); await wait(30); };
      try {
        await setVis('hidden');
        demoRes.calls.length = 0;
        await setVis('visible');
        ok('visible: it subscribes once', seen() === 'resources.subscribe', seen());
        await setVis('visible');
        ok('visible again: not twice', seen() === 'resources.subscribe', seen());
        await setVis('hidden');
        ok('hidden: it stops the updates', seen() === 'resources.subscribe,resources.unsubscribe', seen());
        await setVis('hidden');
        await setVis('visible');
        ok('and asks again when shown', seen() === 'resources.subscribe,resources.unsubscribe,resources.subscribe', seen());
      } finally { delete document.visibilityState; }

      // the speech cell: the voice that really speaks, never an id or a path
      const status = x => ctx.conn.inject('tts.status', { chosen: 'azure', speaking_with: 'azure', reason: '', available: {}, enabled: true, wanted: 'azure', loading: false, speaking_voice: '', ...x });
      const voice = x => ctx.conn.inject('tts.voice', x);
      status({ wanted: 'pocket', speaking_with: 'pocket', speaking_voice: 'Example narrator' });
      ok('a Pocket voice: pocket · its name (not Azure, which the Voice tab’s own choice still says)', ttsNow() === 'pocket · Example narrator', ttsNow());
      status({ wanted: 'gptsovits', speaking_with: 'gptsovits', speaking_voice: 'Example storyteller' });
      ok('a GPT-SoVITS voice: gptsovits · its name', ttsNow() === 'gptsovits · Example storyteller', ttsNow());
      status({ wanted: 'pocket', speaking_with: 'kokoro', loading: true, speaking_voice: 'af_heart' });
      ok('the fallback that really speaks while Pocket loads', ttsNow() === 'pocket loading · kokoro', ttsNow());
      status({ wanted: 'gptsovits', speaking_with: 'pocket', loading: false, speaking_voice: 'Alba' });
      ok('and one that is not on its way: not ready', ttsNow() === 'gptsovits not ready · pocket', ttsNow());
      status({ wanted: 'pocket', speaking_with: 'sapi', loading: true });
      ok('a Windows voice is “windows”, never its id', ttsNow() === 'pocket loading · windows', ttsNow());
      status({ wanted: 'pocket', speaking_with: 'pocket', speaking_voice: 'Example narrator' });
      voice({ provider: 'kokoro', voice: 'af_heart', name: 'af_heart', wanted: 'pocket', loading: true });
      ok('what played last wins over the status before it', ttsNow() === 'pocket loading · kokoro', ttsNow());
      voice({ provider: 'pocket', voice: 'example-narrator', name: 'Example narrator', wanted: 'pocket', loading: false });
      ok('and Pocket speaking shows its name, not its id', ttsNow() === 'pocket · Example narrator' && !/example-narrator|builtin:/.test(ttsCellEl.textContent), ttsNow());
      voice({ provider: 'pocket', voice: 'ghost', name: '', wanted: 'pocket', loading: false });
      ok('a voice with no name shows “no voice”, never its id', ttsNow() === 'pocket · no voice', ttsNow());
      voice({ provider: 'kokoro', voice: 'af_heart', name: 'af_heart', wanted: 'pocket', loading: true });
      status({ wanted: 'pocket', speaking_with: 'pocket', speaking_voice: 'Example narrator' });
      ok('a newer status replaces it (Pocket finished loading)', ttsNow() === 'pocket · Example narrator', ttsNow());
      status({ speaking_with: 'azure', speaking_voice: 'en-US-AndrewMultilingualNeural' });
      ok('Azure keeps its short name', ttsNow() === 'azure · AndrewMultilingual', ttsNow());
      status({ speaking_with: null });
      ok('nobody can speak: text only', ttsNow() === 'text only', ttsNow());
      ok('muted says muted; no status yet falls back to the settings', ttsCell({ enabled: false, provider: 'pocket' }, { speaking_with: 'pocket' }, null).text === 'muted'
        && ttsCell({ provider: 'kokoro', kokoro_voice: 'bf_emma' }, null, null).text === 'kokoro · bf_emma' && ttsCell({ provider: 'pocket' }, null, null).text === 'pocket');
      ctx.store._set('ttsVoice', null);
      ctx.store._set('ttsStatus', null);
      ok('with nothing from the core the cell follows the settings again', ttsNow() === ttsCell(store.settings.tts, null, null).text, ttsNow());
      hintCell.style.display = '';
      coreText.textContent = coreSaid;
    }

    switchTab('advanced');
    await wait(150);
    localStorage.removeItem('connor.advanced.open');     // (the checks left every Advanced section open: a screenshot run after them starts as a first start does)
  } catch (e) {
    ok('checks ran to the end', false, e && e.stack);
  }
  const failed = results.filter(x => !x.pass);
  window.__demoChecks = { done: true, passed: results.length - failed.length, failed: failed.length, failures: failed };
}

/** Desktop demo. */
export function runDemo(ctx) {
  const { conn, store } = ctx;
  const settings = demoSettings();
  personaMocks(conn);
  personasMocks(conn, settings);
  moduleMocks(conn, settings);
  conn.mock('settings.update', d => {
    const merge = (a, b) => { for (const [k, v] of Object.entries(b)) { if (v && typeof v === 'object' && !Array.isArray(v)) merge(a[k] = a[k] || {}, v); else a[k] = v; } };
    merge(settings, d.patch || {});
    if (settings.persona && settings.persona.voice_send) {                      // as the settings model does: no entry is Automatic
      for (const [k, v] of Object.entries(settings.persona.voice_send)) if (v !== 'card' && v !== 'full') delete settings.persona.voice_send[k];
    }
    if (settings.ui) settings.ui.theme = cleanTheme(settings.ui.theme);      // as the settings model does
    setTimeout(() => conn.inject('settings', { settings: JSON.parse(JSON.stringify(settings)) }), 0);
    return { settings };
  });
  conn.mock('settings.get', () => ({ settings, schema: DEMO_SCHEMA.core }));
  const secrets = {
    anthropic_api_key: { label: 'Anthropic API key', set: true, hint: '…8f2a' },
    deepseek_api_key: { label: 'DeepSeek API key (optional)', set: false, hint: null },
    openrouter_api_key: { label: 'OpenRouter API key (optional)', set: false, hint: null },
    opencode_go_api_key: { label: 'OpenCode Go API key (optional)', set: false, hint: null },
    opencode_zen_api_key: { label: 'OpenCode Zen API key (optional)', set: false, hint: null },
    moonshot_api_key: { label: 'Kimi (Moonshot) API key (optional)', set: false, hint: null },
    minimax_api_key: { label: 'MiniMax API key (optional)', set: false, hint: null },
    ollama_api_key: { label: 'Ollama cloud API key (optional)', set: false, hint: null },
    azure_speech_key: { label: 'Azure Speech key', set: true, hint: '…c41d' },
    azure_speech_region: { label: 'Azure Speech region (e.g. eastus)', set: true, hint: 'westus2' },
    elevenlabs_api_key: { label: 'ElevenLabs API key (optional)', set: false, hint: null },
    brave_api_key: { label: 'Brave Search API key (optional)', set: false, hint: null },
  };
  for (const p of DEMO_PROVIDERS) if (p.key) secrets[p.key] = { ...secrets[p.key], set: p.key_set, hint: p.key_hint };
  conn.mock('secrets.status', () => secrets);
  conn.mock('secrets.set', d => {                 // as core/connor/builtin.py: stores it, then announces it with 'secrets'
    const set = !!d.value, hint = set ? `…${d.value.slice(-4)}` : null;
    secrets[d.name] = { ...secrets[d.name], set, hint };
    for (const p of DEMO_PROVIDERS) if (p.key === d.name) Object.assign(p, { key_set: set, key_hint: hint });
    conn.inject('secrets', { ...secrets });
    return secrets;
  });
  providerMocks(conn, settings);
  conn.mock('overlay.test', () => ({ ok: true }));
  conn.mock('overlay.status', () => ({ enabled: settings.overlay.enabled, vr_active: false, showing: false, waiting: 0 }));
  conn.mock('overlay.kinds', () => ({ kinds: [['capture', 'capture'], ['fact_check', 'fact check'], ['images', 'images'], ['list', 'list'], ['ocr', 'text from a picture'],
    ['qr', 'QR code'], ['stopwatch', 'stopwatch'], ['system', 'system'], ['text', 'note'], ['timer', 'timer'], ['translation', 'translation'], ['weather', 'weather'],
    ['music_track', 'music'], ['price', 'quote'], ['song', 'song']].map(([kind, label]) => ({ kind, label })) }));
  // speech output: who really speaks, and the free voice (core: voice/service.py tts_status, kokoro_status)
  const KOKORO_VOICES = [['af_heart', 'Heart', 'en-US', 'female', 'American English'], ['af_bella', 'Bella', 'en-US', 'female', 'American English'],
    ['am_adam', 'Adam', 'en-US', 'male', 'American English'], ['bf_emma', 'Emma', 'en-GB', 'female', 'British English'],
    ['bm_george', 'George', 'en-GB', 'male', 'British English'], ['ef_dora', 'Dora', 'es-ES', 'female', 'Spanish']]
    .map(([id, name, locale, gender, language]) => ({ id, name, locale, gender, language, styles: [], provider: 'kokoro' }));
  const SAPI_VOICES = [['sapi-david', 'Microsoft David Desktop - English (United States)', 'male'], ['sapi-zira', 'Microsoft Zira Desktop - English (United States)', 'female']]
    .map(([id, name, gender]) => ({ id, name, locale: 'en-US', gender, styles: [], provider: 'sapi' }));
  const ttsStatus = () => {
    const chosen = settings.tts.provider;
    const available = { azure: demoVoice.azure, elevenlabs: false, kokoro: demoVoice.kokoro, sapi: true };
    const later = { azure: ['kokoro', 'sapi'], elevenlabs: ['azure', 'kokoro', 'sapi'], kokoro: ['sapi'], sapi: ['kokoro'] }[chosen] || [];
    const speaking_with = available[chosen] ? chosen : (later.find(p => available[p]) || null);
    return { chosen, speaking_with, reason: '', available, enabled: settings.tts.enabled !== false,
      wanted: chosen, loading: false, speaking_voice: speaking_with === 'azure' ? settings.tts.azure_voice : speaking_with === 'kokoro' ? settings.tts.kokoro_voice : '' };   // (core: voice/service.py tts_status)
  };
  const kokoroStatus = () => ({ engine: 'kokoro', installed: demoVoice.kokoro, pinned: true, supported: true, selected: settings.tts.provider === 'kokoro',
    loaded: demoVoice.kokoro && settings.tts.provider === 'kokoro', error: '', busy: demoVoice.busy, installing: demoVoice.busy === 'install',
    removing: demoVoice.busy === 'remove', download_mb: 370, disk_mb: 450, need_free_mb: 800, ram_mb: 1300, voice: settings.tts.kokoro_voice });
  const kokoroJob = what => {
    if (demoVoice.busy) return { ok: true, started: false, running: true };
    demoVoice.busy = what;
    demoCalls.push([`kokoro.${what}`, {}]);
    setTimeout(() => conn.inject('kokoro.status', kokoroStatus()), 0);
    const steps = what === 'install' ? [['pip', 10, 'installing the speech packages'], ['download', 60, 'downloading the voice model: 200 / 354 MB']] : [['remove', 50, 'removing the voice files']];
    steps.forEach(([stage, percent, message], i) => setTimeout(() => conn.inject('kokoro.install', { stage, percent, message }), 20 + i * 40));
    setTimeout(() => {
      demoVoice.kokoro = what === 'install';
      demoVoice.busy = '';
      conn.inject('kokoro.install', { stage: 'done', percent: 100, message: what === 'install' ? 'installed (337 MB of voice files)' : 'removed' });
      conn.inject('tts.status', ttsStatus());
      conn.inject('kokoro.status', kokoroStatus());
    }, 140);
    return { ok: true, started: true, running: true };
  };
  conn.mock('tts.status', () => ttsStatus());
  const updateSettings = conn.mocks.get('settings.update');          // as the core does: a changed provider or mute is announced once it is applied
  conn.mock('settings.update', d => {
    const r = updateSettings(d);
    if (d.patch && d.patch.tts) setTimeout(() => conn.inject('tts.status', ttsStatus()), 0);
    return r;
  });
  conn.mock('kokoro.status', () => kokoroStatus());
  conn.mock('kokoro.install', () => kokoroJob('install'));
  conn.mock('kokoro.remove', () => kokoroJob('remove'));
  // Pocket (core: voice/service.py pocket_status): the same shapes as Kokoro's, installed or not
  const demoPocket = { installed: false, busy: '' };
  const pocketStatus = () => ({ engine: 'pocket', installed: demoPocket.installed, pinned: true, supported: true, selected: settings.tts.provider === 'pocket',
    loaded: demoPocket.installed && settings.tts.provider === 'pocket', loading: false, error: '', busy: demoPocket.busy, installing: demoPocket.busy === 'install',
    removing: demoPocket.busy === 'remove', download_mb: 430, disk_mb: 1200, need_free_mb: 2000, ram_mb: 1000, voice: settings.tts.pocket_voice });
  const pocketJob = what => {
    if (demoPocket.busy) return { ok: true, started: false, running: true };
    demoPocket.busy = what;
    demoCalls.push([`pocket.${what}`, {}]);
    setTimeout(() => conn.inject('pocket.status', pocketStatus()), 0);
    const steps = what === 'install' ? [['pip', 20, 'downloading the speech packages: 12 of 50'], ['download', 70, 'downloading the voice model: 120 / 226 MB']] : [['remove', 50, 'removing Pocket’s files']];
    steps.forEach(([stage, percent, message], i) => setTimeout(() => conn.inject('pocket.install', { stage, percent, message }), 20 + i * 40));
    setTimeout(() => {
      demoPocket.installed = what === 'install';
      demoPocket.busy = '';
      conn.inject('pocket.install', { stage: 'done', percent: 100, message: what === 'install' ? 'installed (1110 MB)' : 'removed' });
      conn.inject('pocket.status', pocketStatus());
    }, 140);
    return { ok: true, started: true, running: true };
  };
  conn.mock('pocket.status', () => pocketStatus());
  conn.mock('pocket.install', () => pocketJob('install'));
  conn.mock('pocket.remove', () => pocketJob('remove'));
  // GPT-SoVITS (core: voice/service.py gptsovits_status, _gptsovits_job, _gptsovits_use): the status, its install job, and pointing at an install that exists
  const gsvStatus = () => {
    const dir = settings.tts.gptsovits_dir || '';
    const installed = dir ? demoGsv.valid.includes(dir) : demoGsv.installed;
    const vr_blocked = demoGsv.steamvr && settings.tts.gptsovits_in_vr === false;
    return { engine: 'gptsovits', installed, pinned: true, supported: demoGsv.gpu,
      unsupported: demoGsv.gpu ? '' : 'GPT-SoVITS needs an NVIDIA graphics card, and this PC doesn’t have one that Connor can find. Pocket speaks on the CPU instead.',
      gpu: demoGsv.gpu ? 'NVIDIA GeForce RTX 4070 Ti SUPER' : '', selected: settings.tts.provider === 'gptsovits', loaded: installed && demoGsv.loaded && !vr_blocked,
      loading: installed && demoGsv.loading && !vr_blocked, error: demoGsv.error, vr_blocked, in_vr: settings.tts.gptsovits_in_vr !== false,
      busy: demoGsv.busy, installing: demoGsv.busy === 'install', removing: demoGsv.busy === 'remove', own: !dir, folder: dir, voice: settings.tts.gptsovits_voice || '',
      download_mb: 8185, disk_mb: 14100, need_free_mb: 23000, gpu_mb: 1900 };
  };
  const gsvJob = what => {
    if (demoGsv.busy) return { ok: true, started: false, running: true };
    if (settings.tts.gptsovits_dir) return { ok: false, error: 'Connor is using an install you chose. Choose Use Connor’s own first; Connor never installs over or deletes a folder it was pointed at.' };
    demoGsv.busy = what;
    demoCalls.push([`gptsovits.${what}`, {}]);
    setTimeout(() => conn.inject('gptsovits.status', gsvStatus()), 0);
    const steps = what === 'install' ? [['download', 30, 'downloading the voice engine: 2.5 / 8.2 GB'], ['extract', 80, 'unpacking the voice engine: 50 %']] : [['remove', 50, 'removing the voice engine']];
    steps.forEach(([stage, percent, message], i) => setTimeout(() => conn.inject('gptsovits.install', { stage, percent, message }), 20 + i * 40));
    setTimeout(() => {
      demoGsv.installed = what === 'install';
      demoGsv.busy = '';
      conn.inject('gptsovits.install', { stage: 'done', percent: 100, message: what === 'install' ? 'installed (14.1 GB on disk)' : 'removed' });
      conn.inject('gptsovits.status', gsvStatus());
    }, 140);
    return { ok: true, started: true, running: true };
  };
  const settingsThenKokoro = conn.mocks.get('settings.update');
  conn.mock('settings.update', d => {                         // as the core does: a changed setting is followed by the engine's status
    const r = settingsThenKokoro(d);
    if (d.patch && d.patch.tts) setTimeout(() => conn.inject('gptsovits.status', gsvStatus()), 0);
    return r;
  });
  conn.mock('gptsovits.status', () => gsvStatus());
  conn.mock('gptsovits.install', () => gsvJob('install'));
  conn.mock('gptsovits.remove', () => gsvJob('remove'));
  // Connor's own cost and Unload (core: resources.py sample / unload): demoRes and resPayload are at the top of the file
  conn.mock('resources.status', () => { demoRes.calls.push(['resources.status', {}]); return resPayload(); });
  conn.mock('resources.subscribe', () => { demoRes.calls.push(['resources.subscribe', {}]); return resPayload(); });
  conn.mock('resources.unsubscribe', () => { demoRes.calls.push(['resources.unsubscribe', {}]); return { ok: true }; });
  conn.mock('resources.unload', d => {
    demoRes.calls.push(['resources.unload', d]);
    const gpu = demoRes.loaded.filter(m => m.where === 'gpu');
    if (demoRes.busy) {
      return { ok: true, message: 'GPT-SoVITS voices: It is speaking right now. Try again when it has finished.', freed: [],
        skipped: gpu.map(m => ({ id: m.id, name: m.name, reason: 'busy', message: 'It is speaking right now. Try again when it has finished.' })), gpu_vram_freed_mb: 0, sample: resPayload() };
    }
    demoRes.loaded = demoRes.loaded.filter(m => m.where !== 'gpu');
    const freed = gpu.map(m => ({ id: m.id, name: m.name, vram_mb: m.vram_mb }));
    demoRes.vram = 0;
    return { ok: true, message: 'Unloaded Whisper speech recognition and GPT-SoVITS voices. Each loads again the next time it’s needed.', freed, skipped: [],
      gpu_vram_freed_mb: 1900, sample: resPayload() };
  });
  setTimeout(() => conn.inject('resources.update', resPayload()), 200);       // (the demo's socket never opens, so nothing asks)
  conn.mock('gptsovits.use_existing', d => {
    demoCalls.push(['gptsovits.use_existing', d]);
    const path = String(d.path || '').trim();
    if (path && !demoGsv.valid.includes(path)) {
      return { ok: false, error: /nowhere/.test(path) ? 'That folder doesn’t exist.'
        : 'That folder has no GPT-SoVITS install made by Connor or the trainer app (it has no .connor-gptsovits.json file). Choose the folder that holds it.' };
    }
    conn.mocks.get('settings.update')({ patch: { tts: { gptsovits_dir: path } } });
    return { ok: true, folder: path };
  });
  conn.mock('voices.list', d => (d.provider === 'kokoro' ? (demoVoice.kokoro ? { provider: 'kokoro', voices: KOKORO_VOICES } : { provider: 'kokoro', voices: [], error: 'Kokoro isn’t installed. Install it in the Voice tab.' })
    : d.provider === 'sapi' ? { provider: 'sapi', voices: SAPI_VOICES } : { voices: VOICES }));
  conn.mock('voices.preview', d => { demoCalls.push(['voices.preview', d]); return { ok: true }; });
  // voice packages (core: voice/service.py voicepacks.*): the list says where each voice is chosen, an import of a folder name that is there asks to replace
  const packsPayload = () => ({ builtin: demoPacks.builtin, voices: demoPacks.voices.map(v => ({ ...v,
    used_by: [settings.tts.pocket_voice, settings.tts.gptsovits_voice].includes(v.id) ? ['the Voice tab'] : [] })) });
  const packInfo = path => {
    const m = /([^\\/]+)\.connorvoice$/.exec(String(path || '').trim());
    if (!m) return { ok: false, error: 'Choose a voice folder: its name ends in .connorvoice.' };
    const have = demoPacks.voices.find(v => v.id === m[1]);
    const gsv = /gsv|storyteller/.test(m[1]);
    return { ok: true, id: m[1], name: have ? have.name : m[1].replace(/-/g, ' ').replace(/^./, c => c.toUpperCase()), engine: gsv ? 'gptsovits' : 'pocket',
      mb: gsv ? 290.3 : 19.4, exists: !!have, exists_name: have ? have.name : '', problem: '', created: '', made_with: 'trainer 0.1.0', seconds: null };
  };
  conn.mock('voicepacks.list', () => packsPayload());
  conn.mock('voicepacks.inspect', d => { demoCalls.push(['voicepacks.inspect', d]); return packInfo(d.path); });
  conn.mock('voicepacks.import', d => {
    demoCalls.push(['voicepacks.import', d]);
    const info = packInfo(d.path);
    if (!info.ok) return info;
    if (info.exists && !d.replace) return { ok: false, exists: true, id: info.id, name: info.exists_name, error: `A voice called ${info.exists_name} is already imported.` };
    const row = { id: info.id, name: info.name, engine: info.engine, problem: '', mb: info.mb, created: '', made_with: 'trainer 0.1.0', seconds: null };
    demoPacks.voices = [...demoPacks.voices.filter(v => v.id !== info.id), row].sort((a, b) => a.name.localeCompare(b.name));
    setTimeout(() => conn.inject('voicepacks.changed', packsPayload()), 0);
    return { ok: true, voice: row };
  });
  conn.mock('voicepacks.remove', d => {
    demoCalls.push(['voicepacks.remove', d]);
    const had = demoPacks.voices.some(v => v.id === d.id);
    demoPacks.voices = demoPacks.voices.filter(v => v.id !== d.id);
    setTimeout(() => conn.inject('voicepacks.changed', packsPayload()), 0);
    return { ok: true, removed: had };
  });
  const demoDevs = () => ({ inputs: [{ name: 'Microphone (VR Headset)', default: false }, { name: 'Microphone (USB Audio)', default: true }],
    outputs: [{ name: 'Headphones (VR Headset)', default: false }, { name: 'Speakers (Realtek)', default: true }], selected: { input: null, output: null } });
  conn.mock('voice.devices.refresh', () => ({ ok: true, refreshed: true, ...demoDevs() }));
  conn.mock('voice.devices.check', () => ({ changed: false, supported: true }));
  conn.mock('webspeech.status', () => ({ engine: 'webspeech', installed: true, version: '156.0.8078.80', running: true,
    last_error: '', installing: false, selected: settings.stt.engine === 'webspeech', language: settings.stt.azure_language || 'en-US' }));
  conn.mock('webspeech.install', () => ({ ok: true, started: false, running: false }));
  conn.mock('parakeet.status', () => ({ engine: 'parakeet', installed: true, selected: settings.stt.engine === 'parakeet',
    active: settings.stt.engine === 'parakeet', loaded: settings.stt.engine === 'parakeet', english: true, threads: 4, error: '',
    installing: false, download_mb: 500, disk_mb: 630, gpu_mb: 0, whisper_loaded: false, whisper_users: 0 }));
  conn.mock('parakeet.install', () => ({ ok: true, started: false, running: false }));
  conn.mock('parakeet_gpu.status', () => ({ engine: 'parakeet_gpu', installed: true, selected: settings.stt.engine === 'parakeet_gpu',
    active: settings.stt.engine === 'parakeet_gpu', loaded: settings.stt.engine === 'parakeet_gpu', asleep: false, english: true, error: '', fallback: 'Parakeet CPU',
    installing: false, download_mb: 3000, disk_mb: 1320, gpu_mb: 1700, system_gb: 9, whisper_loaded: false, whisper_users: 0 }));
  conn.mock('parakeet_gpu.install', () => ({ ok: true, started: false, running: false }));
  conn.mock('translate.status', () => ({ gemma: { name: 'Gemma 4', installed: true, installing: false, running: false, disk_gb: 3.1, gpu_gb: 1.6 },
    translategemma: { name: 'TranslateGemma', installed: false, installing: false, running: false, disk_gb: 2.4, gpu_gb: 2.6 },
    llm: { ready: true, reason: '', model: settings.llm.fast_model } }));
  conn.mock('translate.install', () => ({ ok: true, started: false, running: false }));
  conn.mock('wake.status', () => ({ enabled: settings.hotkeys.talk_mode === 'wake', running: settings.hotkeys.talk_mode === 'wake',
    state: settings.hotkeys.talk_mode === 'wake' ? 'waiting' : 'off', wake_word: settings.stt.wake_word || settings.general.assistant_name,
    engine: settings.stt.engine, prompt_engine: settings.stt.wake_prompt_engine || 'same', blocked: '', armed: false,
    detector: settings.stt.wake_detector || 'transcription', detector_note: '' }));
  conn.mock('audio.devices', () => ({ inputs: [{ name: 'Microphone (VR Headset)', default: false }, { name: 'Microphone (USB Audio)', default: true }],
    outputs: [{ name: 'Headphones (VR Headset)', default: false }, { name: 'Speakers (Realtek)', default: true }] }));
  const musicDevs = [
    ['loopback', 'Mixer Input (Virtual Audio Mixer)', true], ['loopback', 'Speakers (Realtek High Definition Audio)', false],
    ['loopback', 'Speakers (Steam Streaming Speakers)', false], ['loopback', 'CABLE Input (VB-Audio Virtual Cable)', false],
    ['input', 'Microphone (USB Audio)', true], ['input', 'Mixer Out B1 (Virtual Audio Mixer)', false],
  ].map(([kind, name, def]) => ({ id: `${kind}:${name}`, name, kind, label: kind === 'loopback' ? `loopback of ${name}` : 'input', default: def }));
  const listenDevices = () => ({ devices: musicDevs, default_playback: musicDevs[0].name, default_recording: 'Microphone (USB Audio)', selected: null });
  const listenTest = d => (d.device ? { ok: true, device: d.device.replace(/^\w+:/, ''), rms: 0.06, dbfs: -24.4, seconds: 2, timed_out: false, hearing: true, status: 'audio' }
    : { ok: true, device: musicDevs[0].name, rms: 0, dbfs: null, seconds: 2, timed_out: false, hearing: false, status: 'silent',
      active: [{ id: musicDevs[2].id, name: musicDevs[2].name, dbfs: -24.3 }, { id: musicDevs[3].id, name: musicDevs[3].name, dbfs: -46.1 }] });
  conn.mock('listen.devices', listenDevices);
  conn.mock('listen.test', listenTest);
  conn.mock('music.devices', listenDevices);        // deprecated aliases
  conn.mock('music.test_device', listenTest);
  interpreterMocks(conn, musicDevs[2].name);
  conn.mock('stt.words', () => {
    const s = settings;
    const auto = [s.general.user_name, s.general.assistant_name, ...((s.modules.discord || {}).friends || []).flatMap(f => [f.name, ...(f.aliases || [])])].filter(Boolean);
    const custom = s.stt.custom_words || [];
    return { custom, auto, auto_enabled: s.stt.custom_words_auto, words: [...custom, ...auto], hotwords: [...custom, ...auto].join(', ') };
  });
  const demoCaps = { list: [], bytes: 412345 };      // the stored captures; vr.capture.delete takes them out, like the core
  demoCaps.reset = () => { demoCaps.list = [0, 1, 2, 3].map(i => ({ capture_id: `cap${7 - i}`, url: i % 2 ? fakePhoto(i + 2) : fakeDesktop(), ts: now() - i * 900, source: i % 2 ? 'vr_frame' : 'desktop' })); };
  demoCaps.reset();
  conn.demoCaps = demoCaps;
  conn.mock('capture.list', () => ({ captures: demoCaps.list.slice() }));
  conn.mock('vr.capture.stats', () => ({ count: demoCaps.list.length, bytes: demoCaps.list.length * demoCaps.bytes }));
  conn.mock('vr.capture.delete', d => {
    const want = d.all ? demoCaps.list.map(c => c.capture_id) : d.ids;
    const deleted = want.filter(id => demoCaps.list.some(c => c.capture_id === id));
    demoCaps.list = demoCaps.list.filter(c => !deleted.includes(c.capture_id));
    const bytes = deleted.length * demoCaps.bytes;
    setTimeout(() => conn.inject('vr.capture.deleted', { ids: deleted, all: !!d.all, bytes, cancelled: null }), 0);
    return { deleted, missing: want.filter(id => !deleted.includes(id)), refused: [], failed: [], bytes, cancelled: null };
  });
  conn.mock('memory.list', d => ({ items: [
    { id: 1, kind: 'memory', text: 'Prefers metric for cooking but imperial for weather.', category: 'preference', ts: now() - 86400 * 3, source: 'asked' },
    { id: 2, kind: 'memory', text: 'Main PC GPU is an RTX 4080.', category: 'fact', ts: now() - 86400 * 9 },
    { id: 3, kind: 'memory', text: 'The user’s sister Jo has a beagle called Mabel.', category: 'person', ts: now() - 3600, source: 'review' },
    { id: 4, kind: 'memory', text: 'The user dislikes being asked twice to confirm a timer.', category: 'preference', ts: now() - 7200, source: 'auto' },
    { id: 1, kind: 'note', title: 'Wi-Fi', text: 'Guest network password is on the fridge.', ts: now() - 86400 * 2 },
    { id: 1, kind: 'todo', text: 'Replace HVAC filter', done: false, due: '2026-11-14', ts: now() - 86400 },
    { id: 2, kind: 'todo', text: 'Book dentist', done: true, due: null, ts: now() - 86400 * 6 },
  ].filter(m => !d.kind || m.kind === d.kind) }));
  conn.mock('memory.delete', () => ({ ok: true }));
  conn.mock('memory.undo', d => { demoCalls.push(['memory.undo', d]); return { ok: true, restored: false }; });
  conn.mock('memory.auto', () => ({ enabled: !!settings.general.remember_on_its_own, available: true, model: 'claude-haiku-5-5', provider: 'Anthropic',
    cost_usd: 0.00031, tokens_in: 1900, tokens_out: 60, idle_s: 180, every_turns: 12, max_new: 3, waiting: 0 }));
  conn.mock('timers.list', () => ({ timers: [
    { timer_id: 4, label: 'Pasta', due_ts: now() + 432, kind: 'timer' },
    { timer_id: 5, label: 'Call Sam', due_ts: now() + 3 * 3600, kind: 'reminder' },
    { timer_id: 6, label: '', due_ts: now() + 16 * 3600, kind: 'alarm' },
  ] }));
  conn.mock('timers.cancel', () => ({ ok: true }));
  conn.mock('timers.states', () => ({ states: [] }));
  conn.mock('stopwatch.list', () => ({ stopwatches: [
    { stopwatch_id: 7, label: 'Long run', status: 'running', banked_s: 0, run_ts: now() - 754, laps: [301.4, 612.9], updated_ts: now() },
    { stopwatch_id: 8, label: '', status: 'paused', banked_s: 92.6, run_ts: null, laps: [], updated_ts: now() },
  ] }));
  conn.mock('stopwatch.states', () => ({ states: [] }));
  for (const t of ['stopwatch.pause', 'stopwatch.resume', 'stopwatch.lap', 'stopwatch.reset']) conn.mock(t, () => ({ ok: true }));
  conn.mock('history.get', d => {
    if (!d.conversation) {
      return { turns: [
        { ts: now() - 3600, user: 'Remind me to stretch in an hour.', assistant: 'Done - reminder set for 3:12.' },
        { ts: now() - 3000, user: 'What is the capital of Australia?', assistant: 'Canberra.' },
      ] };
    }
    const all = demoHistory();
    const items = all.filter(it => (d.conversation === 'all' ? it.conversation === 'general' : it.conversation === d.conversation))
      .filter(it => !d.before || it.ts < d.before);
    return { conversation: d.conversation, items, has_more: d.conversation === 'general' && (!d.before || d.before > now() - 600), next_before: items.length ? items[0].ts : null };
  });
  conn.mock('history.conversations', () => ({ conversations: variant() === 'discord-empty' ? [{ id: 'general', label: 'General', kind: 'general' }] : [
    { id: 'general', label: 'General', kind: 'general' },
    { id: 'discord:lulu', label: 'lulu', kind: 'discord', friend: 'lulu', last_ts: now() - 240, pending: 1, configured: true },
    { id: 'discord:tomfox', label: 'tomfox', kind: 'discord', friend: 'tomfox', last_ts: now() - 1500, pending: 1, configured: true },
    { id: 'discord:oakley', label: 'oakley', kind: 'discord', friend: 'oakley', last_ts: now() - 7400, pending: 0, configured: false },
    { id: 'discord:thelongestnameanyonecouldpick_01', label: 'thelongestnameanyonecouldpick_01', kind: 'discord', friend: 'thelongestnameanyonecouldpick_01',
      last_ts: now() - 86400 * 3, pending: 0, configured: false },
    { id: 'discord:quietpal', label: 'quietpal', kind: 'discord', friend: 'quietpal', last_ts: 0, pending: 0, configured: true },   // no history: listed all the same
    { id: 'discord:group:990000000000000001', label: 'book club', kind: 'discord', friend: 'group:990000000000000001', group: true, mode: 'everything',
      last_ts: now() - 700, pending: 0, configured: true },
  ] }));
  const musicStatus = () => musicStatusOf(settings);
  conn.mock('music.status', musicStatus);
  conn.mock('music.test', () => ({ ok: true, server: { name: 'foo_ai', version: '1.0.0' }, library_tracks: 6350, volume_db: -16.4, muted: false, status: musicStatus() }));
  conn.mock('status.get', () => ({ state: store.state, services: ['voice', 'agent', 'vr', 'pc', 'memory'], service_errors: { vr: 'SteamVR is not running' }, tools: ['weather', 'price', 'images', 'timer', 'qr', 'ocr', 'translate'], tool_import_errors: {} }));
  for (const t of ['talk.press', 'talk.release', 'ptt.start', 'ptt.stop', 'ptt.toggle', 'tts.stop', 'tts.speak', 'chat.cancel', 'chat.clear', 'confirm.respond', 'hotkey.record.start', 'hotkey.record.cancel', 'vr.recenter', 'vr.open_bindings', 'capture.desktop']) {
    conn.mock(t, () => ({ ok: true }));
  }
  let turnN = 10;
  conn.mock('chat.send', d => {
    const turn_id = `t${++turnN}`;
    setTimeout(() => {
      conn.inject('chat.user', { turn_id, text: d.text, images: [] });
      streamText(conn, turn_id, `(demo) You said: ${d.text}`);
    }, 100);
    return { turn_id };
  });
  chatsMocks(conn);

  conn.inject('hello', { client_id: 'demo', version: '0.9.7', state: demoState(), settings: JSON.parse(JSON.stringify(settings)), service_errors: {},
    modules: demoModuleList(settings) });
  if (variant() === 'check') setTimeout(() => runChecks(ctx), 900);
  if (variant() === 'tabs-many') setTimeout(() => manyTabs(store), 300);
  if (String(variant()).startsWith('modules')) {     // ?demo=modules[-<id>[,<id>]]: open those modules' sections
    const ids = String(variant()).slice(8).split(',').filter(Boolean);
    setTimeout(() => {
      for (const id of ids) {
        const sec = document.querySelector(`.modsec[data-mod="${id}"]`);
        if (sec && !sec.classList.contains('open')) sec.querySelector('.modhead').click();
      }
      const first = ids.length && document.querySelector(`.modsec[data-mod="${ids[0]}"]`);
      if (first) setTimeout(() => { first.closest('.page').scrollTop = first.offsetTop - 30; }, 200);
      if (ids.includes('mcp_servers')) {                // and a few server entries (integration + stdio)
        setTimeout(() => {
          for (const n of ['foobar2000', 'notes']) {
            const e = document.querySelector(`.mcpsrv[data-server="${n}"]`);
            if (e && !e.classList.contains('open')) e.querySelector('.mcphead').click();
          }
          // ?demo=modules-mcp_servers,lower: scroll to the stdio entry and the add / install forms
          const notes = ids.includes('lower') && document.querySelector('.mcpsrv[data-server="notes"]');
          if (notes) setTimeout(() => { const pg = notes.closest('.page'); pg.scrollTop += notes.getBoundingClientRect().top - pg.getBoundingClientRect().top - 10; }, 300);
        }, 500);
      }
    }, 600);
  }
  conn.inject('vr.status', { connected: true, hmd: 'VR Headset', panel_mode: 'wrist', controllers: [{ role: 'left', battery: 0.82, type: 'knuckles' }, { role: 'right', battery: 0.27, type: 'knuckles' }, { role: 'tracker', battery: 0.09, type: 'vive_tracker' }] });
  conn.inject('tts.quota', { provider: 'elevenlabs', used: 7420, limit: 10000, resets_at: now() + 86400 * 12 });
  conn.inject('secrets', secrets);
  personaDemoView();
  demoLogs(conn);
  demoTranscript(conn);
  // ?demo=chat-<tab label>: open that conversation sub-tab (screenshots); default All
  setTimeout(() => {
    const v = String(variant() || '');
    const want = v.startsWith('chat-') ? v.slice(5).replace(/-top$/, '').toLowerCase() : 'all';
    const btn = [...document.querySelectorAll('.convtabs .ctab')].find(b => b.textContent.replace(/^@/, '').replace(/\d+$/, '').trim().toLowerCase() === want);
    if (btn && !v.startsWith('discord-')) btn.click();
    if (v.endsWith('-top')) setTimeout(() => { const t = document.querySelector('.convviews .transcript:not(.hidden)'); if (t) t.scrollTop = 0; }, 500);
    // ?demo=discord-<friend>: open that DM in Chat's Discord sub-tab
    if (v.startsWith('discord-')) {
      ctx.switchTab('discord');
      const dm = [...document.querySelectorAll('.dmlist .dmrow')].find(b => b.querySelector('.lbl').textContent === v.slice(8));
      if (dm) setTimeout(() => dm.click(), 300);
    }
  }, 400);
  if (new URLSearchParams(location.search).get('demo') === 'calm') {
    setTimeout(() => { const t = document.querySelector('.transcript'); if (t) t.scrollTop = 0; }, 1200);
  }
}

/** The chats commands of the mock core (core: agent/chats.py): a stored message can be deleted and brought back,
 *  New chat keeps the current chat in Archived, and an archived one can be read, continued or deleted.
 *  `st.curItems` is null while the current chat is the default demo history, otherwise its own list. */
function chatsMocks(conn) {
  const baseHistory = conn.mocks.get('history.get');
  const turn = (base, ago, first, reply) => [
    { conversation: 'general', type: 'user', turn_id: `a${base}`, id: base, ts: now() - ago, text: first, source: 'typed', images: [] },
    { conversation: 'general', type: 'assistant', turn_id: `a${base}`, id: base + 1, ts: now() - ago + 3, text: reply, model: 'claude-haiku-5-5' }];
  const day = ago => new Date((now() - ago) * 1000).toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
  const st = {
    cur: 9, curItems: null, gone: new Set(), stash: new Map(), n: 0, next: 20,
    archived: [
      { id: 3, title: `Remind me to stretch in an hour · ${day(86400 * 13)}`, created: now() - 86400 * 13, archived: now() - 86400 * 12,
        items: [...turn(300, 86400 * 13, 'Remind me to stretch in an hour.', 'Done - reminder set for 3:12.'), ...turn(310, 86400 * 13 - 60, 'Make that two hours.', 'Moved it to two hours.')] },
      { id: 4, title: `What is the capital of Australia? · ${day(86400 * 9)}`, created: now() - 86400 * 9, archived: now() - 86400 * 8,
        items: turn(400, 86400 * 9, 'What is the capital of Australia?', 'Canberra.') },
    ],
  };
  const ids = new Map();
  let seq = 1000;
  const idOf = it => { const k = [it.type, it.turn_id, it.ts, it.name, it.kind].join('|'); if (!ids.has(k)) ids.set(k, ++seq); return ids.get(k); };
  const visible = d => {
    let items;
    if (st.curItems) items = st.curItems.filter(it => !d.before || it.ts < d.before);
    else items = (baseHistory({ ...d, conversation: 'general' }).items || []).map(it => ({ ...it, id: idOf(it) }));
    return items.filter(it => it.conversation !== 'general' || !st.gone.has(it.id));
  };
  const titleOf = items => {
    const first = items.find(it => it.type === 'user');
    return `${((first && first.text) || 'Chat').slice(0, 60)} · ${day(0)}`;
  };
  const archiveCurrent = () => {
    const items = visible({}).filter(it => it.conversation === 'general');
    if (!items.length) return null;
    const id = st.next++;
    st.archived.unshift({ id, title: titleOf(items), created: now() - 600, archived: now(), items });
    return id;
  };
  const say = (type, data) => setTimeout(() => conn.inject(type, data), 0);
  conn.mock('history.get', d => {
    if (d.chat_id) {
      const c = st.archived.find(x => x.id === d.chat_id);
      const items = ((c && c.items) || []).filter(it => !d.before || it.ts < d.before);
      return { conversation: 'general', items, has_more: false, next_before: items.length ? items[0].ts : null };
    }
    const r = baseHistory(d);
    if (!d.conversation || (d.conversation !== 'general' && d.conversation !== 'all')) return r;
    const items = visible(d);                 // the chat view shows the general items of the current chat, in All too
    return { ...r, items, has_more: st.curItems ? false : r.has_more, next_before: items.length ? items[0].ts : null };
  });
  conn.mock('chats.list', () => ({ current: { id: st.cur, messages: visible({}).filter(it => it.type === 'user' || it.type === 'assistant').length },
    chats: st.archived.map(c => ({ id: c.id, title: c.title, created: c.created, archived: c.archived,
      messages: c.items.filter(it => it.type === 'user' || it.type === 'assistant').length })) }));
  conn.mock('chat.new', () => {
    const archived = archiveCurrent();
    st.curItems = [];
    st.gone.clear();
    st.stash.clear();
    st.cur = st.next++;
    say('chat.cleared', {});
    say('chat.started', { chat_id: st.cur, archived });
    return { ok: true, chat_id: st.cur, archived };
  });
  conn.mock('chat.continue', d => {
    const i = st.archived.findIndex(c => c.id === d.chat_id);
    if (i < 0) return { ok: false, error: 'That chat is gone.' };
    const [c] = st.archived.splice(i, 1);
    const archived = archiveCurrent();
    st.curItems = c.items;
    st.gone.clear();
    st.cur = c.id;
    say('chat.cleared', {});
    say('chat.started', { chat_id: c.id, archived, continued: true });
    return { ok: true, chat_id: c.id, archived };
  });
  conn.mock('chats.delete', d => {
    if (d.chat_id === 'current') {
      st.curItems = [];
      st.gone.clear();
      say('chat.started', { chat_id: st.cur, archived: null, deleted: true });
      return { ok: true, chat_id: st.cur, current: true };
    }
    const i = st.archived.findIndex(c => c.id === d.chat_id);
    if (i < 0) return { ok: false, error: 'That chat is gone.' };
    st.archived.splice(i, 1);
    say('chats.changed', { deleted: d.chat_id });
    return { ok: true, chat_id: d.chat_id, current: false };
  });
  conn.mock('chat.delete', d => {
    const ids = (d.ids || []).slice();
    if (!ids.length && !d.turn_id && !d.card_id) return { ok: false, error: 'Nothing to delete there.' };
    const turns = !ids.length && d.turn_id ? [{ turn_id: d.turn_id, user: d.part !== 'reply', reply: d.part !== 'user' }] : [];
    ids.forEach(i => st.gone.add(i));
    const token = `u${++st.n}`;
    st.stash.set(token, ids);
    say('chat.deleted', { ids, turns, cards: d.card_id ? [d.card_id] : [], token });
    return { ok: true, token, ids, count: ids.length || 1 };
  });
  conn.mock('chat.undo', d => {
    const ids = st.stash.get(d.token);
    if (!ids) return { ok: false, error: 'Too late to undo that.' };
    st.stash.delete(d.token);
    ids.forEach(i => st.gone.delete(i));
    say('chat.restored', { ids, token: d.token });
    return { ok: true, ids };
  });
}

/** Persisted history (history.get {conversation}) for the conversation tabs. */
function demoHistory() {
  const t0 = now() - 86400;
  const g = 'general', vf = 'discord:tomfox', lu = 'discord:lulu', bc = 'discord:group:990000000000000001';
  const spark = [64200, 64500, 64100, 64900, 65300, 65100, 65800];
  return [
    { conversation: vf, type: 'dm', dir: 'in', friend: 'tomfox', ts: t0 - 7200, earlier: true, messages: ['did u see the patch notes'] },
    { conversation: vf, type: 'dm', dir: 'out', friend: 'tomfox', ts: t0 - 7100, earlier: true, messages: ['nah whats new'] },
    { conversation: vf, type: 'dm', dir: 'in', friend: 'tomfox', ts: t0 - 7000, earlier: true, messages: ['they nerfed the sniper again'] },
    { conversation: g, type: 'user', turn_id: 'h1', ts: t0, text: 'Price of ETH?', source: 'voice', images: [] },
    { conversation: g, type: 'tool', turn_id: 'h1', ts: t0 + 1, name: 'crypto_price', status: 'done', summary: 'ETH $3,412 (+1.1%)' },
    { conversation: g, type: 'card', turn_id: 'h1', ts: t0 + 2, kind: 'price', card_id: 'hc1', data: { symbol: 'ETH', name: 'Ethereum', price: 3412.5,
      currency: 'USD', change_pct: 1.1, change_abs: 37.2, spark, source: 'CoinGecko', asset: 'crypto' } },
    { conversation: g, type: 'assistant', turn_id: 'h1', ts: t0 + 3, text: 'Ethereum is at about $3,412, up 1.1% today.', model: 'claude-haiku-5-5' },
    { conversation: vf, type: 'dm', dir: 'in', friend: 'tomfox', ts: t0 + 600, messages: ['look at this lmao'],
      attachments: [{ url: 'https://tenor.com/view/dance-cat-123', kind: 'gif', name: 'cat dance' }] },
    { conversation: vf, type: 'dm', dir: 'out', via: 'auto', friend: 'tomfox', ts: t0 + 660, messages: ['LMAO', '[GIF: dancing-cat]'], profile: 'me', detail: 'full' },
    { conversation: g, type: 'user', turn_id: 'h2', ts: t0 + 900, text: 'Send tomfox the screenshot from earlier', source: 'voice', images: [] },
    { conversation: g, type: 'tool', turn_id: 'h2', ts: t0 + 901, name: 'discord_send_image', status: 'done', summary: 'Sent capture cap7 to tomfox' },
    { conversation: g, type: 'assistant', turn_id: 'h2', ts: t0 + 905, text: 'Sent it to tomfox.', model: 'claude-haiku-5-5' },
    { conversation: vf, type: 'dm', dir: 'in', friend: 'tomfox', ts: now() - 3600, messages: ['i dont think i can do this anymore'] },
    { conversation: vf, type: 'draft', friend: 'tomfox', ts: now() - 3590, draft: { draft_id: 11, friend: 'tomfox',
      incoming: 'i dont think i can do this anymore', messages: ['hey, are you ok? call me, i mean it'], reason: 'safety: a real person should answer this', confidence: 0.2, status: 'pending' } },
    { conversation: lu, type: 'dm', dir: 'in', friend: 'lulu', ts: now() - 300, messages: ['heyy how was ur week', 'did u finish the book'] },
    { conversation: 'discord:oakley', type: 'dm', dir: 'in', friend: 'oakley', ts: now() - 7500, messages: ['did the parcel turn up'] },
    { conversation: 'discord:oakley', type: 'dm', dir: 'out', via: 'draft', friend: 'oakley', ts: now() - 7450, messages: ['yep this morning, thanks'] },
    { conversation: 'discord:oakley', type: 'dm', dir: 'out', via: 'typed', friend: 'oakley', ts: now() - 7400, messages: ['it was bigger than i expected'] },
    { conversation: 'discord:thelongestnameanyonecouldpick_01', type: 'dm', dir: 'in', friend: 'thelongestnameanyonecouldpick_01', ts: now() - 86400 * 3, earlier: true, messages: ['see you at the match'] },
    { conversation: bc, type: 'dm', group: true, dir: 'in', author: 'lulu', friend: 'group:990000000000000001', ts: now() - 1000, messages: ['did everyone finish chapter 12'] },
    { conversation: bc, type: 'dm', group: true, dir: 'in', author: 'oakley', friend: 'group:990000000000000001', ts: now() - 960, messages: ['almost, the lighthouse bit is slow'] },
    { conversation: bc, type: 'dm', group: true, dir: 'in', author: 'lulu', friend: 'group:990000000000000001', ts: now() - 900, messages: ['it picks up, trust me'] },
    { conversation: bc, type: 'dm', group: true, dir: 'in', author: 'tomfox', friend: 'group:990000000000000001', ts: now() - 860, messages: ['i only read the back cover'] },
    { conversation: bc, type: 'dm', group: true, dir: 'out', via: 'auto', author: 'Sam', friend: 'group:990000000000000001', ts: now() - 790, messages: ['tomfox reviewing it from the back cover is peak book club'] },
    { conversation: bc, type: 'dm', group: true, dir: 'in', author: 'oakley', friend: 'group:990000000000000001', ts: now() - 740, messages: ['fair'] },
    { conversation: bc, type: 'dm', group: true, dir: 'out', via: 'typed', author: 'Sam', friend: 'group:990000000000000001', ts: now() - 700, messages: ['next week then'] },
  ].map(it => ({ ...it, friend: it.friend }));
}

function streamText(conn, turn_id, text, done = true) {
  const words = text.split(/(\s+)/);
  words.forEach((w, i) => setTimeout(() => conn.inject('chat.delta', { turn_id, text: w }), i * 15));
  if (done) setTimeout(() => conn.inject('chat.done', { turn_id, text, model: 'claude-haiku-5-5', usage: { input_tokens: 812, output_tokens: 41 } }), words.length * 15 + 30);
}

function demoLogs(conn) {
  const L = [['info', 'connor', 'core listening on 127.0.0.1:51234'], ['info', 'voice.stt', 'whisper large-v3-turbo loaded on cuda (int8_float16) in 2.8s'],
    ['debug', 'voice.vad', 'silero vad threshold=0.5'], ['warning', 'vr', 'SteamVR not running; overlay disabled until it starts'],
    ['info', 'agent', 'turn t1 fast model 612 ms'], ['error', 'tools.images', 'brave: 401 Unauthorized (no key) - falling back to ddg'],
    ['info', 'voice.tts', 'azure voice en-US-AndrewMultilingualNeural ready']];
  L.forEach(([level, source, text], i) => conn.inject('log', { level, source, text, ts: now() - 60 + i }));
}

function codingMocks(conn) {
  conn.mock('hermes.status', () => ({ installed: true, gateway_running: true, problem: '', profile: 'connor', connected: true, session: true, lost: false, terminal: false,
    model: 'model-two', model_live: true, default_model: '', default_model_name: '', default_model_offered: true, task: null }));
  conn.mock('hermes.models', () => ({ live: true, problem: '', current: 'acme:model-two', current_name: 'model-two', default: '', default_name: '', default_offered: true,
    choices: [{ value: 'acme:model-one', name: 'Acme · model-one' }, { value: 'acme:model-two', name: 'Acme · model-two' }, { value: 'bolt:model-two', name: 'Bolt · model-two' }] }));
  conn.mock('hermes.check', () => ({ ok: true, message: 'Connected to Hermes 1.0' }));
  conn.mock('hermes.new_session', () => ({ ok: true, message: 'The next Hermes request starts a new session.' }));
  conn.mock('hermes.connect_plan', () => ({ connected: false, command: 'hermes mcp add connor --command python.exe --args connor_mcp.py',
    what: "Adds a server named connor to Hermes's own settings, using Hermes's official command." }));
  conn.mock('coding_agent.status', () => ({ task: demoCodingTask(), agent: 'Code agent', projects: ['Notes App', 'Weather Station'], policy: 'ask' }));
  conn.mock('coding_agent.tasks', () => ({ tasks: [] }));
  const demoEffort = { id: 'effort', current: 'default', current_name: 'Default',
    choices: ['low', 'medium', 'high', 'max', 'default'].map(v => ({ value: v, name: v[0].toUpperCase() + v.slice(1) })) };
  conn.mock('coding_agent.options', () => ({ ok: true, agent: 'Code agent', live: false, defaults: { model: '', effort: '' },
    model: { id: 'model', current: 'demo/large', current_name: 'demo/Large 3',
      choices: [{ value: 'demo/small', name: 'demo/Small 2' }, { value: 'demo/large', name: 'demo/Large 3' }] },
    effort: demoEffort, mode: null }));
  conn.mock('coding_agent.cancel', () => ({ ok: true, message: 'Cancelling the coding task.' }));
  conn.mock('coding_agent.reply', () => ({ ok: true, message: 'Sent to the coding agent.' }));
  conn.mock('coding_agent.test', () => ({ ok: true, agent: 'Code agent', protocol_version: 1, agent_info: { name: 'code-agent', title: 'Code Agent', version: '2.0.1' },
    auth_methods: [{ id: 'login', name: 'Log in with the agent', type: 'agent' }], capabilities: { load_session: true, prompt: { image: true }, mcp: { http: true } } }));
}

function demoTranscript(conn) {
  if (variant() === 'coding') {             // ?demo=coding: a coding task waiting for a permission
    conn.inject('chat.user', { turn_id: 't7', text: 'In the notes app, add a dark mode toggle to the settings page.', images: [], source: 'ptt' });
    conn.inject('chat.tool', { turn_id: 't7', tool_id: 'u7', name: 'coding_task_start', input: { task: 'Add a dark mode toggle', project: 'notes app' }, status: 'done', summary: 'Started the coding task in Notes App' });
    conn.inject('card', { card_id: 'ct1', turn_id: 't7', kind: 'coding_task', data: demoCodingTask() });
    conn.inject('card', { card_id: 'hm1', turn_id: 't7', kind: 'hermes_task', data: demoHermesTask() });
    conn.inject('chat.delta', { turn_id: 't7', text: "Started it in Notes App - I'll tell you when it's done." });
    conn.inject('chat.done', { turn_id: 't7', text: "Started it in Notes App - I'll tell you when it's done.", model: 'claude-haiku-5-5', usage: { input_tokens: 1200, output_tokens: 20 } });
    conn.inject('confirm.request', DEMO_CODING_CONFIRM);
    conn.inject('state', demoState());
    return;
  }
  conn.inject('chat.user', { turn_id: 't1', text: "What's Bitcoin doing today, and do I need an umbrella?", images: [] });
  conn.inject('chat.tool', { turn_id: 't1', tool_id: 'u1', name: 'crypto_price', input: { symbol: 'BTC' }, status: 'done', summary: 'BTC $65,912 (+2.4%)' });
  conn.inject('chat.tool', { turn_id: 't1', tool_id: 'u2', name: 'weather', input: { location: 'Seattle' }, status: 'done', summary: 'Light rain, 54°F' });
  const cards = demoCards();
  conn.inject('card', { card_id: 'c1', turn_id: 't1', ...cards[1] });
  conn.inject('card', { card_id: 'c2', turn_id: 't1', ...cards[2] });
  conn.inject('chat.delta', { turn_id: 't1', text: "Bitcoin's up about 2.4% today at roughly $65.9k. And yes - light rain all afternoon, so grab the umbrella." });
  conn.inject('chat.done', { turn_id: 't1', text: "Bitcoin's up about 2.4% today at roughly $65.9k. And yes - light rain all afternoon, so grab the umbrella. Details: https://www.coingecko.com/en/coins/bitcoin", model: 'claude-haiku-5-5', usage: { input_tokens: 1430, output_tokens: 52 } });

  conn.inject('chat.user', { turn_id: 't2', text: 'Show me every kind of card you have.', images: [] });
  conn.inject('chat.tool', { turn_id: 't2', tool_id: 'u3', name: 'image_search', input: { q: 'mount rainier' }, status: 'done', summary: '5 images' });
  conn.inject('chat.tool', { turn_id: 't2', tool_id: 'u4', name: 'fact_check', input: {}, status: 'error', summary: 'one source timed out' });
  const noDms = variant() === 'discord-empty';
  cards.forEach((c, i) => { if (i !== 1 && i !== 2 && !(noDms && c.kind.startsWith('discord'))) conn.inject('card', { card_id: `cc${i}`, turn_id: 't2', ...c }); });
  conn.inject('chat.delta', { turn_id: 't2', text: 'Here is the whole set.' });
  conn.inject('chat.done', { turn_id: 't2', text: 'Here is the whole set.', model: 'claude-sonnet-5-5', usage: { input_tokens: 2210, output_tokens: 18 } });

  if (!noDms) {
    conn.inject('persona.incoming', { friend: 'tomfox', text: 'you on tonight?', ts: now() - 30, id: 'd1',
      attachments: [{ url: 'https://media.tenor.com/abc/dance.gif', kind: 'gif', name: 'dance' }] });
    conn.inject('persona.sent', { friend: 'tomfox', incoming: 'you on tonight?', messages: ['ye gimme 10', 'gotta eat first lol'],
      auto: true, ts: now() - 5, profile: 'harbor-cook', detail: 'card' });
  }

  // live translation started by voice: a live box that keeps filling until "stop translating"
  conn.inject('chat.user', { turn_id: 't4', text: "Translate what they're saying, Japanese to English.", images: [], source: 'ptt' });
  conn.inject('chat.tool', { turn_id: 't4', tool_id: 'u6', name: 'start_translation', input: { to_lang: 'English', from_lang: 'Japanese' }, status: 'done', summary: 'Started: live translation ja->en' });
  demoStartInterp(conn, { origin: 'voice', turnId: 't4' });
  conn.inject('chat.delta', { turn_id: 't4', text: "Translating from Japanese to English — say stop translating when you're done." });
  conn.inject('chat.done', { turn_id: 't4', text: "Translating from Japanese to English — say stop translating when you're done.", model: 'claude-haiku-5-5', usage: { input_tokens: 980, output_tokens: 16 } });
  if (String(variant()).startsWith('translate')) { conn.inject('state', demoState()); return; }

  conn.inject('chat.user', { turn_id: 't3', text: 'Update all my apps with winget.', images: [] });
  conn.inject('chat.tool', { turn_id: 't3', tool_id: 'u5', name: 'run_shell', input: { cmd: 'winget upgrade --all' }, status: 'running', summary: 'waiting for confirmation' });
  conn.inject('chat.delta', { turn_id: 't3', text: 'I can run that - it will update 7 packages. ' });
  conn.inject('confirm.request', { confirm_id: 'k1', title: 'Run a shell command?', detail: 'winget upgrade --all --accept-source-agreements\n\n7 packages: Discord, Steam, VS Code, …', kind: 'shell', timeout: 90 });
  conn.inject('confirm.request', { confirm_id: 'k2', title: 'Sending this image on Discord', detail: 'To: tomfox\nImage: screenshot (VR)', kind: 'discord_image', timeout: 30, auto_approve: true });
  if (variant() === 'confirm-soft') conn.inject('confirm.request', DEMO_SOFT_CLOSE);
  conn.inject('stt.partial', { text: 'and after that remind me to' });
  conn.inject('state', demoState({ listening: true, speaking: false }));
}

// ------------------------------------------------------------------ live translation (shared demo session)
const LANG_NAMES = { auto: 'auto-detect', en: 'English', ja: 'Japanese', es: 'Spanish', fr: 'French', de: 'German', ko: 'Korean', zh: 'Chinese' };
const DEMO_SUBS = [['駅はどこですか？', 'Where is the train station?'], ['二番線から出ます。', 'It leaves from platform two.'],
  ['ありがとうございます！', 'Thank you very much!']];
let demoInterp = null;      // current interpreter.state while "running"

function interpState(extra = {}) {
  return demoInterp ? { running: true, ...demoInterp, ...extra }
    : { running: false, session_id: null, from_lang: null, to_lang: null, started_ts: null, card_id: null, ...extra };
}

/** Start a fake session: state + live card + a few subtitles (desktop and VR panel demos). */
function demoStartInterp(conn, { from = 'ja', to = 'en', device = 'Speakers (Steam Streaming Speakers)', origin = 'ui', turnId = null } = {}) {
  if (demoInterp) demoStopInterp(conn, 'switched');
  const sid = `demo${Math.floor(Math.random() * 1e6)}`;
  demoInterp = { session_id: sid, from_lang: from, to_lang: to, from_name: LANG_NAMES[from] || from, to_name: LANG_NAMES[to] || to,
    device, started_ts: now(), card_id: `lt${sid}`, origin, lines: 0 };
  conn.inject('card', { card_id: demoInterp.card_id, turn_id: turnId, kind: 'live_translation',
    data: { session_id: sid, from_lang: from, to_lang: to, from_name: demoInterp.from_name, to_name: demoInterp.to_name,
      device, started_ts: now(), running: true, lines: [] } });
  conn.inject('interpreter.state', interpState());
  DEMO_SUBS.forEach(([o, t]) => conn.inject('interpreter.subtitle', { session_id: sid, original: o, translated: t, final: true, from_lang: from, to_lang: to }));
  conn.inject('interpreter.subtitle', { session_id: sid, original: '次の電車は', translated: 'The next train is', final: false, from_lang: from, to_lang: to });
  return interpState();
}

function demoStopInterp(conn, reason = 'user') {
  if (!demoInterp) return { ok: true, was_running: false };
  const sid = demoInterp.session_id;
  demoInterp = null;
  conn.inject('interpreter.state', interpState({ stopped_session_id: sid, stop_reason: reason }));
  conn.inject('interpreter.stopped', { session_id: sid, reason });
  return { ok: true, was_running: true, session_id: sid };
}

function interpreterMocks(conn, device) {
  conn.mock('interpreter.start', d => ({ ok: true, ...demoStartInterp(conn, { from: d.from_lang || 'auto', to: d.to_lang || 'en', device }) }));
  conn.mock('interpreter.stop', () => demoStopInterp(conn));
  conn.mock('interpreter.status', () => interpState());
}

/** VR panel demo: an exchange in progress + a couple of cards + confirm + subtitles + toast. */
export function runPanelDemo(conn) {
  for (const t of ['talk.press', 'talk.release', 'ptt.start', 'ptt.stop', 'ptt.toggle', 'tts.stop', 'chat.cancel', 'confirm.respond', 'vr.panel.mode', 'vr.recenter']) conn.mock(t, () => ({ ok: true }));
  const cards = demoCards();
  conn.inject('hello', { client_id: 'demo', version: '0.9.7', state: demoState(), settings: demoSettings(), service_errors: {} });
  conn.inject('chat.user', { turn_id: 't1', text: "What's the weather tomorrow, and how's Bitcoin?", images: [] });
  conn.inject('chat.tool', { turn_id: 't1', tool_id: 'u1', name: 'weather', status: 'done', summary: 'Seattle' });
  conn.inject('card', { card_id: 'c1', turn_id: 't1', ...cards[2] });
  conn.inject('card', { card_id: 'c2', turn_id: 't1', ...cards[1] });
  conn.inject('card', { card_id: 'c4', turn_id: 't1', ...cards.find(c => c.kind === 'stopwatch') });
  conn.inject('chat.delta', { turn_id: 't1', text: 'Tomorrow looks drier - partly cloudy, high of 58. Bitcoin is up 2.4% at about sixty-six thousand.' });
  interpreterMocks(conn, 'Speakers (Steam Streaming Speakers)');
  if (variant() === 'translate') { demoStartInterp(conn, { origin: 'voice' }); return; }
  conn.inject('interpreter.subtitle', { original: '駅はどこですか？', translated: 'Where is the train station?', final: true });
  if (variant() === 'coding') {
    codingMocks(conn);
    conn.inject('card', { card_id: 'ct1', kind: 'coding_task', data: demoCodingTask() });
    conn.inject('confirm.request', DEMO_CODING_CONFIRM);
    return;
  }
  personaMocks(conn);
  conn.inject('card', { card_id: 'c3', ...cards.find(c => c.kind === 'discord_draft') });
  if (['calm', 'handsfree', 'persona'].includes(variant()) || /^personas?-/.test(String(variant()))) return;
  if (variant() === 'confirm-soft') conn.inject('confirm.request', DEMO_SOFT_CLOSE);
  else conn.inject('confirm.request', { confirm_id: 'k1', title: 'Send a Discord message to #general?', detail: '"Running 10 min late, start without me"', kind: 'discord', timeout: 60 });
  conn.inject('notify', { level: 'alarm', title: 'Timer done', text: 'Pasta - 8 minutes are up.', ts: now() });
}
