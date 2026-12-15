// What a live clock says and when it next changes (timer countdowns, stopwatches). No DOM here; the
// clocks themselves are in cards.js.
//
// Exact text changes every second, which is nothing in a desktop window. On the VR panel every change
// is a whole 5.2 MB frame through Electron, the socket and an upload, whether anyone is looking or not,
// so the panel's clocks are coarse unless the wrist panel is in view (cards.js clocksInView): to the
// 10 seconds under a minute, then to the minute, then coarser still. They also change together, on the
// same wall-clock mark, so any number of them costs one frame.

const MIN = 60_000, HOUR = 3_600_000, DAY = 86_400_000;
const p = n => String(n).padStart(2, '0');

/** '07:12', '1:07:12', '2d 01:07:12'. round: Math.round counting down, Math.floor counting up. */
export function exactText(ms, round = Math.round) {
  const s = Math.max(0, round(ms / 1000));
  const d = Math.floor(s / 86400), hh = Math.floor((s % 86400) / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60;
  return d ? `${d}d ${p(hh)}:${p(mm)}:${p(ss)}` : hh ? `${hh}:${p(mm)}:${p(ss)}` : `${p(mm)}:${p(ss)}`;
}

/** A time that has stopped moving, to the tenth: '04:12.3', '1:04:12.3'. */
export function tenthsText(ms) {
  const tenths = Math.round(Math.max(0, ms) / 100);
  const t = tenths % 10, s = Math.floor(tenths / 10);
  const hh = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60;
  return hh ? `${hh}:${p(mm)}:${p(ss)}.${t}` : `${p(mm)}:${p(ss)}.${t}`;
}

/** How far apart a coarse clock's changes are, at this reading. */
export function coarseStep(ms) {
  return ms < MIN ? 10_000 : ms < HOUR ? MIN : ms < DAY ? 5 * MIN : HOUR;
}

function coarseWords(ms) {
  if (ms < MIN) return `0:${p(ms / 1000)}`;
  if (ms < HOUR) return `${ms / MIN} min`;
  if (ms < DAY) return `${Math.floor(ms / HOUR)} h ${p(Math.round((ms % HOUR) / MIN))} min`;
  return `${Math.floor(ms / DAY)} d ${p(Math.round((ms % DAY) / HOUR))} h`;
}

const toStep = (ms, round) => {
  const v = Math.max(0, ms), step = coarseStep(v);
  return round(v / step) * step;
};

/** Time left, rounded up: a timer never claims less than it has. */
export const coarseDown = ms => coarseWords(toStep(ms, Math.ceil));

/** Time gone, rounded down: a stopwatch never claims more than it has. */
export const coarseUp = ms => coarseWords(toStep(ms, Math.floor));

/** ms until the next shared mark. spans: each live clock's current reading. None yet: the short step,
 *  since a card on its way to the page is new. */
export function nextCoarseTick(spans, now) {
  const step = spans.length ? Math.min(...spans.map(s => coarseStep(Math.max(0, s)))) : 10_000;
  return step - (now % step);
}
