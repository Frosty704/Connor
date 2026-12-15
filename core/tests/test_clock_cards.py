"""Timer and stopwatch cards: the real app/renderer/cards.js and clocks.js under node, on a small fake
DOM, because what matters here is which text changes when, and when the page stops ticking. Each
change of text on the VR panel is a 5.2 MB frame. demo.js runChecks covers the same cards in the real
window.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RENDERER = ROOT / "app" / "renderer"

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="needs node")

# Just enough DOM for dom.js's h(): elements, classes, data attributes, and the selectors cards.js asks
# for. Time is a number the script moves: setTimeout waits on it, nothing really waits.
FAKE_DOM = r"""
class Node {}
class Text extends Node { constructor(t) { super(); this.data = String(t); this.parentNode = null; } }
class Element extends Node {
  constructor(tag) { super(); this.tag = tag; this.kids = []; this.parentNode = null; this.attrs = {}; this.dataset = {};
    this.style = {}; this.listeners = {};
    const self = this;
    this.classList = {
      add(...c) { for (const x of c) if (!self.classes().includes(x)) self.attrs.class = [...self.classes(), x].join(' '); },
      remove(...c) { self.attrs.class = self.classes().filter(x => !c.includes(x)).join(' '); },
      contains(x) { return self.classes().includes(x); },
      toggle(x, on) { if (on) this.add(x); else this.remove(x); },
    };
    this.textWrites = 0;
  }
  classes() { return (this.attrs.class || '').split(' ').filter(Boolean); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  append(...c) { for (const x of c) { const n = x instanceof Node ? x : new Text(x); n.parentNode = this; this.kids.push(n); } }
  prepend(...c) { for (const x of c.reverse()) { const n = x instanceof Node ? x : new Text(x); n.parentNode = this; this.kids.unshift(n); } }
  remove() { if (this.parentNode) this.parentNode.kids = this.parentNode.kids.filter(k => k !== this); this.parentNode = null; }
  removeChild(k) { this.kids = this.kids.filter(x => x !== k); k.parentNode = null; return k; }
  get firstChild() { return this.kids[0] || null; }
  get textContent() { return this.kids.map(k => (k instanceof Text ? k.data : k.textContent)).join(''); }
  set textContent(v) { this.kids = []; this.textWrites++; if (v !== '') this.append(new Text(v)); }
  get all() { return this.kids.filter(k => k instanceof Element).flatMap(k => [k, ...k.all]); }
  matches(sel) {
    const m = /^([a-z]*)((?:\.[\w-]+)*)((?:\[[^\]]+\])*)$/.exec(sel.trim());
    if (!m) throw new Error('fake DOM cannot match ' + sel);
    if (m[1] && m[1] !== this.tag) return false;
    for (const c of (m[2].match(/\.[\w-]+/g) || [])) if (!this.classes().includes(c.slice(1))) return false;
    for (const a of (m[3].match(/\[[^\]]+\]/g) || [])) {
      const [, name, want] = /^\[data-([\w-]+)(?:="?([^"\]]*)"?)?\]$/.exec(a) || [];
      if (!name) throw new Error('fake DOM cannot match ' + a);
      const key = name.replace(/-(\w)/g, (_, x) => x.toUpperCase());
      if (!(key in this.dataset)) return false;
      if (want !== undefined && String(this.dataset[key]) !== want) return false;
    }
    return true;
  }
  querySelectorAll(sel) {
    return this.all.filter(e => sel.split(',').some(one => {
      const parts = one.trim().split(/\s+/);
      if (!e.matches(parts[parts.length - 1])) return false;
      let p = e.parentNode, i = parts.length - 2;
      while (i >= 0 && p) { if (p.matches && p.matches(parts[i])) i--; p = p.parentNode; }
      return i < 0;
    }));
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  get isConnected() { let p = this; while (p.parentNode) p = p.parentNode; return p === globalThis.document.body; }
}
const body = new Element('body');
globalThis.Node = Node;
globalThis.document = {
  body, createElement: t => new Element(t), createElementNS: (_, t) => new Element(t), createTextNode: t => new Text(t),
  querySelectorAll: s => body.querySelectorAll(s), querySelector: s => body.querySelector(s),
};
globalThis.window = {};

let clock = 1_800_000_000_000 - (1_800_000_000_000 % 3_600_000);
const timers = [];
let seq = 0;
Date.now = () => clock;
globalThis.setTimeout = (fn, ms) => { const t = { id: ++seq, at: clock + Math.max(0, ms), fn }; timers.push(t); return t.id; };
globalThis.clearTimeout = id => { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); };
globalThis.setInterval = (fn, ms) => { const t = { id: ++seq, at: clock + ms, fn, every: ms }; timers.push(t); return t.id; };
globalThis.clearInterval = globalThis.clearTimeout;
/** Move the clock, running what falls due, in order. -> how many callbacks ran. */
function advance(ms) {
  const end = clock + ms;
  let ran = 0;
  for (;;) {
    timers.sort((a, b) => a.at - b.at);
    if (!timers.length || timers[0].at > end) break;
    const t = timers[0];
    clock = t.at;
    if (t.every) t.at += t.every; else timers.shift();
    t.fn();
    ran++;
  }
  clock = end;
  return ran;
}
"""


IMPORT_RE = re.compile(r"""\bfrom\s+(['"])\./([\w.-]+)\.js\1""")


def needed_modules(*roots: str) -> list[str]:
    """Every renderer module the roots import, followed transitively (`from './X.js'`), roots first."""
    seen: list[str] = []
    todo = list(roots)
    while todo:
        name = todo.pop(0)
        if name in seen:
            continue
        seen.append(name)
        todo += [m[1] for m in IMPORT_RE.findall((RENDERER / f"{name}.js").read_text(encoding="utf-8"))]
    return seen


def run_js(tmp_path: Path, script: str) -> dict:
    """The real modules, copied as .mjs beside a script that drives them. Which modules is worked out
    from the imports, so a new import in cards.js can't leave node looking for a file that isn't there."""
    for name in needed_modules("cards", "clocks"):
        text = IMPORT_RE.sub(lambda m: f"from {m[1]}./{m[2]}.mjs{m[1]}", (RENDERER / f"{name}.js").read_text(encoding="utf-8"))
        (tmp_path / f"{name}.mjs").write_text(text, encoding="utf-8")
    (tmp_path / "fake.mjs").write_text(FAKE_DOM + "\nexport { advance, body };\n", encoding="utf-8")
    (tmp_path / "run.mjs").write_text(
        "import { advance, body } from './fake.mjs';\n"
        "const k = await import('./cards.mjs');\n"
        "const c = await import('./clocks.mjs');\n"
        "const out = {};\n"
        "const live = () => document.querySelectorAll('.countdown[data-due], .countup[data-since]').length;\n"
        "const textOf = (el, sel) => el.querySelector(sel).textContent;\n"
        "const nowS = () => Date.now() / 1000;\n"
        f"{script}\n"
        "console.log(JSON.stringify(out));\n", encoding="utf-8")
    run = subprocess.run(["node", str(tmp_path / "run.mjs")], capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_every_module_cards_imports_is_copied_for_node(tmp_path):
    direct = [m[1] for m in IMPORT_RE.findall((RENDERER / "cards.js").read_text(encoding="utf-8"))]
    assert {"dom", "clocks", "capgone"} <= set(direct)      # the regex really sees cards.js's imports
    run_js(tmp_path, "out.ok = 1;")
    for name in needed_modules("cards", "clocks"):
        assert (tmp_path / f"{name}.mjs").is_file(), f"{name}.js is imported but not copied"
    assert (tmp_path / "capgone.mjs").is_file() and (tmp_path / "dom.mjs").is_file()
    for name in direct:                                       # and every import points at a copy
        assert f"./{name}.mjs" in (tmp_path / "cards.mjs").read_text(encoding="utf-8")


CANCEL = """
const card = k.renderCard({ card_id: 'c1', kind: 'timer', data: { timer_id: 7, label: 'Pasta', due_ts: nowS() + 600, kind: 'timer' } });
body.append(card);
out.before = textOf(card, '.countdown');
advance(5000);
out.counting = textOf(card, '.countdown');
"""


def test_a_cancelled_card_stops_counting_and_says_so(tmp_path):
    got = run_js(tmp_path, CANCEL + """
      k.timerEnded({ timer_id: 7, status: 'cancelled', ended_ts: nowS() });
      out.after = textOf(card, '.countdown');
      out.sub = textOf(card, '.sub');
      out.live = live();
      advance(5000);
      out.later = textOf(card, '.countdown');
    """)
    assert got["before"] != got["counting"]                # it was counting
    assert got["after"] == got["later"] == "CANCELLED" and got["sub"].startswith("Cancelled ")
    assert got["live"] == 0


def test_a_finished_card_says_it_finished_and_stops_ticking(tmp_path):
    got = run_js(tmp_path, """
      const card = k.renderCard({ card_id: 'c1', kind: 'timer', data: { timer_id: 7, label: 'Tea', due_ts: nowS() + 3, kind: 'timer' } });
      body.append(card);
      advance(4000);
      out.text = textOf(card, '.countdown');
      out.sub = textOf(card, '.sub');
      out.live = live();
      out.calls = advance(3600000);
    """)
    assert got["text"] == "DONE" and got["sub"].startswith("Finished ")
    assert got["live"] == 0 and got["calls"] == 0          # the loop has really stopped


def test_only_the_timer_named_stops(tmp_path):
    got = run_js(tmp_path, CANCEL + """
      const other = k.renderCard({ card_id: 'c2', kind: 'timer', data: { timer_id: 8, label: 'Rice', due_ts: nowS() + 600, kind: 'timer' } });
      body.append(other);
      k.timerEnded({ timer_id: 7, status: 'cancelled', ended_ts: nowS() });
      out.other = textOf(other, '.countdown');
      out.live = live();
    """)
    assert got["other"] != "CANCELLED" and got["live"] == 1


def test_a_card_drawn_after_its_timer_ended_never_counts(tmp_path):
    """From the page's memory of the event, and from the chat log's rewritten copy."""
    got = run_js(tmp_path, """
      k.timerEnded({ timer_id: 7, status: 'cancelled', ended_ts: nowS() });
      const late = k.renderCard({ card_id: 'c1', kind: 'timer', data: { timer_id: 7, label: 'Pasta', due_ts: nowS() + 600, kind: 'timer' } });
      body.append(late);
      out.late = textOf(late, '.countdown');
      const stored = k.renderCard({ card_id: 'c2', kind: 'timer', data: { timer_id: 9, label: 'Rice', due_ts: nowS() + 600, kind: 'timer', status: 'done', ended_ts: nowS() } });
      body.append(stored);
      out.stored = textOf(stored, '.countdown');
      out.live = live();
    """)
    assert got == {"late": "CANCELLED", "stored": "DONE", "live": 0}


def test_a_page_that_was_away_asks_and_catches_up(tmp_path):
    """The event went out while the socket was down: the card is already drawn and still counting."""
    got = run_js(tmp_path, CANCEL + """
      const asked = [];
      const conn = { request: async (t, d) => {
        asked.push([t, d]);
        return { states: [{ timer_id: 7, status: 'cancelled', ended_ts: nowS(), due_ts: nowS() + 600 }] };
      } };
      await k.syncClockCards(conn);
      out.after = textOf(card, '.countdown');
      out.asked = asked;
      out.again = 0;
      await k.syncClockCards(conn);
      out.again = asked.length;
    """)
    assert got["after"] == "CANCELLED"
    assert got["asked"] == [["timers.states", {"timer_ids": ["7"]}]]
    assert got["again"] == 1                               # nothing left to ask about, so no request


def test_a_core_that_cannot_answer_changes_nothing(tmp_path):
    got = run_js(tmp_path, CANCEL + """
      await k.syncClockCards({ request: async () => { throw new Error('not connected'); } });
      out.after = textOf(card, '.countdown');
    """)
    assert got["after"] not in ("CANCELLED", "DONE")


def test_a_host_follows_the_events_on_one_subscription(tmp_path):
    got = run_js(tmp_path, CANCEL + """
      const on = {};
      const conn = { on: (t, f) => { (on[t] ||= []).push(f); return () => {}; }, request: async () => ({ states: [] }) };
      k.followClocks(conn);
      out.subs = Object.fromEntries(Object.entries(on).map(([t, f]) => [t, f.length]));
      on['timer.ended'][0]({ timer_id: 7, status: 'cancelled', ended_ts: nowS() });
      out.after = textOf(card, '.countdown');
    """)
    assert got["subs"] == {"timer.ended": 1, "stopwatch.update": 1, "hello": 1}
    assert got["after"] == "CANCELLED"


# --------------------------------------------------------------------------- what the VR panel paints
# Every change of text is one 5.2 MB frame, so the count of changes is the cost.
PAINTS = """
const changes = el => { let n = 0, last = el.textContent;
  return { tick() { const t = el.textContent; if (t !== last) { n++; last = t; } return n; } }; };
function watch(ms, step, sel) {
  const w = changes(document.querySelector(sel));
  const end = Date.now() + ms;
  let n = 0;
  while (Date.now() < end) { advance(step); n = w.tick(); }
  return n;
}
"""


def test_a_desktop_countdown_still_shows_seconds(tmp_path):
    got = run_js(tmp_path, PAINTS + """
      const card = k.renderCard({ card_id: 'c', kind: 'timer', data: { timer_id: 1, due_ts: nowS() + 3600, kind: 'timer' } });
      body.append(card);
      out.frames = watch(600000, 200, '.countdown');
    """)
    assert got["frames"] >= 590


def test_a_vr_countdown_repaints_about_once_a_minute(tmp_path):
    got = run_js(tmp_path, PAINTS + """
      k.useCoarseClocks();
      const card = k.renderCard({ card_id: 'c', kind: 'timer', data: { timer_id: 1, due_ts: nowS() + 600, kind: 'timer' } });
      body.append(card);
      out.first = textOf(card, '.countdown');
      out.frames = watch(590000, 200, '.countdown');
    """)
    assert got["first"] == "10 min"
    assert got["frames"] <= 16                             # today: 590


def test_a_vr_stopwatch_repaints_about_once_a_minute(tmp_path):
    got = run_js(tmp_path, PAINTS + """
      k.useCoarseClocks();
      const card = k.renderCard({ card_id: 'c', kind: 'stopwatch', data: { stopwatch_id: 1, label: '', status: 'running', banked_s: 0, run_ts: nowS(), laps: [], updated_ts: nowS() } }, { vr: true });
      body.append(card);
      out.frames = watch(3600000, 1000, '.countup');
      out.text = textOf(card, '.countup');
    """)
    assert got["frames"] <= 66                             # one a second would be 3600
    assert got["text"] == "1 h 00 min"


def test_a_far_off_alarm_hardly_repaints_in_vr(tmp_path):
    got = run_js(tmp_path, PAINTS + """
      k.useCoarseClocks();
      const card = k.renderCard({ card_id: 'c', kind: 'timer', data: { timer_id: 1, due_ts: nowS() + 16 * 3600, kind: 'alarm' } });
      body.append(card);
      out.frames = watch(3600000, 1000, '.countdown');
    """)
    assert got["frames"] <= 13                             # today: 3600 in that hour


def test_several_vr_clocks_share_their_frames(tmp_path):
    """They all change on the same wall-clock mark, however far apart they started."""
    got = run_js(tmp_path, """
      k.useCoarseClocks();
      const cards = [];
      for (let i = 0; i < 4; i++) {
        advance(7000);
        const card = k.renderCard({ card_id: `c${i}`, kind: 'stopwatch', data: { stopwatch_id: i, label: '', status: 'running', banked_s: 0, run_ts: nowS(), laps: [], updated_ts: nowS() } }, { vr: true });
        body.append(card);
        cards.push(card);
      }
      advance(300000);
      const seen = new Set();
      const last = cards.map(c => textOf(c, '.countup'));
      for (let i = 0; i < 3600; i++) {
        advance(1000);
        const now = cards.map(c => textOf(c, '.countup'));
        if (now.join() !== last.join()) { seen.add(Date.now()); now.forEach((t, j) => { last[j] = t; }); }
      }
      out.frames = seen.size;
    """)
    assert got["frames"] <= 61


# --------------------------------------------------------------------------- the wrist panel in view
# In view the panel counts in seconds like the desktop; out of view it is as coarse as before. The core
# says which in vr.status (panel_in_view) and the page calls clocksInView.
VR_WATCH = """
const watch1 = (id, ago = 0) => k.renderCard({ card_id: `w${id}`, kind: 'stopwatch', data: { stopwatch_id: id, label: '', status: 'running', banked_s: 0, run_ts: nowS() - ago, laps: [], updated_ts: nowS() } }, { vr: true });
"""


def test_a_vr_stopwatch_counts_in_seconds_while_in_view(tmp_path):
    got = run_js(tmp_path, PAINTS + VR_WATCH + """
      k.useCoarseClocks();
      const card = watch1(1, 125); body.append(card);
      out.before = textOf(card, '.countup');
      k.clocksInView(true);
      out.at_once = textOf(card, '.countup');
      out.frames = watch(60000, 100, '.countup');
      out.after = textOf(card, '.countup');
    """)
    assert got["before"] == "2 min"
    assert got["at_once"] == "02:05"                       # the moment it comes into view, not at the next mark
    assert got["frames"] == 60 and got["after"] == "03:05"


def test_a_vr_countdown_counts_in_seconds_while_in_view(tmp_path):
    got = run_js(tmp_path, PAINTS + """
      k.useCoarseClocks();
      const card = k.renderCard({ card_id: 'c', kind: 'timer', data: { timer_id: 1, due_ts: nowS() + 600, kind: 'timer' } });
      body.append(card);
      out.before = textOf(card, '.countdown');
      k.clocksInView(true);
      out.at_once = textOf(card, '.countdown');
      out.frames = watch(30000, 100, '.countdown');
      out.after = textOf(card, '.countdown');
    """)
    assert got["before"] == "10 min" and got["at_once"] == "10:00"
    assert got["frames"] == 30 and got["after"] == "09:30"


def test_every_clock_in_view_shares_one_tick_a_second(tmp_path):
    """One timer for the page: ten seconds of four clocks is ten callbacks, not forty."""
    got = run_js(tmp_path, VR_WATCH + """
      k.useCoarseClocks();
      for (let i = 0; i < 2; i++) body.append(watch1(i, 30 + i));
      for (let i = 0; i < 2; i++) body.append(k.renderCard({ card_id: `t${i}`, kind: 'timer', data: { timer_id: i, due_ts: nowS() + 600 + i, kind: 'timer' } }));
      k.clocksInView(true);
      out.live = live();
      out.ticks = advance(10000);
    """)
    assert got["live"] == 4 and got["ticks"] == 10


def test_out_of_view_is_as_coarse_as_before(tmp_path):
    got = run_js(tmp_path, PAINTS + VR_WATCH + """
      k.useCoarseClocks();
      const card = watch1(1); body.append(card);
      k.clocksInView(false);                                   // the core says not in view: nothing changes
      out.frames = watch(3600000, 1000, '.countup');
      out.text = textOf(card, '.countup');
    """)
    assert got["frames"] <= 66 and got["text"] == "1 h 00 min"


def test_going_back_out_of_view_writes_nothing_and_returns_to_the_marks(tmp_path):
    got = run_js(tmp_path, PAINTS + VR_WATCH + """
      k.useCoarseClocks();
      const card = watch1(1, 125); body.append(card);
      const el = card.querySelector('.countup');
      k.clocksInView(true);
      advance(5000);
      const writes = el.textWrites;
      k.clocksInView(false);
      out.writes_on_leaving = el.textWrites - writes;          // a panel nobody sees is not repainted for it
      out.held = textOf(card, '.countup');
      out.frames = watch(3590000, 1000, '.countup');
      out.text = textOf(card, '.countup');
    """)
    assert got["writes_on_leaving"] == 0 and got["held"] == "02:10"
    assert got["frames"] <= 62 and got["text"] == "1 h 00 min"      # 62 minutes gone, on the 5-minute marks again


def test_coming_into_view_again_is_right_at_once_and_a_second_answer_costs_nothing(tmp_path):
    got = run_js(tmp_path, VR_WATCH + """
      k.useCoarseClocks();
      const card = watch1(1, 125); body.append(card);
      const el = card.querySelector('.countup');
      k.clocksInView(true);
      out.first = textOf(card, '.countup');
      const writes = el.textWrites;
      k.clocksInView(true); k.clocksInView(true);              // the core repeats itself with every status
      out.repeat_writes = el.textWrites - writes;
      k.clocksInView(false);
      advance(17300);
      k.clocksInView(true);
      out.again = textOf(card, '.countup');
      out.live = live();
    """)
    assert got["first"] == "02:05" and got["repeat_writes"] == 0
    assert got["again"] == "02:22" and got["live"] == 1


def test_a_card_drawn_while_in_view_counts_in_seconds_from_the_start(tmp_path):
    got = run_js(tmp_path, VR_WATCH + """
      k.useCoarseClocks();
      k.clocksInView(true);
      const card = watch1(1, 125); body.append(card);
      out.first = textOf(card, '.countup');
      advance(3000);
      out.later = textOf(card, '.countup');
    """)
    assert got["first"] == "02:05" and got["later"] == "02:08"


def test_in_view_with_no_clock_on_the_page_starts_no_timer(tmp_path):
    got = run_js(tmp_path, """
      k.useCoarseClocks();
      k.clocksInView(true);
      out.on = advance(60000);
      k.clocksInView(false);
      out.off = advance(60000);
    """)
    assert got == {"on": 0, "off": 0}


def test_a_stopped_clock_in_view_takes_no_more_ticks(tmp_path):
    got = run_js(tmp_path, VR_WATCH + """
      k.useCoarseClocks();
      const card = watch1(7, 10); body.append(card);
      k.clocksInView(true);
      advance(2000);
      k.stopwatchUpdated({ stopwatch_id: 7, label: '', status: 'paused', banked_s: 12.5, run_ts: null, laps: [], updated_ts: nowS() + 1 });
      out.text = textOf(card, '.countup');
      out.live = live();
      out.ticks = advance(60000);
    """)
    assert got["text"] == "00:12.5" and got["live"] == 0 and got["ticks"] <= 1


def test_the_desktop_never_goes_coarse_whatever_it_is_told(tmp_path):
    got = run_js(tmp_path, VR_WATCH + """
      const card = watch1(1, 125); body.append(card);
      k.clocksInView(false);
      k.clocksInView(true);
      k.clocksInView(false);
      out.text = textOf(card, '.countup');
      advance(5000);
      out.later = textOf(card, '.countup');
    """)
    assert got["text"] == "02:05" and got["later"] == "02:10"


def test_nothing_writes_text_that_has_not_changed(tmp_path):
    """Chromium may skip an identical write, but the page doesn't lean on that."""
    got = run_js(tmp_path, """
      const card = k.renderCard({ card_id: 'c', kind: 'timer', data: { timer_id: 1, due_ts: nowS() + 3, kind: 'timer' } });
      body.append(card);
      advance(4000);
      const cd = card.querySelector('.countdown');
      const writes = cd.textWrites;
      k.timerEnded({ timer_id: 1, status: 'done', ended_ts: nowS(), due_ts: nowS() - 1 });
      k.timerEnded({ timer_id: 1, status: 'done', ended_ts: nowS(), due_ts: nowS() - 1 });
      out.more = cd.textWrites - writes;
    """)
    assert got["more"] == 0


@pytest.mark.parametrize("ms,up,down", [
    (0, "0:00", "0:00"), (9_000, "0:00", "0:10"), (10_000, "0:10", "0:10"), (45_000, "0:40", "0:50"),
    (59_000, "0:50", "1 min"), (60_000, "1 min", "1 min"), (61_000, "1 min", "2 min"),
    (12 * 60_000, "12 min", "12 min"), (3_600_000, "1 h 00 min", "1 h 00 min"),
    (3_900_000, "1 h 05 min", "1 h 05 min"), (90_000_000, "1 d 01 h", "1 d 01 h"),
])
def test_coarse_words(tmp_path, ms, up, down):
    got = run_js(tmp_path, f"out.up = c.coarseUp({ms}); out.down = c.coarseDown({ms});")
    assert got == {"up": up, "down": down}


# --------------------------------------------------------------------------- stopwatch card
RUNNING = """
const data = { stopwatch_id: 3, label: 'Laps', status: 'running', banked_s: 0, run_ts: nowS(), laps: [], updated_ts: nowS() };
const card = k.renderCard({ card_id: 'c', kind: 'stopwatch', data });
body.append(card);
"""


def test_a_stopwatch_counts_up_from_its_stored_start(tmp_path):
    got = run_js(tmp_path, RUNNING + """
      advance(65000);
      out.text = textOf(card, '.countup');
      out.title = textOf(card, '.ttl');
      const older = k.renderCard({ card_id: 'd', kind: 'stopwatch', data: { ...data, stopwatch_id: 4, banked_s: 100, run_ts: nowS() - 20 } });
      body.append(older);
      out.older = textOf(older, '.countup');
    """)
    assert got["text"] == "01:05" and got["title"] == "Laps" and got["older"] == "02:00"


def test_pausing_a_stopwatch_stops_its_card_and_ticker(tmp_path):
    got = run_js(tmp_path, RUNNING + """
      advance(5000);
      k.stopwatchUpdated({ ...data, status: 'paused', banked_s: 252.3, run_ts: null, updated_ts: nowS() });
      out.text = textOf(card, '.countup');
      out.state = textOf(card, '.sub');
      out.live = live();
      advance(1000);                       // what was already scheduled finds nothing
      out.calls = advance(3600000);
      k.stopwatchUpdated({ ...data, status: 'running', banked_s: 252.3, run_ts: nowS(), updated_ts: nowS() });
      advance(2000);
      out.resumed = textOf(card, '.countup');
      out.liveAgain = live();
    """)
    assert got["text"] == "04:12.3" and got["state"] == "Paused" and got["live"] == 0 and got["calls"] == 0
    assert got["resumed"] == "04:14" and got["liveAgain"] == 1


def test_a_reset_stopwatch_says_so_and_stops(tmp_path):
    got = run_js(tmp_path, RUNNING + """
      k.stopwatchUpdated({ ...data, status: 'reset', banked_s: 75, run_ts: null, ended_ts: nowS(), updated_ts: nowS() });
      out.text = textOf(card, '.countup');
      out.state = textOf(card, '.sub');
      out.live = live();
    """)
    assert got["text"] == "RESET" and "01:15.0" in got["state"] and got["live"] == 0


def test_laps_show_newest_first_with_each_laps_own_time(tmp_path):
    got = run_js(tmp_path, RUNNING + """
      k.stopwatchUpdated({ ...data, laps: [30, 75.5], updated_ts: nowS() });
      out.rows = card.querySelectorAll('.swlap').map(r => r.textContent);
    """)
    assert got["rows"][0].startswith("Lap 2") and "00:45.5" in got["rows"][0] and "01:15.5" in got["rows"][0]
    assert got["rows"][1].startswith("Lap 1") and "00:30.0" in got["rows"][1]


def test_a_stopwatch_card_drawn_late_shows_the_newest_state(tmp_path):
    got = run_js(tmp_path, """
      const data = { stopwatch_id: 3, label: '', status: 'running', banked_s: 0, run_ts: nowS(), laps: [], updated_ts: 1 };
      k.stopwatchUpdated({ ...data, status: 'paused', banked_s: 9, run_ts: null, updated_ts: 2 });
      const card = k.renderCard({ card_id: 'c', kind: 'stopwatch', data });
      body.append(card);
      out.text = textOf(card, '.countup');
      out.live = live();
    """)
    assert got == {"text": "00:09.0", "live": 0}


def test_a_stopwatch_that_changed_while_away_catches_up_without_repainting_the_rest(tmp_path):
    got = run_js(tmp_path, RUNNING + """
      const same = k.renderCard({ card_id: 'd', kind: 'stopwatch', data: { ...data, stopwatch_id: 4 } });
      body.append(same);
      const box = same.querySelector('.sw');
      const firstKid = box.firstChild;
      const conn = { request: async t => (t === 'stopwatch.states'
        ? { states: [{ ...data, status: 'paused', banked_s: 10, run_ts: null }, { ...data, stopwatch_id: 4 }] } : { states: [] }) };
      await k.syncClockCards(conn);
      out.text = textOf(card, '.countup');
      out.untouched = box.firstChild === firstKid;
    """)
    assert got["text"] == "00:10.0" and got["untouched"] is True


def test_the_buttons_are_for_the_desktop_only(tmp_path):
    got = run_js(tmp_path, """
      const data = { stopwatch_id: 3, label: '', status: 'running', banked_s: 0, run_ts: nowS(), laps: [], updated_ts: 1 };
      const buttons = o => { const c = k.renderCard({ card_id: 'c', kind: 'stopwatch', data }, o); return c.querySelectorAll('button').map(b => b.textContent); };
      const conn = { request: async () => ({}) };
      out.desktop = buttons({ conn });
      out.vr = buttons({ conn, vr: true });
      out.compact = buttons({ compact: true });
    """)
    assert got["desktop"] == ["Pause", "Lap", "Reset"]
    assert got["vr"] == [] and got["compact"] == []


def test_a_picture_of_a_card_shows_how_it_is_now(tmp_path):
    got = run_js(tmp_path, """
      const asked = [];
      window.connor = { cards: { copyImage: async c => { asked.push(c); return { ok: true }; }, savePng: async () => ({ ok: true }) } };
      const card = k.renderCard({ card_id: 'c', kind: 'timer', data: { timer_id: 7, due_ts: nowS() + 600, kind: 'timer' } }, { imageActions: true });
      body.append(card);
      k.timerEnded({ timer_id: 7, status: 'cancelled', ended_ts: nowS() });
      const copy = card.querySelectorAll('button').find(b => b.textContent === 'Copy image');
      await copy.listeners.click[0]({ stopPropagation() {} });
      out.status = asked[0].data.status;
    """)
    assert got["status"] == "cancelled"
