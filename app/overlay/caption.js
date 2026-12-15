// The transcription caption on the desktop overlay page: what Connor heard, and its reply under it,
// one block that moves as one. Its own element, beside the cards: it sits under a card, a card never
// ends it, and it never covers one. The core decides the text and when it goes (connor/caption.py);
// this draws it. Changing the text animates nothing, and with the block gone nothing runs here.
import { h } from '../renderer/dom.js';

const OUT_MS = 320;       // fallback for a retract whose transitionend never comes

/** @param {HTMLElement} host @param {() => void} onGone  it has finished leaving */
export function captionController(host, onGone) {
  const line = h('span');
  const heard = h('div.capline', h('div.t', line));
  const said = h('div.t');
  const pager = h('div.pager');
  const answer = h('div.capline.capreply', said, pager);
  const box = h('div.capblock', heard, answer);
  let timer = null;
  let up = false;

  const leftPage = () => { clearTimeout(timer); timer = null; box.remove(); };
  const finish = () => {
    if (up || !box.isConnected) return;
    leftPage();
    box.classList.remove('out');
    onGone();
  };
  box.addEventListener('transitionend', e => { if (e.target === box && e.propertyName === 'transform') finish(); });

  return {
    /** {text, state: listening | partial | final, reply?, page?}. A turn Connor started has no text.
     *  `reply` is one page of a long answer, which the core has cut to fit; `page` is its `2 / 4`. */
    show(m) {
      clearTimeout(timer);
      timer = null;
      line.textContent = m.text || '';
      heard.className = `capline ${m.state || 'partial'}`;
      heard.hidden = !m.text;
      said.textContent = m.reply || '';
      pager.textContent = m.page || '';
      pager.hidden = !m.reply || !m.page;
      answer.hidden = !m.reply;
      box.className = 'capblock';                             // the same element, so a retract stops here
      if (!box.isConnected) {
        host.append(box);
        box.getBoundingClientRect();                          // commit the start so the drop animates
      }
      box.classList.add('in');
      up = true;
    },
    hide() {
      if (!up) return;
      up = false;
      box.classList.remove('in');
      box.classList.add('out');
      timer = setTimeout(finish, OUT_MS);
    },
    /** Gone now, no animation (sleep, lock, the core went away). */
    clear() {
      up = false;
      leftPage();
    },
    /** How far below the top it hangs: the height of the card above it. */
    place(px) {
      host.style.transform = px ? `translateY(${px}px)` : '';
    },
    get busy() { return box.isConnected; },
  };
}
