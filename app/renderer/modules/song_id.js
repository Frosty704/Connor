// Song ID module UI: the "song" card and a pointer to its settings. The device it listens to is
// the shared "Listen to" box in the Voice tab (also used by live translation); its one setting,
// the API host, is in the Advanced tab.
import { defineModule } from './registry.js';
import { cardKit } from '../cards.js';
import { h } from '../dom.js';

const { str, img, safeImg, safeUrl, openExternal, openLightbox } = cardKit;

function song(d) {
  const title = str(d.title) || 'Unknown song';
  const meta = [d.album, d.year].map(str).filter(Boolean).join(' · ');
  const links = [
    ['Apple Music', d.apple_music_url], ['Spotify', d.spotify_url],
    ['YouTube', d.youtube_url], ['Shazam', d.shazam_url],
  ].filter(([, u]) => safeUrl(u));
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
        (meta || d.genre) && h('div.sub', [meta, str(d.genre)].filter(Boolean).join(' · ')),
        links.length ? h('div.slinks', links.map(([label, u]) =>
          h('button.small', { title: safeUrl(u), onclick: () => openExternal(u) }, label))) : null,
        h('div.sub.ssrc', { title: str(d.device) },
          d.device ? `heard on ${str(d.device)}` : d.source === 'mic' ? 'heard through the microphone' : 'heard on this PC'))),
  };
}

function section(body, m) {
  const devNote = h('span.dim');
  m.store.watch('settings', s => {
    const dev = s.stt && s.stt.listen_device;
    devNote.textContent = dev ? `Listening to ${dev.replace(/^\w+:/, '')}.` : 'Listening to the Automatic device.';
  });
  body.append(h('div.row', h('button.small', { onclick: () => m.ctx.switchTab('voice') }, 'Listen-to device…'), devNote),
    h('div.hint', 'Ask “what song is this?”. Needs a RapidAPI Shazam key (Keys tab). The API host is in the Advanced tab.'));
}

defineModule({
  id: 'song_id',
  section,
  cards: { song },
  cardOpts: { song: { label: 'song' } },
});
