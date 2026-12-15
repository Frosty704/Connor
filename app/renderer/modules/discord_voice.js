// Which voice answered a Discord message, for the Discord tab's Recent activity and Chat's Discord sub-tab.
// The core writes the profile id and the detail (card or full) into the log row's meta when it writes a
// reply (persona.log rows and the sub-tab's auto-sent items carry them as profile and detail). Rows from
// before that carry neither, and show nothing. personas.list gives the name each id goes by.
import { h } from '../dom.js';

const DETAIL_WORDS = { card: 'short card', full: 'full text' };
let names = null;        // profile id -> display name, from the last personas.list
let loading = null;

/** Ask personas.list once (again when asked to, or after a failure). Never rejects. */
export function loadVoices(conn, again = false) {
  if (!loading || again) {
    loading = conn.request('personas.list')
      .then(r => { names = new Map((r.profiles || []).map(p => [p.id, p.name])); return names; })
      .catch(() => { loading = null; return names || new Map(); });
  }
  return loading;
}

/** Is this id known (yours always is)? A false answer after a list was loaded means a profile made or deleted since. */
export const hasVoice = id => id === 'me' || !!(names && names.has(id));

/** The name a profile id goes by: yours is "You". A profile that's gone shows its id, as the friends table does. */
export function voiceName(id) {
  if (!id) return '';
  if (id === 'me') return 'You';
  return (names && names.get(id)) || id;
}

export const detailWord = detail => DETAIL_WORDS[detail] || '';

/** "You · full text", or '' when the row has no voice (an older row, or nothing was generated). */
export function voiceText(profile, detail) {
  if (!profile) return '';
  const d = detailWord(detail);
  return d ? `${voiceName(profile)} · ${d}` : voiceName(profile);
}

/** A small note for the "auto sent" badge in the chat, naming the voice. It fills itself in once the names
 *  are known, and names the voice in the badge's tooltip too. null when there is no voice to name. */
export function voiceNote(conn, profile, detail, badge) {
  if (!profile) return null;
  const note = h('span.voice.dim');
  const paint = () => {
    const d = detailWord(detail);
    note.textContent = `as ${voiceName(profile)}`;
    note.title = `Written in the voice of ${voiceName(profile)}${d ? `, sending the ${d}` : ''}.`;
    if (badge) badge.title = `Sent automatically by Connor, as ${voiceName(profile)}${d ? ` (${d})` : ''}`;
  };
  paint();
  loadVoices(conn).then(paint);
  return note;
}
