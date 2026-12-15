// What the status bar says about speech and about Connor's own cost. The text is made by pure functions (the
// demo checks call them with the core's payloads); the one DOM part is connorCell(), the USE cell.
import { h, clear } from './dom.js';
import { isUnavailable } from './ws.js';

// "en-US-AndrewMultilingualNeural" -> "AndrewMultilingual"; never an empty cell
export function shortVoice(v) {
  return String(v || '').replace(/^[a-z]{2,3}-[A-Z]{2,}-/, '').replace(/Neural$/, '') || '–';
}

// ------------------------------------------------------------------ speech output
const SHORT = { azure: 'azure', elevenlabs: 'elevenlabs', kokoro: 'kokoro', sapi: 'windows', pocket: 'pocket', gptsovits: 'gptsovits' };

/** "provider · voice" for the voice that speaks. `name` is what the core says to show: an imported voice's own
 *  name (never its id or its folder), Kokoro's and Azure's voice, ElevenLabs' display name; a Windows voice's id is a
 *  registry path, so it never shows. */
function speaks(provider, name) {
  if (provider === 'sapi') return 'windows voice';
  if (provider === 'kokoro') return `kokoro · ${name || 'af_heart'}`;
  if (provider === 'azure') return `azure · ${shortVoice(name)}`;
  if (provider === 'elevenlabs' || provider === 'pocket' || provider === 'gptsovits') return `${provider} · ${name || 'no voice'}`;
  return String(provider || '–');
}

/**
 * The TTS cell: {text, title}. Three sources, newest wins:
 *   spoke  the last `tts.voice` event: the voice that really played (provider, voice, name, and what was chosen and
 *          whether it is still loading)
 *   st     the last `tts.status` event: who would speak now, with the Connor voice's own engine applied
 *   tts    settings.tts, only until the core has said anything
 * When the chosen engine isn't the one speaking: "pocket loading · kokoro", the engine that does speak last.
 */
export function ttsCell(tts, st, spoke) {
  tts = tts || {};
  if (tts.enabled === false || (st && st.enabled === false)) return { text: 'muted', title: 'Spoken replies are off' };
  let provider, name, wanted, loading;
  if (spoke && spoke.provider) {
    provider = spoke.provider;
    wanted = spoke.wanted || provider;
    loading = !!spoke.loading;
    name = spoke.name !== undefined ? spoke.name : (provider === 'azure' || provider === 'kokoro' ? spoke.voice : '');
  } else if (st) {
    if (!st.speaking_with) return { text: 'text only', title: 'Nothing can speak, so replies stay text. The Voice tab says why.' };
    provider = st.speaking_with;
    wanted = st.wanted || st.chosen || provider;
    loading = !!st.loading;
    name = st.speaking_voice !== undefined ? st.speaking_voice : (provider === 'azure' ? tts.azure_voice : provider === 'kokoro' ? tts.kokoro_voice : '');
  } else {
    provider = tts.provider;
    wanted = provider;
    name = provider === 'kokoro' ? tts.kokoro_voice : provider === 'azure' ? tts.azure_voice : '';
    if (provider === 'pocket' || provider === 'gptsovits') return { text: provider, title: 'Speech output' };
  }
  if (wanted && wanted !== provider) {
    const state = loading ? 'loading' : 'not ready';
    return { text: `${SHORT[wanted] || wanted} ${state} · ${SHORT[provider] || provider}`,
      title: `${SHORT[wanted] || wanted} is chosen but ${loading ? 'still loading' : 'not ready'}, so ${speaks(provider, name)} speaks until it is` };
  }
  const text = speaks(provider, name);
  return { text, title: `Speaking with ${text}` };
}

// ------------------------------------------------------------------ Connor's own cost
/** 1536 -> "1.5 GB", 640 -> "640 MB"; "" when the core doesn't know. */
export function formatMb(mb) {
  if (mb === null || mb === undefined || !Number.isFinite(Number(mb))) return '';
  const v = Number(mb);
  return v >= 1024 ? `${(v / 1024).toFixed(1)} GB` : `${Math.round(v)} MB`;
}

/** 3.96 -> "4%", 38.2 -> "38%", 0.4 -> "0.4%" (under 1% a whole number would say 0 or 1), 0 -> "0%". */
export function formatPct(p) {
  if (p === null || p === undefined || !Number.isFinite(Number(p))) return '';
  const v = Number(p);
  return v > 0 && v < 1 ? `${v.toFixed(1)}%` : `${Math.round(v)}%`;
}

/** The same size for the cell itself, where room is short: 1536 -> "1.5G", 640 -> "640M". */
export function formatMbShort(mb) {
  if (mb === null || mb === undefined || !Number.isFinite(Number(mb))) return '';
  const v = Number(mb);
  return v >= 1024 ? `${(v / 1024).toFixed(1)}G` : `${Math.round(v)}M`;
}

/** The fields of the USE cell, in order, a field the core sent as null left out (never the whole card's figure).
 *  `line` is the full wording (tooltip), `short` what the cell shows. */
export function connorFields(u) {
  if (!u) return [];
  const out = [];
  const add = (key, label, text, short) => { if (text) out.push({ key, label, text, line: `${label} ${text}`, short: `${label} ${short || text}` }); };
  add('cpu', 'CPU', formatPct(u.cpu_pct));
  add('ram', 'RAM', formatMb(u.ram_mb), formatMbShort(u.ram_mb));
  add('vram', 'VRAM', formatMb(u.vram_mb), formatMbShort(u.vram_mb));
  add('gpu', 'GPU', formatPct(u.gpu_pct));
  return out;
}

/** What the cell shows when the bar is full: CPU and VRAM only (RAM and GPU are in the tooltip). With neither measured
 *  the cell keeps what it has. */
export function compactFields(fields) {
  const keep = fields.filter(x => x.key === 'cpu' || x.key === 'vram');
  return keep.length ? keep : fields;
}

/** Something on the graphics card that Unload lets go of. */
export function unloadable(u) {
  return !!(u && Array.isArray(u.loaded) && u.loaded.some(m => m && m.where === 'gpu'));
}

/** The hover text: Connor's numbers, the whole card as a separate line, the loaded models and what Unload does. */
export function connorTitle(u) {
  if (!u) return '';
  const f = connorFields(u);
  const lines = [`Connor’s own use: ${f.length ? f.map(x => x.line).join(' · ') : 'nothing measured yet'}`,
    'All of its programs together.'];
  if (u.vram_mb === null || u.vram_mb === undefined) lines.push('This PC can’t say how much video memory is Connor’s, so none is shown.');
  if (u.gpu_name) {
    const used = formatMb(u.gpu_vram_used_mb), total = formatMb(u.gpu_vram_total_mb);
    lines.push('', `Graphics card (all programs): ${u.gpu_name}${used && total ? `, ${used} of ${total} video memory in use` : ''}`);
  } else {
    lines.push('', 'No NVIDIA graphics card found.');
  }
  const models = (u.loaded || []).filter(Boolean);
  lines.push('', models.length ? 'Loaded models:' : 'No models loaded right now.');
  for (const m of models) {
    const where = m.where === 'gpu' ? (formatMb(m.vram_mb) ? `${formatMb(m.vram_mb)} video memory` : 'on the graphics card') : 'on the processor';
    lines.push(`  ${m.name}: ${where}${m.busy ? ' (in use now)' : ''}`);
  }
  if (unloadable(u)) lines.push('', 'Unload lets go of the models on the graphics card. Each reloads when next used.');
  return lines.join('\n');
}

/** What an Unload answer says, for a toast: [text, level]. The core's own sentence when it sent one. */
export function unloadToast(r) {
  r = r || {};
  const skipped = Array.isArray(r.skipped) ? r.skipped : [];
  const refused = skipped.filter(s => s && (s.reason === 'busy' || s.reason === 'failed' || s.reason === 'unknown'));
  let text = r.message ? String(r.message) : '';
  if (!text) {
    const freed = Array.isArray(r.freed) ? r.freed : [];
    const parts = [];
    if (freed.length) {
      parts.push(`Unloaded ${freed.map(f => f.name + (formatMb(f.vram_mb) ? ` (${formatMb(f.vram_mb)})` : '')).join(', ')}. They reload when next used.`);
    }
    for (const s of refused) parts.push(s.message || `${s.name} wasn’t unloaded.`);
    text = parts.join(' ') || 'Nothing was loaded on the graphics card.';
  }
  return [text, (r.ok === false || refused.length) ? 'warn' : 'info'];
}

/**
 * The USE cell of the status bar. Asks the core for updates only while the window is visible and the core is
 * there (resources.subscribe, resources.unsubscribe), draws each resources.update, and hides itself with an older
 * core that has no such command. `toast` shows what Unload freed or why it was refused.
 */
export function connorCell(conn, toast) {
  const fields = h('span.res-fields');
  const cell = h('div.sb.res.hidden', { title: '' }, h('span.pixel', 'USE'), fields);
  let last = null, subscribed = false, gone = false, unloading = false, compact = false;

  const draw = () => {
    clear(fields);
    const all = connorFields(last);
    const f = compact ? compactFields(all) : all;
    f.forEach((x, i) => {
      if (i) fields.append(h('span.dim', ' · '));
      fields.append(h(`span.res-${x.key}`, x.short));
      if (x.key === 'vram' && unloadable(last)) fields.append(unloadBtn());
    });
    if (unloadable(last) && !f.some(x => x.key === 'vram')) fields.append(' ', unloadBtn());
  };

  // All four figures when the bar has room for them, else CPU and VRAM (the tooltip always has all four). Measured, not
  // guessed: the cell is the first one in the bar to shrink (app.css), so "it overflows" means "the bar is full".
  const fit = () => {
    if (!last || cell.classList.contains('hidden')) return;
    compact = false;
    draw();
    if (fields.scrollWidth > fields.clientWidth) { compact = true; draw(); }      // the fields are what shrinks and cuts
  };

  const render = u => {
    last = u || null;
    if (!last || !connorFields(last).length) { clear(fields); cell.classList.add('hidden'); return; }
    cell.classList.remove('hidden');
    cell.title = connorTitle(last);
    fit();
  };

  const unloadBtn = () => h('button.small.res-unload', {
    title: 'Let go of the models on the graphics card. Each reloads when next used.',
    disabled: unloading,
    onclick: unload,
  }, 'Unload');

  async function unload() {
    if (unloading) return;
    unloading = true;
    render(last);
    try {
      const r = await conn.request('resources.unload', {}, { timeout: 30000 });
      const [text, level] = unloadToast(r);
      toast(text, level, 'Unload');
      if (r && r.sample) render(r.sample);
    } catch (e) {
      toast(isUnavailable(e) ? 'Core not connected, so nothing was unloaded.' : String((e && e.message) || e), 'err', 'Unload');
    } finally {
      unloading = false;
      render(last);
    }
  }

  const visible = () => document.visibilityState !== 'hidden';
  async function sync() {                     // subscribed exactly while the window is visible
    if (visible() && !subscribed && !gone) {
      subscribed = true;
      try {
        const u = await conn.request('resources.subscribe', {}, { timeout: 5000 });
        if (u && typeof u === 'object') render(u);
      } catch (e) {
        subscribed = false;
        if (!isUnavailable(e) && !/not connected|timeout/.test(String((e && e.message) || e))) gone = true;   // an older core: stay hidden
      }
    } else if (!visible() && subscribed) {
      subscribed = false;
      conn.request('resources.unsubscribe', {}, { timeout: 3000 }).catch(() => {});
    }
  }

  conn.on('resources.update', render);
  document.addEventListener('visibilitychange', sync);
  window.addEventListener('resize', fit);            // and with every update (about every 2 s), when another cell's text changed
  conn.onStatus(({ status }) => {
    if (status === 'open') { gone = false; subscribed = false; sync(); }
    else { subscribed = false; render(null); }       // the core's subscription ended with the socket; no stale numbers
  });
  sync();
  return cell;
}
