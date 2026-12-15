// Deleted captures. The VR tab can delete a capture (or all of them); core answers `vr.capture.deleted {ids}`.
// Every picture of that capture that is on screen (a capture card, a chat attachment, a QR or text card made
// from it) turns into the plain note "Image deleted" instead of a broken image, and a card drawn later from
// the chat history does the same for a capture that was deleted before.
import { h } from './dom.js';

export const GONE_TEXT = 'Image deleted';

const gone = new Set();     // capture ids deleted while this window has been open

/** The note that takes a deleted capture's place. */
export function goneNote() {
  return h('div.well.sub.capgone', { role: 'img', 'aria-label': GONE_TEXT }, GONE_TEXT);
}

/** 1536 -> '2 KB', 3 * 1024 * 1024 -> '3.0 MB': how much disk the captures take. */
export function diskText(bytes) {
  const b = Math.max(0, Number(bytes) || 0);
  if (b >= 1024 ** 3) return `${(b / 1024 ** 3).toFixed(1)} GB`;
  if (b >= 1024 ** 2) return `${(b / 1024 ** 2).toFixed(1)} MB`;
  return `${b ? Math.max(1, Math.round(b / 1024)) : 0} KB`;
}

export const isGone = id => !!id && gone.has(String(id));

/** 'http://127.0.0.1:1/files/captures/20261215-010203-123.png?token=x' -> '20261215-010203-123' ('' for any other URL). */
export function captureIdOfUrl(url) {
  const m = /\/files\/captures\/([^/?#]+)\.png(?:[?#]|$)/i.exec(String(url || ''));
  if (!m) return '';
  try { return decodeURIComponent(m[1]); } catch { return m[1]; }
}

/**
 * Turn every picture of these captures under `root` into the note, and take away what only makes sense with a
 * picture ("Ask about this..."). Remembers the ids for pictures drawn later.
 * @param {string[]} ids
 */
export function markGone(ids, root = document) {
  const set = new Set((ids || []).map(String));
  for (const id of set) gone.add(id);
  if (!set.size) return;
  for (const el of root.querySelectorAll('img, [data-capture-id]')) {
    const id = el.dataset.captureId || (el.tagName === 'IMG' ? captureIdOfUrl(el.getAttribute('src')) : '');
    if (id && set.has(id)) el.replaceWith(goneNote());
  }
  for (const el of root.querySelectorAll('[data-capture-ask]')) {
    if (set.has(el.dataset.captureAsk)) el.remove();
  }
}
