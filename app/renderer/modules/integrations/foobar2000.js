// foobar2000 integration UI (MCP servers section): playlist / autostart settings and the music
// status + Test inside the foobar2000 server entry, and the "music_track" card.
import { defineIntegration } from '../integrations.js';
import { cardKit } from '../../cards.js';
import { h } from '../../dom.js';
import { isUnavailable } from '../../ws.js';

const { str, num, img, safeImg, openLightbox } = cardKit;

function musicTrack(d) {
  const title = str(d.title) || 'Unknown track';
  const state = ['playing', 'paused', 'queued', 'stopped'].includes(d.state) ? d.state : 'playing';
  const pos = d.position && d.duration ? `${str(d.position)} / ${str(d.duration)}` : '';
  const queued = num(d.queued) > 1 ? `${num(d.queued)} tracks in ${str(d.playlist) || 'the queue'}` : (d.playlist ? str(d.playlist) : '');
  const cover = safeImg(d.cover_url)
    ? (() => {
      const i = img(d.cover_url, { class: 'scover', alt: `${title} cover` });
      i.addEventListener('click', () => openLightbox(d.cover_url, title));
      return i;
    })()
    : h('div.scover.snone', '♪');
  return {
    title: d.artist ? `${title} · ${str(d.artist)}` : title,
    body: h('div.song',
      cover,
      h('div.sinfo',
        h('div.stitle', title),
        d.artist && h('div.sartist', str(d.artist)),
        d.album && h('div.sub', str(d.album)),
        d.what && h('div.sub', str(d.what)),
        h('div.sub.mstate',
          h(`span.stamp.${state === 'paused' || state === 'stopped' ? 'down' : 'up'}`, state.toUpperCase()),
          [str(d.source) || 'foobar2000', pos, queued].filter(Boolean).join(' · ')))),
  };
}

const BADGE = { connected: ['', 'connected'], not_running: ['warn', 'not running'], server_off: ['bad', 'ai server off'],
  not_installed: ['bad', 'not found'], unknown: ['', 'idle'], error: ['bad', 'error'] };

function section(body, ix) {
  const dot = h('span.badge', h('b', 'fb2k'), h('i', '…'));
  const status = h('span.dim', 'Checking…');
  function show(st, extra) {
    if (!st) return;
    const [cls, word] = BADGE[st.state] || ['', st.state];
    dot.className = `badge${cls ? ` ${cls}` : ''}`;
    dot.lastChild.textContent = word;
    const bits = [st.message || st.state];
    if (st.server && st.server.name) bits.push(`${st.server.name} ${st.server.version || ''}`.trim());
    if (st.library_tracks != null) bits.push(`${st.library_tracks} tracks`);
    if (extra) bits.push(extra);
    status.textContent = bits.join(' · ');
    status.title = st.detail || '';
  }
  const off = why => { dot.className = 'badge off'; dot.lastChild.textContent = 'off'; status.textContent = why; };
  async function load() {
    if (!ix.isRunning()) return off('MCP servers module off.');
    if (ix.server.enabled === false) return off('Server entry off.');
    try { show(await ix.request('music.status', {}, { timeout: 15000 })); }
    catch (e) {
      dot.className = 'badge'; dot.lastChild.textContent = 'n/a';
      status.textContent = isUnavailable(e) ? 'Not attached yet (or core not connected).' : e.message;
    }
  }
  const test = h('button.small', {
    onclick: async () => {
      test.disabled = true;
      status.textContent = 'Testing…';
      try {
        const r = await ix.request('music.test', {}, { timeout: 20000 });
        show(r.status, r.ok ? `volume ${r.volume_db != null ? `${Number(r.volume_db).toFixed(1)} dB` : '?'}${r.muted ? ' (muted)' : ''}` : '');
        ix.toast(r.ok ? `foobar2000 connected: ${r.library_tracks} tracks in the library.` : (r.error || 'foobar2000 is not reachable.'), r.ok ? 'info' : 'warn');
      } catch (e) {
        ix.toast(isUnavailable(e) ? 'The foobar2000 integration is not attached.' : e.message, 'warn');
        load();
      } finally { test.disabled = false; }
    },
  }, 'Test music');
  const playlist = h('input', { type: 'text', style: { width: '130px' }, value: ix.value('playlist') || 'Connor' });
  playlist.addEventListener('change', () => {
    const v = playlist.value.trim();
    if (!v) { playlist.value = ix.value('playlist') || 'Connor'; return; }
    ix.save({ playlist: v });
  });
  const auto = h('input', { type: 'checkbox', checked: ix.value('autostart') !== false });
  auto.addEventListener('change', () => ix.save({ autostart: auto.checked }));
  ix.onInfo(inf => { if (inf && inf.integration && inf.integration.info && inf.integration.info.state) show(inf.integration.info); });
  body.append(h('div.form',
    h('label', 'Playlist:'), h('div.row', playlist, h('span.dim', 'Connor queues here (the only playlist it clears)')),
    h('label', 'Autostart:'), h('label.check', auto, 'Start foobar2000 when I ask for music'),
    h('label', 'Music:'), h('div.row', dot, status, h('span.grow'), test, h('button.small', { onclick: load }, 'Refresh'))),
  h('div.hint', 'Needs the foo_ai component in foobar2000 with its server on: ', h('span.path', 'Preferences → Tools → AI'),
    '. Your own playlists are only ever started, never edited. Library artists help speech recognition.'));
  load();
}

defineIntegration({
  id: 'foobar2000',
  section,
  cards: { music_track: musicTrack },
  cardOpts: { music_track: { label: 'music' } },
});
