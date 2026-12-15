// Chat tab: forum-style transcripts in conversation sub-tabs.
//   All      everything shown here, chronological
//   General  your own conversation with Connor (turns, tool lines, cards, confirmations)
//   more     conversations contributed by modules, shown while the module runs - see
//            `chat(api)` in docs/modules.md "Chat sub-tabs"
// A module can keep its conversations in one sub-tab of their own: api.pane() adds it beside All
// and General, with the module's own layout (the Discord sub-tab's DM list) in place of the
// transcript and composer, and the same views, history and event routing.
// Those stay out of All: they show in their sub-tab only, and what is unread there counts on the
// sub-tab and on the Chat tab itself.
// History is persisted by the core: history.get {conversation, limit, before} (paged) and
// history.conversations. Live events are routed to the item's own conversation, and All.
import { h, clear, fmtTime, fmtDateTime, safeImg, extLink } from '../dom.js';
import { renderCard, openLightbox, isDuplicateCard, followClocks, syncClockCards } from '../cards.js';
import { isUnavailable } from '../ws.js';
import { talkController, talkLabel, talkMode } from '../talk.js';
import { moduleDefs } from '../modules/index.js';
import { softWords } from '../confirm_words.js';
import { captureIdOfUrl, isGone, goneNote } from '../capgone.js';

const URL_RE = /(https?:\/\/[^\s<>"')\]]+)/g;
const LS_KEY = 'connor.chat.conversation';
const PAGE = 60;

export function linkify(text) {
  const out = [];
  let last = 0;
  text = String(text ?? '');
  for (const m of text.matchAll(URL_RE)) {
    if (m.index > last) out.push(text.slice(last, m.index));
    out.push(extLink(m[0], m[0]));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

export function micIcon() {
  // 10x10 pixel microphone
  const px = ['...MMMM...', '...MLLM...', '...MLLM...', '...MLLM...', '.M.MLLM.M.', '.M.MMMM.M.', '..M....M..',
              '...MMMM...', '....MM....', '..MMMMMM..'];
  const svg = h('svg', { viewBox: '0 0 10 10', 'shape-rendering': 'crispEdges' });
  px.forEach((row, y) => [...row].forEach((c, x) => {
    if (c !== '.') svg.append(h('rect', { x, y, width: 1, height: 1, style: { fill: c === 'M' ? 'var(--accent)' : 'var(--sel)' } }));
  }));
  return svg;
}

const isToday = ts => ts && new Date(ts > 1e12 ? ts : ts * 1000).toDateString() === new Date().toDateString();
export const when = ts => (!ts || isToday(ts) ? fmtTime(ts) : fmtDateTime(ts));

export default {
  id: 'chat',
  label: 'Chat',
  flex: true,

  mount(page, ctx) {
    const { conn, store } = ctx;
    const views = new Map();      // conversation id -> view
    let pendingUsers = [];        // optimistic user posts [{view, p, text}] awaiting chat.user
    let attachments = [];         // [{capture_id, url}]
    let finalTimer = null;
    let firstHello = true;
    const savedConv = (() => { try { return localStorage.getItem(LS_KEY) || 'all'; } catch { return 'all'; } })();

    // ---------------------------------------------------------- layout
    const pLamp = h('span.lamp');
    const pText = h('span.ptext');
    const partial = h('div.partial.hidden', pLamp, h('span', 'Hearing:'), pText);
    const attachRow = h('div.attachments');
    const input = h('textarea', { placeholder: 'Ask Connor something…  (Enter to send, Shift+Enter for a new line)', spellcheck: false });
    const sendBtn = h('button.default', { onclick: () => send() }, 'Send');
    const stopBtn = h('button', { onclick: () => stop(), title: 'Stop generating and speaking' }, 'Stop');
    const talkSub = h('span.sub', 'hold to talk');
    const talkLbl = h('span.tl', 'Talk');
    const talkHear = h('span.lamp.hidden', { title: 'Speech detected' });
    const talk = h('button.talk', { title: 'Push to talk' }, h('div.row', micIcon(), talkLbl), h('div.row', talkHear, talkSub));

    // Chats: New chat archives this one and starts fresh; Archived lists the kept ones; Delete this chat erases it.
    // Memory (the facts, notes and to-dos Connor keeps) is never touched by any of them.
    const newBtn = h('button.small', { onclick: () => newChat(),
      title: 'Keep this chat in Archived and start a fresh one. Connor starts again remembering nothing of this chat; Memory is not touched.' }, 'New chat');
    const archBtn = h('button.small', { onclick: () => toggleArchived(),
      title: 'Chats you have kept: read one, carry on with it, or delete it' }, 'Archived');
    const wipeBtn = h('button.small', { onclick: () => deleteThisChat(),
      title: 'Erase every message of this chat for good. It is not kept in Archived.' }, 'Delete this chat');
    const archBox = h('div.archbox.hidden');
    const undoMsg = h('span.grow');
    const undoBar = h('div.undobar.hidden', undoMsg, h('button.small', { onclick: () => undoDelete() }, 'Undo'));
    const ttsMute = h('input', { type: 'checkbox' });
    const muteLbl = h('label.check', { title: 'Mute spoken replies' }, ttsMute, 'Mute voice');
    ttsMute.addEventListener('change', () => store.patch('tts.enabled', !ttsMute.checked).catch(() => {}));
    store.watch('settings', s => { ttsMute.checked = s.tts && s.tts.enabled === false; ttsMute.disabled = false; });

    const tabStrip = h('div.convtabs', { role: 'tablist' });
    const viewsHost = h('div.convviews');
    // A pane shows one view at a time: strip = its buttons, host = its transcripts. mainPane is the
    // sub-tab strip; a module's pane opens from a sub-tab of its own (pane.sub).
    const mainPane = { tab: 'chat', strip: tabStrip, host: viewsHost, btnClass: 'ctab', onList: null, onSelect: null, active: null };
    const panes = [mainPane];
    for (const b of [newBtn, archBtn, wipeBtn, archBox, undoBar]) b.classList.add('conv-only');
    // A read-only look at an archived chat: it takes the place of the transcript and the composer.
    const archTitle = h('span.grow.archtitle');
    const archContinue = h('button.small', { title: 'Make this the chat you are in. The chat you have now is kept in Archived.' }, 'Continue this chat');
    const archDelete = h('button.small', { title: 'Erase this archived chat for good' }, 'Delete');
    const archBack = h('button.small', { onclick: () => closeArchive() }, 'Back to the chat');
    const archView = h('div.archview', h('div.archbar', archTitle, archContinue, archDelete, archBack));
    const archT = h('div.transcript', { dataset: { conv: 'archive' } });
    const archMore = h('div.loadmore.hidden', h('button.small', { onclick: () => loadPage(av) }, 'Load earlier'));
    const archEmpty = h('div.empty', 'Nothing in this chat.');
    archT.append(archMore, archEmpty);
    archView.append(archT, h('div.dim.archnote', 'Read only. Continue this chat to add to it.'));
    const av = { id: 'archive', chatId: null, transcript: archT, more: archMore, empty: archEmpty, turns: new Map(), loaded: false,
      loading: false, nextBefore: null, stick: true, liveSince: 0 };
    page.append(
      h('div.chat-toolbar', newBtn, archBtn, wipeBtn, h('span.dim.conv-only', '|'), muteLbl),
      archBox, tabStrip, viewsHost, undoBar, archView, partial, attachRow,
      h('div.composer', input, h('div.btncol', sendBtn, stopBtn), talk));

    input.addEventListener('keydown', e => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
    });

    const userName = () => (store.settings && store.settings.general && store.settings.general.user_name) || 'You';
    const botName = () => (store.settings && store.settings.general && store.settings.general.assistant_name) || 'Connor';

    // module chat hooks (see the bottom of mount)
    const itemRenderers = new Map(), cardRouters = new Map(), convKinds = new Map(), confirmRouters = [];

    // ---------------------------------------------------------- views
    // Module views ({module, prefix, title, empty}) come from module chat hooks (chatApi below).
    const BUILTIN = ['all', 'general'];
    function emptyFor(kind) {
      return h('div.empty', h('span.pixel', 'Connor'), 'Type below, or hold ', h('b', 'Talk'), ' and speak.', h('br'),
        h('span.dim', kind === 'all' ? 'Everything - your chats with Connor and every other conversation - in one log.'
          : 'Answers, tool activity and result cards show up here.'));
    }

    function makeView(id, label, kind, opts = {}) {
      const transcript = h('div.transcript.hidden', { dataset: { conv: id } });
      const more = h('div.loadmore.hidden', h('button.small', { onclick: () => loadPage(v) }, 'Load earlier'));
      const empty = opts.empty || emptyFor(kind);
      transcript.append(more, empty);
      const pane = opts.pane || mainPane;
      const badge = h('span.unread.hidden');
      const btn = h(`button.${pane.btnClass}`, { role: 'tab', title: opts.title || '', onclick: () => selectView(id) },
        opts.prefix ? h('span.at', opts.prefix) : null, h('span.lbl', label), badge);
      const v = { id, label, kind, module: opts.module || null, pane, transcript, more, empty, btn, badge, turns: new Map(), unread: 0,
        liveSince: Date.now() / 1000, loaded: false, loading: false, nextBefore: null, stick: true, lastTs: 0 };
      transcript.addEventListener('scroll', () => { if (v === pane.active) v.stick = nearBottom(v); });
      transcript.addEventListener('load', () => { if (v.stick) transcript.scrollTop = transcript.scrollHeight; }, true);
      views.set(id, v);
      pane.host.append(transcript);
      orderTabs(pane);
      if (pane === mainPane && id === savedConv && (!pane.active || pane.active.id !== id)) selectView(id);
      return v;
    }

    /** A module's conversation view (created on first use). */
    function ensureView(id, label, opts = {}) {
      let v = views.get(id);
      if (!v) v = makeView(id, String(label), opts.kind || 'module', opts);
      if (opts.lastTs && opts.lastTs > v.lastTs) { v.lastTs = opts.lastTs; orderTabs(v.pane); }
      return v;
    }

    const moduleOn = v => !v.module || store.moduleRunning(v.module);
    const listed = v => moduleOn(v) && !v.unlisted;
    const paneOpen = pane => ctx.tabActive('chat') && mainPane.active === pane.sub;
    const shown = v => v === v.pane.active && ctx.tabActive('chat') && (v.pane === mainPane || paneOpen(v.pane));

    function orderTabs(pane = mainPane) {
      const inPane = [...views.values()].filter(v => v.pane === pane);
      const fixed = pane === mainPane ? [...BUILTIN.map(id => views.get(id)).filter(Boolean), ...inPane.filter(v => v.opens)] : [];
      const extra = inPane.filter(v => !BUILTIN.includes(v.id) && !v.opens)
        .sort((a, b) => (b.lastTs - a.lastTs) || a.label.localeCompare(b.label));
      for (const v of [...fixed, ...extra]) v.btn.classList.toggle('hidden', !listed(v));
      const want = [...fixed, ...extra].map(v => v.btn);
      const cur = [...pane.strip.children];
      if (cur.length !== want.length || cur.some((b, i) => b !== want[i])) pane.strip.append(...want);
      if (pane === mainPane) {
        if (pane.active && !moduleOn(pane.active)) selectView('all');
        return;
      }
      const rows = extra.filter(listed);
      if (pane.active && pane.active.unlisted) {           // taken off the list while open
        pane.active.transcript.classList.add('hidden');
        pane.active.btn.classList.remove('active');
        pane.active = null;
      }
      if (pane.onList) pane.onList(rows);
      syncPaneCount(pane);                 // a stopped module's unread can't be read, so it doesn't count
      if (!pane.active && rows.length && paneOpen(pane)) selectView(rows[0].id);    // opens the most recent
    }
    let pendingOpen = null;              // a sub-tab asked for before the module list arrived
    let runningMods = '';                // a module can finish starting after hello, and only then has conversations
    store.watch('modules', mods => {
      panes.forEach(p => orderTabs(p));
      if (pendingOpen) openSub(pendingOpen);
      const running = (mods || []).filter(m => m.running).map(m => m.id).sort().join();
      if (running !== runningMods) { runningMods = running; loadConversations(); }
    });

    function openSub(id) {
      pendingOpen = null;
      const v = views.get(`pane:${id}`);
      if (v && moduleOn(v)) selectView(v.id);
      else if (v && !store.modules) pendingOpen = id;
    }

    /** A module's conversations in one sub-tab of their own (see the top of this file). `layout`
     *  holds `strip` (the view buttons) and `host` (the transcripts) and takes the place of the
     *  transcript and composer while the sub-tab is open. Views opened with {pane} live there;
     *  onList(views) hears the list change, onSelect(view) a new selection, and `focus` gets the
     *  keyboard when the sub-tab opens. */
    function makePane({ module, label, title = '', layout, strip, host, btnClass = 'ctab', onList = null, onSelect = null, focus = null }) {
      const pane = { tab: 'chat', strip, host, btnClass, onList, onSelect, focus, active: null };
      const badge = h('span.unread.hidden');
      const id = `pane:${module}`;
      const btn = h('button.ctab', { role: 'tab', title, onclick: () => selectView(id) }, h('span.lbl', label), badge);
      layout.classList.add('hidden');
      viewsHost.append(layout);
      pane.sub = { id, label, kind: 'pane', module, pane: mainPane, opens: pane, transcript: layout, btn, badge, turns: new Map(),
        unread: 0, lastTs: 0, loaded: true, loading: false, stick: false };
      pane.show = () => {
        orderTabs(pane);
        const v = pane.active;
        if (v) { v.unread = 0; renderBadge(v); scroll(v); }
        syncPaneCount(pane);
      };
      views.set(id, pane.sub);
      panes.push(pane);
      orderTabs(mainPane);
      return pane;
    }

    function selectView(id) {
      const v = views.get(id) || views.get('all');
      if (!v) return;
      const pane = v.pane;
      pane.active = v;
      for (const x of views.values()) {
        if (x.pane !== pane) continue;
        x.transcript.classList.toggle('hidden', x !== v);
        x.btn.classList.toggle('active', x === v);
      }
      if (pane === mainPane) page.classList.toggle('pane-open', !!v.opens);
      if (v.opens) {                     // its own count stays: it follows what is read in there
        v.opens.show();
        if (v.opens.focus) v.opens.focus.focus();
        return;
      }
      v.unread = 0;
      renderBadge(v);
      // a pane's sub-tab isn't restored at boot: opening it can read a group, so that takes a click
      if (pane === mainPane) { try { localStorage.setItem(LS_KEY, v.id); } catch { /* ignore */ } }
      if (!v.loaded && (conn.status === 'open' || conn.mocks.size)) loadPage(v);
      scroll(v, true);                   // content may have arrived while it was hidden
      if (pane.onSelect) pane.onSelect(v);
    }

    function renderBadge(v) {
      v.badge.textContent = v.unread > 99 ? '99+' : String(v.unread);
      v.badge.classList.toggle('hidden', !v.unread);
      v.btn.classList.toggle('has-unread', !!v.unread);
      if (v.pane !== mainPane) syncPaneCount(v.pane);
    }

    /** What is unread in a pane shows on its sub-tab and, so nothing is missed from another tab, on
     *  the Chat tab itself. */
    function syncPaneCount(pane) {
      if (!pane.sub) return;
      pane.sub.unread = 0;
      for (const x of views.values()) if (x.pane === pane && listed(x)) pane.sub.unread += x.unread;
      renderBadge(pane.sub);
      ctx.setTabCount('chat', panes.reduce((n, p) => n + (p.sub ? p.sub.unread : 0), 0));
    }

    function bump(v, ts, read = false) {
      if (!BUILTIN.includes(v.id)) { v.lastTs = Math.max(v.lastTs, ts || Date.now() / 1000); orderTabs(v.pane); }
      if (read || shown(v)) return;
      v.unread += 1;
      renderBadge(v);
    }

    const nearBottom = v => v.transcript.scrollHeight - v.transcript.scrollTop - v.transcript.clientHeight < 80;
    function scroll(v, force = false) {
      if (force) v.stick = true;
      if (v.stick) requestAnimationFrame(() => { v.transcript.scrollTop = v.transcript.scrollHeight; });
    }
    function add(v, el) {
      if (v.empty.isConnected) v.empty.remove();
      v.transcript.append(el);
      scroll(v);
      return el;
    }

    /** Views an event goes to: its own conversation (module conversations by prefix), and All
     *  unless the conversation lives in a pane of its own. */
    const convPrefixes = new Map();      // "discord" -> (conv id) => view   (module chat hooks)
    function targets(conv) {
      let own = null;
      if (conv && views.has(conv)) own = views.get(conv);
      else if (conv && convPrefixes.has(conv.split(':')[0])) own = convPrefixes.get(conv.split(':')[0])(conv);
      if (own && own.pane !== mainPane) return [own];
      return [views.get('all'), own].filter(Boolean);
    }

    // ---------------------------------------------------------- posts
    function post(kind, name, opts = {}) {
      const text = h('div.text');
      const tools = h('div.tools');
      const cards = h('div.cards');
      const foot = h('div.foot.hidden');
      const imgs = h('div.imgs.hidden');
      const el = h(`div.post.${kind}`,
        h('div.author', h('span.name', name), h('span.when', when(opts.ts)), opts.src && h('span.src', opts.src)),
        h('div.content', tools, text, imgs, cards, foot));
      // ids: the chat_log rows it shows (history); turn: this session's turn id (a live post). pair: the
      // user post and Connor's reply to it. See chat.delete.
      const p = { el, kind, text, tools, cards, foot, imgs, toolLines: new Map(), raw: '', ids: new Set(), turn: null, pair: null };
      el._post = p;
      return p;
    }

    function setUserImages(p, images) {
      const list = (images || []).map(safeImg).filter(Boolean);
      if (!list.length) return;
      clear(p.imgs).classList.remove('hidden');
      for (const u of list) {
        if (isGone(captureIdOfUrl(u))) { p.imgs.append(goneNote()); continue; }
        const im = h('img', { src: u, alt: 'attachment' });
        im.addEventListener('click', () => openLightbox(u, 'Attachment'));
        im.addEventListener('error', () => { if (captureIdOfUrl(u)) im.replaceWith(goneNote()); });   // a deleted capture's file is gone
        p.imgs.append(im);
      }
    }

    const srcLabel = s => ({ ui: 'typed', vr: 'vr', voice: 'voice', ptt: 'voice' })[s] || s || 'voice';

    function setToolLine(b, d) {
      let line = b.toolLines.get(d.tool_id);
      const status = d.status || 'running';
      const badgeEl = h(`span.badge${status === 'error' ? '.bad' : status === 'running' ? '.warn' : ''}`,
        h('b', 'tool'), h('i', status === 'running' ? 'run' : status === 'done' ? 'ok' : 'err'));
      const content = [badgeEl, h('span.tname', d.name || 'tool'), d.summary ? h('span.tsum', `– ${d.summary}`) : null];
      if (!line) { line = h('div.toolline'); b.tools.append(line); b.toolLines.set(d.tool_id || `t${b.toolLines.size}`, line); }
      clear(line).append(...content.filter(Boolean));
      if (d.input && typeof d.input === 'object') line.title = JSON.stringify(d.input, null, 1).slice(0, 600);
    }

    function finishBot(b, d) {
      if (b.caret) { b.caret.remove(); b.caret = null; }
      if (d.text) b.raw = d.text;
      clear(b.text).append(...linkify(b.raw));
      const usage = d.usage || {};
      const tok = (usage.input_tokens || 0) + (usage.output_tokens || 0);
      const bits = [d.model, tok ? `${tok} tokens` : null].filter(Boolean);
      if (bits.length) { b.foot.textContent = bits.join(' · '); b.foot.classList.remove('hidden'); }
      if (!b.raw && !b.cards.children.length && !b.tools.children.length) b.text.textContent = '(no reply)';
    }

    function errorBot(b, d) {
      if (b.caret) { b.caret.remove(); b.caret = null; }
      b.el.classList.add('err');
      const msg = d.error || d.text || 'Something went wrong.';
      if (!b.raw) b.text.textContent = msg;
      else { b.foot.classList.remove('hidden'); b.foot.textContent = `Error: ${msg}`; }
      if (/keys? tab|api key/i.test(msg)) {
        b.cards.append(h('div', { style: { marginTop: '6px' } }, h('button.small', { onclick: () => ctx.switchTab('keys') }, 'Open Keys tab')));
      }
      if (d.detail) b.el.title = String(d.detail);
    }

    const cardOpts = { onAskCapture: (id, url) => ctx.attachCapture(id, url), conn, imageActions: true };

    function sysCardPost(card, ts, id = null) {
      const el = h('div.post.sys', h('div.author', h('span.name', botName()), h('span.when', when(ts))),
        h('div.content', renderCard(card, cardOpts)));
      // a card with no turn is its own post: stored (id), or live (card_id) until the history is read again
      el._post = { el, kind: 'sys', ids: new Set(id != null ? [id] : []), turn: null, card: id != null ? null : card.card_id, pair: null };
      return el;
    }

    // ---------------------------------------------------------- live turns (per view)
    function turnOf(v, id) {
      if (!v.turns.has(id)) v.turns.set(id, { user: null, bot: null });
      return v.turns.get(id);
    }
    function botOf(v, id) {
      const t = turnOf(v, id);
      if (!t.bot) {
        t.bot = post('bot', botName());
        t.bot.turn = id;
        if (t.user) { t.user.pair = t.bot; t.bot.pair = t.user; }
        t.bot.caret = h('span.caret');
        t.bot.text.after(t.bot.caret);
        if (t.user && t.user.el.isConnected && t.user.el.parentNode === v.transcript) { t.user.el.after(t.bot.el); scroll(v); }
        else add(v, t.bot.el);
      }
      return t.bot;
    }

    // ---------------------------------------------------------- history
    function renderHistory(v, items) {
      const out = [];
      const local = new Map();            // turn ids restart with every core session: batch-local
      const inAll = v.id === 'all';
      for (const it of items) {
        const custom = itemRenderers.get(it.type);
        if (custom) { try { const el = custom(it, inAll); if (el) out.push(el); } catch (e) { console.error(e); } continue; }
        if (it.type === 'card' && !it.turn_id) { out.push(sysCardPost({ card_id: it.card_id, kind: it.kind, data: it.data }, it.ts, it.id ?? null)); continue; }
        const tid = it.turn_id || `x${out.length}`;
        if (it.type === 'user') {
          const p = post('user', userName(), { ts: it.ts, src: srcLabel(it.source) });
          if (it.id != null) p.ids.add(it.id);
          p.text.append(...linkify(it.text || ''));
          setUserImages(p, it.images);
          out.push(p.el);
          local.set(tid, { user: p, bot: null });
          continue;
        }
        const g = local.get(tid) || { user: null, bot: null };
        local.set(tid, g);
        if (!g.bot) {
          g.bot = post('bot', botName(), { ts: it.ts });
          out.push(g.bot.el);
          if (g.user) { g.user.pair = g.bot; g.bot.pair = g.user; }
        }
        if (it.id != null) g.bot.ids.add(it.id);
        if (it.type === 'tool') setToolLine(g.bot, it);
        else if (it.type === 'card') g.bot.cards.append(renderCard({ card_id: it.card_id, kind: it.kind, data: it.data }, cardOpts));
        else if (it.type === 'assistant') finishBot(g.bot, it);
        else if (it.type === 'error') errorBot(g.bot, it);
      }
      return out;
    }

    async function loadPage(v) {
      if (v.loading) return;
      v.loading = true;
      try {
        const before = v.nextBefore ?? v.liveSince;
        const r = await conn.request('history.get', v.chatId ? { conversation: 'general', chat_id: v.chatId, limit: PAGE, before }
          : { conversation: v.id, limit: PAGE, before });
        const items = (r && r.items) || [];
        const els = renderHistory(v, items);
        const t = v.transcript;
        const prevH = t.scrollHeight, prevTop = t.scrollTop;
        if (els.length && v.empty.isConnected) v.empty.remove();
        v.more.after(...els);
        v.nextBefore = r && r.next_before ? r.next_before : before;
        v.more.classList.toggle('hidden', !(r && r.has_more));
        const first = !v.loaded;
        v.loaded = true;
        if (first) scroll(v, true);
        else t.scrollTop = prevTop + (t.scrollHeight - prevH);   // keep the view where it was
        syncClockCards(conn);        // a stored timer card may predate the end being written down
      } catch (e) {
        if (!isUnavailable(e)) ctx.toast(`History: ${e.message}`, 'warn');
      } finally {
        v.loading = false;
      }
    }

    async function loadConversations() {
      try {
        const r = await conn.request('history.conversations');
        for (const c of (r && r.conversations) || []) {
          const fn = convKinds.get(c.kind);
          if (fn) { try { fn(c); } catch (e) { console.error(e); } }
        }
      } catch { /* older core */ }
    }

    // ---------------------------------------------------------- send / stop / talk
    async function send() {
      const text = input.value.trim();
      if (!text && !attachments.length) return;
      if (mainPane.active && !BUILTIN.includes(mainPane.active.id)) selectView('general');   // Connor answers in General
      const capture_ids = attachments.map(a => a.capture_id);
      const urls = attachments.map(a => a.url);
      input.value = '';
      const mine = targets('general').map(v => {
        const p = post('user', userName(), { src: 'typed' });
        p.text.textContent = text;
        if (urls.length) setUserImages(p, urls);
        add(v, p.el);
        scroll(v, true);
        return { view: v, p, text };
      });
      pendingUsers.push(...mine);
      attachments = [];
      renderAttachments();
      try {
        const r = await conn.request('chat.send', capture_ids.length ? { text, capture_ids } : { text });
        if (r && r.turn_id) {
          for (const m of mine) {
            const t = turnOf(m.view, r.turn_id);
            if (!t.user) t.user = m.p;
            t.user.turn = r.turn_id;
            if (t.bot) { t.user.pair = t.bot; t.bot.pair = t.user; }
          }
          pendingUsers = pendingUsers.filter(x => !mine.includes(x));
        }
      } catch (e) {
        pendingUsers = pendingUsers.filter(x => !mine.includes(x));
        for (const { p } of mine) {
          p.el.classList.add('err');
          p.foot.classList.remove('hidden');
          p.foot.textContent = isUnavailable(e) ? 'Not sent - the core is not connected.' : `Not sent: ${e.message}`;
        }
      }
    }

    function stop() {
      conn.request('chat.cancel').catch(() => {});
      conn.request('tts.stop').catch(() => {});
    }

    // ---------------------------------------------------------- chats: new, archived, delete, undo
    // Core side: agent/chats.py. A chat is Connor's talk with you, up to the last New chat. The core
    // says what happened (chat.started / chat.deleted / chat.restored / chats.changed) and every view follows.
    const MEMORY_NOTE = 'Memory (what Connor remembers about you, your notes and to-dos) is not touched.';
    let archived = [];
    let undoToken = null;
    let undoTimer = null;

    /** A command whose refusal ({ok: false, error}) or failure is shown as a toast. -> the reply, or null. */
    async function ask(cmd, data) {
      try {
        const r = await conn.request(cmd, data);
        if (r && r.ok === false) { ctx.toast(r.error || 'That did not work.', 'warn'); return null; }
        return r || {};
      } catch (e) {
        ctx.toast(isUnavailable(e) ? 'Connor is not connected.' : e.message, 'warn');
        return null;
      }
    }

    async function newChat() {
      const r = await ask('chat.new');
      if (r && r.archived) ctx.toast('The last chat is kept in Archived.', 'info');
    }

    async function deleteThisChat() {
      if (!window.confirm(`Delete this chat for good?\n\nEvery message in it is erased and can’t be brought back, and it is not kept in Archived. ${MEMORY_NOTE}`)) return;
      if (await ask('chats.delete', { chat_id: 'current' })) ctx.toast('Deleted this chat.', 'info');
    }

    async function loadArchived() {
      try {
        const r = await conn.request('chats.list');
        archived = (r && r.chats) || [];
      } catch { return; }                       // older core, or not connected yet
      archBtn.textContent = archived.length ? `Archived (${archived.length})` : 'Archived';
      renderArchived();
    }

    function renderArchived() {
      clear(archBox);
      if (!archived.length) archBox.append(h('div.archnone', 'Nothing is kept yet. New chat keeps the chat you have now here.'));
      for (const c of archived) {
        archBox.append(h('div.archrow', { dataset: { chat: c.id } },
          h('div.grow', h('div.archtitle', c.title), h('div.dim', `${c.messages} message${c.messages === 1 ? '' : 's'}`)),
          h('button.small', { title: 'Read it. Nothing in it can change.', onclick: () => openArchive(c) }, 'Open'),
          h('button.small', { title: 'Make it the chat you are in. The chat you have now is kept in Archived.', onclick: () => continueChat(c) }, 'Continue this chat'),
          h('button.small', { onclick: () => deleteArchived(c) }, 'Delete')));
      }
    }

    function toggleArchived() {
      if (!archBox.classList.toggle('hidden')) loadArchived();
    }

    function openArchive(c) {
      av.chatId = c.id;
      av.loaded = false;
      av.nextBefore = null;
      av.liveSince = Date.now() / 1000 + 60;
      av.turns.clear();
      for (const el of [...archT.children]) if (el !== archMore && el !== archEmpty) el.remove();
      if (!archEmpty.isConnected) archT.append(archEmpty);
      archMore.classList.add('hidden');
      archTitle.textContent = c.title;
      archContinue.onclick = () => continueChat(c);
      archDelete.onclick = () => deleteArchived(c);
      archBox.classList.add('hidden');
      page.classList.add('archive-open');
      loadPage(av);
    }

    function closeArchive() {
      av.chatId = null;
      page.classList.remove('archive-open');
    }

    async function continueChat(c) {
      if (await ask('chat.continue', { chat_id: c.id })) archBox.classList.add('hidden');
    }

    async function deleteArchived(c) {
      if (!window.confirm(`Delete “${c.title}” for good?\n\nIts messages are erased and can’t be brought back. ${MEMORY_NOTE}`)) return;
      if (!await ask('chats.delete', { chat_id: c.id })) return;
      if (av.chatId === c.id) closeArchive();
      loadArchived();
    }

    /** The two chat views start over from the log: a new or continued chat, or messages brought back. */
    function reloadViews() {
      pendingUsers = [];
      for (const id of BUILTIN) {
        const v = views.get(id);
        if (!v) continue;
        for (const el of [...v.transcript.children]) if (el !== v.more && el !== v.empty) el.remove();
        v.turns.clear();
        v.nextBefore = null;
        v.loaded = false;
        v.unread = 0;
        v.liveSince = Date.now() / 1000;
        renderBadge(v);
        v.more.classList.add('hidden');
        if (!v.empty.isConnected) v.transcript.append(v.empty);
        loadPage(v);
      }
    }

    // ---- deleting messages: right-click a message
    function showUndo(text, token) {
      clearTimeout(undoTimer);
      undoToken = token;
      undoMsg.textContent = text;
      undoBar.classList.remove('hidden');
      undoTimer = setTimeout(hideUndo, 8000);
    }
    function hideUndo() {
      clearTimeout(undoTimer);
      undoToken = null;
      undoBar.classList.add('hidden');
    }
    async function undoDelete() {
      const token = undoToken;
      hideUndo();
      if (token) await ask('chat.undo', { token });       // the core says chat.restored; the views reload
    }

    /** Delete a post. A stored post is named by its rows; a live one by this session's turn. */
    async function removePost(p, withReply) {
      const both = withReply && p.pair;
      let req = null;
      if (p.ids.size && (!both || p.pair.ids.size)) req = { ids: [...p.ids, ...(both ? [...p.pair.ids] : [])] };
      else if (p.turn) req = { turn_id: p.turn, part: p.kind === 'user' ? (both ? 'both' : 'user') : 'reply' };
      else if (p.card) req = { card_id: p.card };
      if (!req) return;
      const r = await ask('chat.delete', req);
      if (!r) return;
      showUndo(p.kind === 'user' ? (both ? 'Deleted your message and Connor’s reply.' : 'Deleted your message.')
        : p.kind === 'bot' ? 'Deleted Connor’s reply.' : 'Deleted the message.', r.token);
    }

    const canDelete = p => !!p && (p.ids.size > 0 || !!p.turn || !!p.card);
    function menuFor(p) {
      if (!canDelete(p)) return [];
      if (p.kind !== 'user') return [['Delete', () => removePost(p, false)]];
      return [...(p.pair && canDelete(p.pair) ? [['Delete with Connor’s reply', () => removePost(p, true)]] : []),
        [p.pair && canDelete(p.pair) ? 'Delete this message only' : 'Delete', () => removePost(p, false)]];
    }

    let menu = null;
    function closeMenu() { if (menu) { menu.remove(); menu = null; } }
    function openMenu(x, y, items) {
      closeMenu();
      menu = h('div.ctxmenu', { role: 'menu' }, items.map(([label, run], i) =>
        h(`button${i === 0 ? '.default' : ''}`, { role: 'menuitem', onclick: () => { closeMenu(); run(); } }, label)));
      document.body.append(menu);
      const r = menu.getBoundingClientRect();
      menu.style.left = `${Math.max(2, Math.min(x, window.innerWidth - r.width - 2))}px`;
      menu.style.top = `${Math.max(2, Math.min(y, window.innerHeight - r.height - 2))}px`;
      menu.querySelector('button').focus();
    }
    document.addEventListener('mousedown', e => { if (menu && !menu.contains(e.target)) closeMenu(); }, true);
    document.addEventListener('keydown', e => { if (e.key === 'Escape') closeMenu(); });
    window.addEventListener('blur', closeMenu);
    viewsHost.addEventListener('scroll', closeMenu, true);
    // Only a post that can be deleted gets this menu. Selected text, links and pictures keep the window's own
    // right-click menu (Copy, Copy link, Copy image), so this takes nothing away.
    viewsHost.addEventListener('contextmenu', e => {
      const el = e.target.closest('.post');
      const p = el && el._post;
      const sel = window.getSelection();
      if (!p || (sel && !sel.isCollapsed && el.contains(sel.anchorNode)) || e.target.closest('a, img, input, textarea, select')) return;
      const items = menuFor(p);
      if (!items.length) return;
      e.preventDefault();
      openMenu(e.clientX, e.clientY, items);
    });

    /** chat.deleted: the posts it names leave every view (stored ones by row id, live ones by this session's turn). */
    conn.on('chat.deleted', d => {
      const ids = new Set(d.ids || []);
      const turns = new Map((d.turns || []).map(t => [t.turn_id, t]));
      const cards = new Set(d.cards || []);
      for (const v of views.values()) {
        if (v.pane !== mainPane || v.opens) continue;
        for (const el of [...v.transcript.querySelectorAll(':scope > .post')]) {
          const p = el._post;
          if (!p) continue;
          const t = p.turn && turns.get(p.turn);
          if (![...p.ids].some(i => ids.has(i)) && !(t && (p.kind === 'user' ? t.user : t.reply)) && !(p.card && cards.has(p.card))) continue;
          el.remove();
          if (p.pair && p.pair.pair === p) p.pair.pair = null;
          const live = p.turn && v.turns.get(p.turn);
          if (live) { if (live.user === p) live.user = null; if (live.bot === p) live.bot = null; }
        }
        if (!v.transcript.querySelector(':scope > .post') && !v.empty.isConnected) v.transcript.append(v.empty);
      }
    });
    conn.on('chat.restored', () => reloadViews());
    conn.on('chat.started', () => { closeArchive(); archBox.classList.add('hidden'); hideUndo(); reloadViews(); loadArchived(); });
    conn.on('chats.changed', () => loadArchived());

    // talk.press / talk.release: the core applies hold | toggle | continuous
    const ctl = talkController(conn, () => store.settings);
    let holding = false;
    talk.addEventListener('pointerdown', e => {
      if (e.button !== 0) return;
      holding = true;
      talk.setPointerCapture(e.pointerId);
      if (talkMode(store.settings) === 'hold') talk.classList.add('on');
      ctl.press();
    });
    const release = () => {
      if (!holding) return;
      holding = false;
      ctl.release();
      renderTalk();
    };
    talk.addEventListener('pointerup', release);
    talk.addEventListener('pointercancel', release);
    talk.addEventListener('lostpointercapture', release);
    function renderTalk() {
      const s = store.state || {};
      const { label, hint, latched } = talkLabel(store.settings, s);
      talkLbl.textContent = label;
      talkSub.textContent = hint;
      talk.classList.toggle('latched', latched);
      talk.classList.toggle('on', !!s.listening || latched || (holding && talkMode(store.settings) === 'hold'));
      talkHear.className = 'lamp' + (s.hearing ? ' on' : '');
      talkHear.classList.toggle('hidden', !(latched || s.listening));
      talk.title = { hold: 'Hold to talk', toggle: 'Click to start / stop listening', continuous: 'Click for hands-free listening; click again to stop' }[talkMode(store.settings)] || 'Talk';
    }
    store.watch('settings', renderTalk);
    store.watch('state', s => {
      renderTalk();
      pLamp.className = 'lamp' + (s.listening ? ' on' : '');
      if (s.listening) partial.classList.remove('hidden');
      else if (!pText.textContent) partial.classList.add('hidden');
    });

    // ---------------------------------------------------------- attachments (captures)
    function renderAttachments() {
      clear(attachRow);
      for (const a of attachments) {
        attachRow.append(h('span.chip', safeImg(a.url) && h('img', { src: safeImg(a.url), alt: '' }), `capture ${a.capture_id}`,
          h('button.capbtn', { title: 'Remove', onclick: () => { attachments = attachments.filter(x => x !== a); renderAttachments(); } }, 'r')));
      }
    }
    conn.on('vr.capture.deleted', d => {         // a deleted capture can't go with the next message
      const gone = new Set((d && d.ids) || []);
      if (attachments.some(a => gone.has(a.capture_id))) { attachments = attachments.filter(a => !gone.has(a.capture_id)); renderAttachments(); }
    });
    ctx.attachCapture = (capture_id, url) => {
      if (!attachments.some(a => a.capture_id === capture_id)) attachments.push({ capture_id, url });
      renderAttachments();
      ctx.switchTab('chat');
      if (mainPane.active && !BUILTIN.includes(mainPane.active.id)) selectView('general');
      input.focus();
    };

    // ---------------------------------------------------------- events: speech
    conn.on('stt.partial', d => {
      clearTimeout(finalTimer);
      partial.classList.remove('hidden');
      partial.style.fontStyle = 'italic';
      pText.textContent = d.text || '';
    });
    conn.on('stt.final', d => {
      pText.textContent = `${d.text || ''}`;
      partial.style.fontStyle = 'normal';
      partial.classList.remove('hidden');
      const meta = [d.engine, d.ms !== undefined ? `${Math.round(d.ms)} ms` : null].filter(Boolean).join(', ');
      if (meta) pText.textContent += `   (${meta})`;
      clearTimeout(finalTimer);
      finalTimer = setTimeout(() => { pText.textContent = ''; if (!store.state.listening) partial.classList.add('hidden'); }, 2500);
    });

    // ---------------------------------------------------------- events: agent turns (All + General)
    conn.on('chat.user', d => {
      for (const v of targets('general')) {
        const t = turnOf(v, d.turn_id);
        if (t.user) { setUserImages(t.user, d.images); continue; }
        const pend = pendingUsers.find(x => x.view === v && x.text === d.text);
        if (pend) {
          t.user = pend.p;
          pendingUsers = pendingUsers.filter(x => x !== pend);
          setUserImages(t.user, d.images);
        } else {
          const p = post('user', userName(), { src: srcLabel(d.source) });
          p.text.textContent = d.text || '';
          setUserImages(p, d.images);
          t.user = p;
          add(v, p.el);
          bump(v);
        }
        t.user.turn = d.turn_id;
        if (t.bot) { t.user.pair = t.bot; t.bot.pair = t.user; }
      }
    });
    conn.on('chat.delta', d => {
      for (const v of targets('general')) {
        const b = botOf(v, d.turn_id);
        b.raw += d.text || '';
        b.text.textContent = b.raw;
        scroll(v);
      }
    });
    conn.on('chat.tool', d => {
      for (const v of targets('general')) { setToolLine(botOf(v, d.turn_id), d); scroll(v); }
    });
    conn.on('chat.done', d => {
      for (const v of targets('general')) { finishBot(botOf(v, d.turn_id), d); scroll(v); bump(v); }
    });
    conn.on('chat.error', d => {
      for (const v of targets('general')) { errorBot(botOf(v, d.turn_id || 'err'), d); scroll(v); }
    });

    followClocks(conn);
    conn.on('card', d => {
      const route = cardRouters.get(d.kind);                  // module cards with their own placement
      if (route) { try { if (route(d)) return; } catch (e) { console.error(e); } }
      for (const v of targets('general')) {
        if (d.turn_id) botOf(v, d.turn_id).cards.append(renderCard(d, cardOpts));
        else { add(v, sysCardPost(d)); bump(v); }
        scroll(v);
      }
    });

    // ---------------------------------------------------------- confirmations
    const confirms = new Map();      // confirm_id -> [entry per view]
    conn.on('confirm.request', d => {
      let conv = 'general';
      for (const fn of confirmRouters) { try { const c = fn(d); if (c) { conv = c; break; } } catch (e) { console.error(e); } }
      const timeout = Number(d.timeout) || 90;
      const soft = !!d.auto_approve;          // goes ahead by itself unless interrupted
      const w = softWords(d.kind);
      const started = Date.now();
      const where = targets(conv);
      const entries = where.map(v => {
        const meter = h('div.meter', h('div', { style: { width: '100%' } }));
        const left = h('span', soft ? `${w.going} in ${Math.ceil(timeout)}s` : `${Math.round(timeout)}s`);
        const yes = h('button.default', { onclick: () => respond(true) }, soft ? w.now : 'Yes');
        const no = h('button', { onclick: () => respond(false) }, soft ? 'Cancel' : 'No');
        // optional third button (hub.confirm_choice extra), e.g. "Always allow this session"
        const extra = d.extra && d.extra.id ? h('button', { onclick: () => respond(true, d.extra.id) }, String(d.extra.label || d.extra.id)) : null;
        const box = h(`div.dialog.confirm-box${soft ? '.soft' : ''}`,
          h('div.caption', h('span', soft ? w.caption : 'Confirm action'), h('span.grow'),
            soft ? h('span.badge', h('b', 'auto'), h('i', w.badge)) : h('span.badge.warn', h('b', 'needs'), h('i', 'ok'))),
          h('div.body',
            h('div.msgicon.warn', soft ? '»' : '?'),
            h('div.grow',
              h('div.ctitle', d.title || 'Allow this action?'),
              d.detail ? h('div.cdetail', d.detail) : null,
              h('div.ctimer', meter, left, h('span', soft ? 'say “stop” to cancel' : 'or say “yes” / “no”')),
              h('div.buttons', yes, extra, no))));
        add(v, h('div.post.sys', h('div.author', h('span.name', 'Confirm'), h('span.when', fmtTime())), h('div.content', box)));
        scroll(v, true);
        bump(v);
        return { box, yes, no, extra, left, meter };
      });
      ctx.setTabAlert(where[where.length - 1].pane.tab, true);    // the tab of its own conversation
      const timer = setInterval(() => {
        const rem = Math.max(0, timeout - (Date.now() - started) / 1000);
        for (const e of entries) {
          e.meter.firstChild.style.width = `${(rem / timeout) * 100}%`;
          e.meter.className = 'meter' + (soft ? '' : rem < 10 ? ' err' : rem < 30 ? ' warn' : '');
          e.left.textContent = soft ? (rem > 0 ? `${w.going} in ${Math.ceil(rem)}s` : `${w.going}…`) : `${Math.ceil(rem)}s`;
        }
        if (rem <= 0) clearInterval(timer);
      }, 250);
      confirms.set(d.confirm_id, { entries, timer, soft, w });
      const lock = on => { for (const e of entries) { e.yes.disabled = e.no.disabled = on; if (e.extra) e.extra.disabled = on; } };
      async function respond(approved, choice) {
        lock(true);
        try { await conn.request('confirm.respond', { confirm_id: d.confirm_id, approved, ...(choice ? { choice } : {}) }); }
        catch (e) { lock(false); ctx.toast(`Could not answer: ${e.message}`, 'err'); }
      }
      const mine = entries.find((_, i) => shown(where[i]));
      if (mine && document.activeElement.tagName !== 'TEXTAREA') (soft ? mine.no : mine.yes).focus();   // Enter must not answer it
    });
    conn.on('confirm.resolved', d => {
      const c = confirms.get(d.confirm_id);
      if (!c) return;
      clearInterval(c.timer);
      for (const e of c.entries) {
        e.yes.disabled = e.no.disabled = true;
        if (e.extra) e.extra.disabled = true;
        e.box.classList.add('resolved');
        e.meter.remove();
        e.left.replaceWith(h(`span.stamp.${d.approved ? 'up' : 'down'}`,
          { style: { font: '8px var(--pixel)', padding: '3px 5px', border: '1px solid currentColor', color: d.approved ? 'var(--accent)' : 'var(--red)' } },
          d.approved ? (d.auto ? c.w.stamp : 'APPROVED') : (c.soft ? 'CANCELLED' : 'DENIED')));
      }
      confirms.delete(d.confirm_id);
    });

    // ---------------------------------------------------------- connection
    conn.on('hello', () => {
      // turn ids restart with every core session: forget live turn bookkeeping
      for (const v of views.values()) v.turns.clear();
      pendingUsers = [];
      loadConversations();
      loadArchived();
      if (firstHello) {
        firstHello = false;
        for (const v of [views.get('all'), views.get('general'), ...panes.map(p => p.active)]) if (v && !v.loaded) loadPage(v);
      }
    });

    conn.onStatus(({ status }) => {
      sendBtn.disabled = false;
      talk.disabled = status !== 'open' && !conn.mocks.size;
    });

    makeView('all', 'All', 'all');
    makeView('general', 'General', 'general');

    // ---------------------------------------------------------- module chat hooks
    // defineModule({chat(api)}): contribute conversation sub-tabs, history item renderers, card
    // and confirmation routing. Everything registered here is inert while the module is off
    // (its views are hidden; the core sends no history/events for it).
    for (const def of moduleDefs()) {
      if (!def.chat) continue;
      const api = {
        conn, store, ctx, cardOpts,
        view: (id, label, opts = {}) => ensureView(id, label, { ...opts, module: def.id }),
        pane: opts => makePane({ ...opts, module: def.id }),
        relist: orderTabs,
        conversationPrefix: (prefix, fn) => convPrefixes.set(prefix, fn),
        conversationKind: (kind, fn) => convKinds.set(kind, fn),
        itemRenderer: (type, fn) => itemRenderers.set(type, fn),
        cardRouter: (kind, fn) => cardRouters.set(kind, fn),
        confirmRouter: fn => confirmRouters.push(fn),
        targets, add, bump, scroll, post, when, linkify, renderCard, isDuplicateCard,
        userName, botName, alert: (tab = 'chat') => ctx.setTabAlert(tab, true),
      };
      try { def.chat(api); } catch (e) { console.error(`chat hook ${def.id} failed`, e); }
    }
    if (!mainPane.active) selectView(views.has(savedConv) && views.get(savedConv).pane === mainPane ? savedConv : 'all');

    this._open = openSub;
    this._input = () => (mainPane.active && mainPane.active.opens && mainPane.active.opens.focus) || input;
    this._restick = () => {
      const v = mainPane.active;
      if (!v) return;
      if (v.opens) { v.opens.show(); return; }
      v.unread = 0;
      renderBadge(v);
      scroll(v);
    };
  },

  show() {
    if (this._restick) this._restick();   // content may have arrived while the tab was hidden
    if (this._input) setTimeout(() => this._input().focus(), 0);
  },

  /** switchTab('discord'): a place inside this tab, by the id of the module that owns it. */
  open(at) { if (this._open) this._open(at); },
};
