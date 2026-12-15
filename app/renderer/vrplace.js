// The drawing in the VR tab that shows where the subtitles and the answer cards float: a frame for what is
// seen with the headset on, a line at eye level, and a box for each, placed and sized the way the sliders say.
// Pure numbers (no DOM), so the page draws them and a test can read them. Perspective is faked with one
// division: what is `d` metres away, `x` metres across and `y` metres up appears `x / d` and `y / d`
// across the frame, so closer is bigger and the same height looks higher the nearer it is.

// Half the view the frame shows, as a fraction of the distance (tangent): about 32 degrees to each side.
export const HALF_W = 0.62;
export const HALF_H = 0.465;              // a 4:3 frame
export const FRAME_ASPECT = HALF_H / HALF_W;

// What the real overlays measure (core/connor/vr/runtime.py CAPTION_WIDTH_M, POPUP_WIDTH_M; render.py
// TRANSCRIPT_W / TRANSCRIPT_REPLY_H; a pop-up card is about three quarters as tall as it is wide). A test
// compares the first three with the core.
export const CAPTION_WIDTH_M = 0.36;
export const CARD_WIDTH_M = 0.40;
export const CAPTION_ASPECT = 288 / 640;  // the tallest block: what was heard and a reply under it
export const SAID_SHARE = 88 / 288;       // of that block's height, what was heard
export const CARD_ASPECT = 0.75;

const num = (v, d) => (Number.isFinite(+v) && v !== null && v !== '' ? +v : d);

// One box, in percent of the frame (left, top, width, height). `top` is metres above the eye line of the
// box's top edge; the width is metres at `dist`.
function box(widthM, aspect, topM, distM) {
  const d = Math.max(0.05, distM);
  const w = widthM / d / (2 * HALF_W) * 100;
  const h = widthM * aspect / d / (2 * HALF_H) * 100;
  return { left: 50 - w / 2, top: 50 - topM / d / HALF_H * 50, width: w, height: h };
}

// v: the six settings (vr.caption_height_m ... vr.popup_size_pct), any missing one at its default.
export function previewBoxes(v = {}) {
  const capD = num(v.caption_distance_m, 0.85), popD = num(v.popup_distance_m, 0.8);
  const capW = CAPTION_WIDTH_M * num(v.caption_size_pct, 100) / 100;
  const popW = CARD_WIDTH_M * num(v.popup_size_pct, 100) / 100;
  const sub = box(capW, CAPTION_ASPECT, num(v.caption_height_m, 0.25), capD);
  // a card is placed by its middle, a subtitle block by its top edge
  const card = box(popW, CARD_ASPECT, num(v.popup_height_m, -0.18) + popW * CARD_ASPECT / 2, popD);
  return { subtitles: sub, card, eye: 50, saidShare: SAID_SHARE };
}

// Say it in words: "25 cm above eye level".
export function heightWords(cm) {
  const n = Math.round(cm);
  return n === 0 ? 'at eye level' : n > 0 ? `${n} cm up` : `${-n} cm down`;
}
