// Discord module UI: the Discord sub-tab of Chat (DM list + conversation, through the chat hook, with its
// Pause button) and the Discord tab (id "persona"), both shown while the module runs, the discord_draft /
// discord_autoreply cards, and the Modules-tab section, which points to the Discord tab.
import { defineModule } from './registry.js';
import { cardKit } from '../cards.js';
import { h, clear, safeUrl, openExternal } from '../dom.js';
import { isUnavailable } from '../ws.js';
import personaTab from './discord-persona-tab.js';
import { voiceNote } from './discord_voice.js';

const { str, num, fmtTime, openLightbox } = cardKit;

// ------------------------------------------------------------------ discord persona cards
const msgList = v => (Array.isArray(v) ? v : v ? [v] : []).map(str).map(s => s.trim()).filter(Boolean);
const incomingList = v => (Array.isArray(v) ? v.map(str) : str(v).split(/\n+/)).map(s => s.trim()).filter(Boolean);
const DRAFT_STATUS = { pending: 'Pending', sending: 'Sending…', sent: 'Sent', skipped: 'Skipped' };

function bubbles(list, me) {
  return h('div.dmsgs', list.map(t => h(`div.bubble${me ? '.me' : ''}`, t)));
}

function dmThread(friend, incoming, messages, mineLabel = 'draft', replyingTo = '') {
  const inc = incomingList(incoming);
  return h('div.dthread',
    inc.length ? [h('div.dwho', str(friend) || 'them'), bubbles(inc, false)] : null,
    h('div.dwho.me', `you · ${mineLabel}`),
    replyingTo ? h('div.sub', { title: 'The first message goes out as a Discord reply to this one' }, `Replying to: ${replyingTo}`) : null,
    messages.length ? bubbles(messages, true) : h('div.dempty', 'No reply drafted - this one needs you.'));
}

function confMeter(c) {
  const p = num(c);
  if (p === null) return null;
  const v = Math.max(0, Math.min(1, p));
  const lvl = v < 0.35 ? '.err' : v < 0.6 ? '.warn' : '';
  return h('div.dconf', { title: 'How sure the model is that you would send exactly this' },
    h('span.sub', 'confidence'), h(`div.meter${lvl}`, h('div', { style: { width: `${Math.round(v * 100)}%` } })),
    h('span.dpct', `${Math.round(v * 100)}%`));
}

/** Interactive draft card: Approve / Edit / Regenerate / Skip -> persona.draft.* ; follows
 *  persona.draft / persona.sent events and regenerated cards for the same draft_id. */
function renderDiscordDraft(d, opts) {
  const id = d.draft_id;
  const conn = opts.conn || null;
  // messages = the draft's own words (what Edit changes); outgoing = what would really go out,
  // with this DM's prefix; the core works that out so there is one rule for it
  const st = { status: str(d.status) || 'pending', note: str(d.note), messages: msgList(d.messages),
    outgoing: msgList(d.outgoing ?? d.messages), replyingTo: str(d.reply_preview),
    confidence: d.confidence, reason: str(d.reason), mode: 'view', busy: false, error: '' };
  const fresh = r => {
    st.messages = msgList(r.messages); st.outgoing = msgList(r.outgoing ?? r.messages);
    st.replyingTo = str(r.reply_preview);
  };
  const root = h('div.ddraft');
  let cardEl = null;

  const act = (type, payload, onOk, timeout) => {
    if (!conn || st.busy) return;
    st.busy = true; st.error = ''; render();
    conn.request(type, { draft_id: id, ...payload }, { timeout })
      .then(r => { onOk(r || {}); })
      .catch(e => { st.error = e && e.message ? e.message : String(e); })
      .finally(() => { st.busy = false; render(); });
  };
  const approve = messages => act('persona.draft.approve', messages ? { messages } : {}, r => {
    st.status = r.status || 'sent'; st.note = str(r.note); st.mode = 'view';
    if (r.messages) fresh(r);
  });
  const skip = () => act('persona.draft.skip', {}, r => { st.status = r.status || 'skipped'; st.note = str(r.note); });
  const regenerate = instruction => act('persona.draft.regenerate', instruction ? { instruction } : {}, r => {
    fresh(r); st.confidence = r.confidence; st.reason = str(r.reason);
    st.status = 'pending'; st.mode = 'view';
  }, 90000);

  function editor() {
    const ta = h('textarea.dedit', { rows: Math.max(2, st.messages.length + 1), value: st.messages.join('\n') });
    setTimeout(() => ta.focus(), 0);
    return h('div.deditor',
      h('div.sub', 'One message per line - each line is sent separately.'), ta,
      h('div.dbtns',
        h('button.small.default', { disabled: st.busy, onclick: () => {
          const msgs = ta.value.split('\n').map(s => s.trim()).filter(Boolean);
          if (msgs.length) approve(msgs);
        } }, 'Send edited'),
        h('button.small', { disabled: st.busy, onclick: () => { st.mode = 'view'; render(); } }, 'Cancel')));
  }

  function regenBox() {
    const inp = h('input.dinstr', { type: 'text', placeholder: 'Optional direction for the new draft',
      onkeydown: e => { if (e.key === 'Enter') regenerate(inp.value.trim()); if (e.key === 'Escape') { st.mode = 'view'; render(); } } });
    setTimeout(() => inp.focus(), 0);
    return h('div.deditor', inp,
      h('div.dbtns',
        h('button.small.default', { disabled: st.busy, onclick: () => regenerate(inp.value.trim()) }, st.busy ? 'Writing…' : 'Regenerate'),
        h('button.small', { disabled: st.busy, onclick: () => { st.mode = 'view'; render(); } }, 'Cancel')));
  }

  function buttons() {
    return h('div.dbtns',
      h('button.small.default', { disabled: st.busy || !st.messages.length, title: st.messages.length ? 'Send these messages from your account' : 'Nothing to send - edit or regenerate', onclick: () => approve() }, 'Approve'),
      !opts.vr && h('button.small', { disabled: st.busy, onclick: () => { st.mode = 'edit'; render(); } }, 'Edit'),
      h('button.small', { disabled: st.busy, onclick: () => { if (opts.vr) regenerate(''); else { st.mode = 'regen'; render(); } } },
        st.busy && opts.vr ? 'Writing…' : 'Regenerate'),
      h('button.small.danger', { disabled: st.busy, onclick: skip }, 'Skip'));
  }

  function render() {
    clear(root);
    root.append(dmThread(d.friend, d.incoming, st.outgoing, 'draft', st.replyingTo));
    root.append(h('div.dmeta', confMeter(st.confidence), st.reason ? h('div.dreason', st.reason) : null));
    if (st.status !== 'pending') {
      const cls = st.status === 'sent' ? '.up' : st.status === 'skipped' ? '.down' : '';
      root.append(h('div.dstatus', h(`span.stamp${cls}`, DRAFT_STATUS[st.status] || st.status), st.note ? h('span.sub', st.note) : null));
    }
    if (st.error) root.append(h('div.derr', st.error));
    if (st.status === 'pending') {
      if (!conn) root.append(h('div.sub', 'Approve it in the Connor window, or answer the spoken prompt.'));
      else if (st.mode === 'edit' && !opts.vr) root.append(editor());
      else if (st.mode === 'regen' && !opts.vr) root.append(regenBox());
      else root.append(buttons());
    }
    if (cardEl) cardEl.dataset.status = st.status;
  }
  render();

  root._bindCard = el => {
    cardEl = el;
    el.dataset.status = st.status;
    if (!conn) return;
    let seen = false;
    const offs = [];
    const gone = () => {
      if (el.isConnected) { seen = true; return false; }
      if (seen) { offs.forEach(f => f()); return true; }
      return false;
    };
    const same = x => x != null && String(x) === String(id);
    offs.push(conn.on('persona.draft', e => {
      if (gone() || !same(e.draft_id) || !e.status) return;
      st.status = e.status; st.note = str(e.note); render();
    }));
    offs.push(conn.on('persona.sent', e => {
      if (gone() || !same(e.draft_id)) return;
      st.status = 'sent'; if (e.messages) st.outgoing = msgList(e.messages); render();   // what went out
    }));
    offs.push(conn.on('card', c => {
      if (gone() || !c || c.kind !== 'discord_draft' || !c.data || !same(c.data.draft_id) || !c.data.regenerated) return;
      fresh(c.data); st.confidence = c.data.confidence; st.reason = str(c.data.reason);
      st.status = 'pending'; st.mode = 'view'; render();
    }));
  };

  return { title: `Draft reply to ${str(d.friend) || 'friend'}`, body: root, dataset: id != null ? { draftId: String(id) } : null };
}



function renderAutoreply(d) {
  const ts = num(d.ts) || Date.now() / 1000;
  return {
    title: `Auto-replied to ${str(d.label) || str(d.friend) || 'friend'}`,
    body: [
      h('div.dhead', h('span.badge', h('b', 'auto'), h('i', 'sent')), h('span.sub', fmtTime(ts)), h('span.grow'),
        confMeter(d.confidence)),
      dmThread(d.label || d.friend, d.incoming, msgList(d.messages), 'sent'),
    ],
  };
}

// ------------------------------------------------------------------ Discord sub-tab: one view per friend
const MEDIA_TAG = /\[(gif|image|video|attachment|sticker|file|embed)(?::\s*([^\]]+))?\]/gi;
const IMG_EXT = /\.(png|jpe?g|gif|webp)(\?|$)/i;
const friendId = name => `discord:${String(name || '').toLowerCase()}`;
const isGroupKey = key => /^group:\d+$/.test(String(key || ''));
const GROUP_MODE = { off: 'Answers: off', addressed: 'Answers: when addressed', everything: 'Answers: everything' };
const SEND_TIMEOUT_MS = 180000;           // the client may need to start, then paces and checks the send
const READ_TIMEOUT_MS = 60000;

// The Chat tab mounts at boot and runs the chat hook, which sets this up: the DM conversations are
// chat views in a pane of their own, opened from the Discord sub-tab while the module runs.
function chat(api) {
  const { conn, store, when, linkify, renderCard, cardOpts } = api;

  const dmList = h('div.dmlist', { role: 'tablist', 'aria-orientation': 'vertical' });
  const dmNone = h('div.dmnone', 'No friends yet.');
  const dmBlank = h('div.transcript', h('div.empty', 'No DMs to show yet.', h('br'),
    h('span.dim', 'Add friends and groups in the Discord tab, and they show up here.')));
  const dmHost = h('div.convviews', dmBlank);

  // The message box: the user's own words go straight to the open DM (discord.send_text). Its text
  // is kept per DM, so switching DMs can't send it to the wrong friend. Discord gets one line.
  const boxes = new Map();                // view id -> {text, busy, note, err}
  const boxOf = v => {
    if (!boxes.has(v.id)) boxes.set(v.id, { text: '', busy: false, note: '', err: false });
    return boxes.get(v.id);
  };
  const dmInput = h('textarea', { spellcheck: false });
  const dmSend = h('button.default', { onclick: () => sendDm() }, 'Send');
  const dmToName = h('span');
  const dmBreaks = h('span.hint.hidden', 'Goes out as one line: Discord gets spaces where the line breaks are.');
  const dmMode = h('span.hint.hidden');
  const dmNote = h('div.note.dmnote.hidden');
  // Clear context: from now on the persona reads nothing from before this point in the open chat.
  // Two clicks, like Remove elsewhere; the chat itself stays as it is.
  const dmClear = h('button.small.dmclear', {
    title: 'Connor’s replies here read nothing from before this point. The chat stays as it is.',
    onclick: () => clearContext() }, 'Clear context');
  // Pause: all of Discord's answering stops until you resume, so a bad reply seen here can be stopped here. It is the
  // Discord tab's own pause (persona.pause with no minutes), and the same button resumes. Nothing is sent while paused.
  const dmPause = h('button.small.dmpause', { onclick: () => togglePause() }, 'Pause replies');
  const dmPaused = h('span.hint.hidden', 'Replies are paused');
  let pauseState = { paused: false, until: null };       // until: null while paused forever
  let pauseTimer = 0;
  const isPaused = () => pauseState.paused && (pauseState.until === null || pauseState.until * 1000 > Date.now());
  function paintPause() {
    const on = !!store.get('modules.discord.persona_enabled');
    const paused = isPaused();
    dmPause.textContent = paused ? 'Resume replies' : 'Pause replies';
    dmPause.disabled = !on;
    dmPause.dataset.paused = paused ? '1' : '';
    dmPause.title = !on ? 'Answering is off: turn it on in the Discord tab'
      : paused ? 'Discord replies are paused. Click to let Connor answer again.' : 'Stop all Discord auto-replies until you resume';
    dmPaused.classList.toggle('hidden', !paused || !on);
    clearTimeout(pauseTimer);
    if (paused && pauseState.until !== null) pauseTimer = setTimeout(paintPause, Math.max(1000, pauseState.until * 1000 - Date.now() + 500));
  }
  // persona.status says paused_until (null when forever), the persona.paused event says until (-1 when forever)
  const setPause = d => {
    const until = Number(d && (d.paused_until ?? d.until)) || 0;
    pauseState = { paused: !!(d && d.paused), until: until > 0 && !(d && d.paused_forever) ? until : null };
    paintPause();
  };
  async function loadPause() {
    try { setPause(await conn.request('persona.status')); } catch { /* the Discord tab says why */ }
  }
  async function togglePause() {
    if (dmPause.disabled) return;
    const resuming = isPaused();
    dmPause.disabled = true;
    try {
      await conn.request(resuming ? 'persona.resume' : 'persona.pause', {});
      setPause({ paused: !resuming });
    } catch (e) {
      const b = pane.active && boxOf(pane.active);
      if (b) { b.err = true; b.note = isUnavailable(e) ? 'Not changed - the core is not connected.' : `Not changed: ${e.message}`; renderBox(); }
    }
    paintPause();
  }
  conn.on('persona.paused', d => setPause(d));
  conn.on('hello', loadPause);
  store.watch('settings', paintPause);
  const dmBar = h('div.dmto.hidden', dmToName, dmMode, dmBreaks, dmPaused, dmPause, dmClear);
  const dmBox = h('div.composer.hidden', dmInput, h('div.btncol', dmSend));

  function renderBox() {
    const v = pane.active;
    dmBar.classList.toggle('hidden', !v);
    dmBox.classList.toggle('hidden', !v);
    if (clearArmed && clearArmed !== v) disarmClear();     // armed for another chat: start over
    if (!v) return;
    const b = boxOf(v);
    if (dmInput.value !== b.text) dmInput.value = b.text;
    dmInput.readOnly = dmSend.disabled = b.busy;
    dmSend.textContent = b.busy ? 'Sending…' : 'Send';
    dmToName.textContent = v.group ? `To the group ${v.label}:` : `To @${v.label}:`;
    const set = v.group && ((store.get('modules.discord.groups') || []).find(g => `group:${g.id}` === v.group));
    dmMode.textContent = v.group ? GROUP_MODE[(set && set.mode) || 'off'] : '';
    dmMode.classList.toggle('hidden', !v.group);
    dmBreaks.classList.toggle('hidden', !b.text.trim().includes('\n'));
    dmNote.textContent = b.note;
    dmNote.classList.toggle('hidden', !b.note);
    dmNote.classList.toggle('err', b.err);
  }

  async function sendDm() {
    const v = pane.active;
    if (!v) return;
    const b = boxOf(v);
    if (b.busy || !b.text.trim()) return;
    b.busy = true;
    b.note = '';
    renderBox();
    let r;
    try {
      r = await conn.request('discord.send_text', { friend: v.group || v.label, text: b.text }, { timeout: SEND_TIMEOUT_MS });
    } catch (e) {
      r = { ok: false, error: isUnavailable(e) ? 'Not sent - the core is not connected.' : `Check the DM before retrying: ${e.message}` };
    }
    b.busy = false;
    b.err = !(r && r.ok);
    if (r && r.ok) { b.text = ''; b.note = r.note || ''; } else b.note = (r && r.error) || 'Not sent.';
    renderBox();
  }

  let clearArmed = null;                  // the view the first click was for
  let clearTimer = 0;
  function disarmClear() {
    clearTimeout(clearTimer);
    clearArmed = null;
    delete dmClear.dataset.armed;
    dmClear.textContent = 'Clear context';
  }
  async function clearContext() {
    const v = pane.active;
    if (!v || dmClear.disabled) return;
    if (clearArmed !== v) {
      disarmClear();
      clearArmed = v;
      dmClear.dataset.armed = '1';
      dmClear.textContent = 'Click to clear';
      clearTimer = setTimeout(() => { if (clearArmed === v) disarmClear(); }, 3000);
      return;
    }
    disarmClear();
    dmClear.disabled = true;
    const b = boxOf(v);
    let r;
    try {
      r = await conn.request('persona.context.clear', { friend: v.group || v.label }, { timeout: 15000 });
    } catch (e) {
      r = { ok: false, error: isUnavailable(e) ? 'Not cleared - the core is not connected.' : `Not cleared: ${e.message}` };
    }
    dmClear.disabled = false;
    b.err = !(r && r.ok);
    b.note = r && r.ok ? 'Context cleared: replies here read nothing above the marker.' : ((r && r.error) || 'Not cleared.');
    renderBox();
  }

  // Opening a group reads it: a group that isn't set up is only read when you look at it, because
  // reading marks it read on all your devices. Its messages arrive as persona.incoming.
  async function readGroup(v) {
    let r;
    try {
      r = await conn.request('discord.group.read', { friend: v.group }, { timeout: READ_TIMEOUT_MS });
    } catch { return; }
    if (r && !r.ok && r.state && !boxOf(v).text) {
      boxOf(v).note = 'Showing what was already read: the background client isn’t running. Pressing Send starts it.';
      boxOf(v).err = false;
      renderBox();
    }
  }

  dmInput.addEventListener('input', () => {
    const b = pane.active && boxOf(pane.active);
    if (!b || b.busy) return;
    b.text = dmInput.value;
    b.note = '';
    renderBox();
  });
  dmInput.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendDm(); }
  });

  const layout = h('div.dmlayout', h('div.dmside', h('div.dmtitle', 'Direct messages'), dmNone, dmList),
    h('div.dmmain', dmHost, dmNote, dmBar, dmBox));
  const pane = api.pane({ label: 'Discord', title: 'Direct messages and groups', layout, strip: dmList, host: dmHost,
    btnClass: 'dmrow', focus: dmInput,
    onList: rows => {
      dmNone.classList.toggle('hidden', rows.length > 0);
      dmBlank.classList.toggle('hidden', rows.length > 0);
    },
    onSelect: v => {
      renderBox();
      loadPause();
      dmInput.focus();
      if (v.group) readGroup(v);
    } });

  const friendView = (name, lastTs = 0) => api.view(friendId(name), String(name), {
    pane, kind: 'discord', prefix: '@', title: `Discord DM with ${name}`, lastTs,
    empty: h('div.empty', h('span.pixel', `@${name}`), 'Nothing in this DM yet.', h('br'),
      h('span.dim', 'Their messages, Connor’s replies and drafts waiting for you show up here.')),
  });
  // A group's view is keyed by its channel ID. Its name can change, so the row follows it.
  const groupNames = new Map();
  const groupView = (key, label, lastTs = 1) => {
    const name = label || groupNames.get(key) || `Group ${key.slice(-4)}`;
    groupNames.set(key, name);
    const v = api.view(friendId(key), name, {
      pane, kind: 'discord', prefix: '[g] ', title: `Discord group ${name}`, lastTs,
      empty: h('div.empty', h('span.pixel', name), 'Nothing read in this group yet.', h('br'),
        h('span.dim', 'Messages show here with who said each one. Opening a group marks it read on all your devices.')),
    });
    v.group = key;
    const unlisted = !(store.get('modules.discord.groups') || []).some(g => `group:${g.id}` === key);
    if (v.unlisted !== unlisted) {             // only groups added in the Discord tab show
      v.unlisted = unlisted;
      api.relist(pane);
    }
    if (v.label !== name) {
      v.label = name;
      v.btn.querySelector('.lbl').textContent = name;
      v.btn.title = `Discord group ${name}`;
      if (v === pane.active) renderBox();
    }
    return v;
  };
  api.conversationPrefix('discord', conv => {
    const key = conv.slice('discord:'.length);
    return isGroupKey(key) ? groupView(key) : friendView(key);
  });
  api.conversationKind('discord', c => (c.group ? groupView(c.friend, c.label, Number(c.last_ts) || 1)
    : friendView(c.friend || c.label, Number(c.last_ts) || 0)));
  conn.on('discord_bridge.groups', d => {
    for (const g of (d && d.groups) || []) groupView(`group:${g.id}`, g.name);
  });
  store.watch('settings', s => {
    const d = s.modules && s.modules.discord;
    for (const f of (d && d.friends) || []) if (f && f.name) friendView(f.name);
    for (const g of (d && d.groups) || []) groupView(`group:${g.id}`, groupNames.get(`group:${g.id}`) || g.name);
    for (const key of [...groupNames.keys()]) groupView(key);
    if (pane.active && pane.active.group) renderBox();
  });

  function mediaChip(kind, name, url) {
    const k = String(kind || '').toLowerCase();
    const label = h('span.mchip', { title: url || name || k, onclick: url && safeUrl(url) ? () => openExternal(url) : null },
      h('b', k === 'image' ? 'img' : k), name ? h('span', name) : null);
    if (url && safeUrl(url)) label.classList.add('link');
    return label;
  }

  function dmLine(text) {
    text = String(text ?? '');
    const parts = [];
    let last = 0;
    for (const m of text.matchAll(MEDIA_TAG)) {
      if (m.index > last) parts.push(...linkify(text.slice(last, m.index)));
      parts.push(mediaChip(m[1], (m[2] || '').trim()));
      last = m.index + m[0].length;
    }
    if (last < text.length) parts.push(...linkify(text.slice(last)));
    return h('div.dmline', parts);
  }

  function attachmentRow(atts, text) {
    const list = (atts || []).filter(a => a && (a.url || a.name || a.kind));
    if (!list.length) return null;
    return h('div.dmatts', list.map(a => {
      const u = safeUrl(a.url);
      if (u && String(text || '').includes(u)) return null;      // the link is already in the text
      const chip = mediaChip(a.kind || 'file', a.name, u);
      if (!u || !IMG_EXT.test(u)) return chip;
      // image/GIF file: thumbnail (click to zoom) + the chip; a thumbnail that fails to load just goes away
      const im = h('img.dmthumb.hidden', { src: u, alt: a.name || a.kind || 'image', referrerpolicy: 'no-referrer' });
      im.addEventListener('load', () => im.classList.remove('hidden'));
      im.addEventListener('error', () => im.remove());
      im.addEventListener('click', () => openLightbox(u, a.name || 'Image'));
      return [im, chip];
    }));
  }

  const VIA = { auto: ['', 'Sent automatically by Connor'], draft: ['.warn', 'Draft you approved'], typed: ['.off', 'You typed this in Connor'] };

  function dmPost(it) {
    const out = it.dir === 'out';
    const msgs = (it.messages || []).filter(m => m !== null && m !== undefined && String(m).trim());
    const [cls, tip] = VIA[it.via] || VIA.draft;
    const via = out && it.via ? h(`span.badge${cls}`, { title: tip }, h('b', it.via), h('i', 'sent')) : null;
    // which voice wrote an auto-sent reply (the core records it; older rows have none and show nothing)
    const voice = via && it.via === 'auto' ? voiceNote(conn, it.profile, it.detail, via) : null;
    return h(`div.post.dm.${out ? 'out' : 'in'}${it.earlier ? '.earlier' : ''}`,
      h('div.author',
        h('span.name', out ? api.userName() : (it.author || it.friend || 'friend')),
        h('span.when', when(it.ts)),
        h('span.src', it.earlier ? 'earlier' : 'discord'),
        via, voice),
      h('div.content', h('div.dmmsgs', msgs.map(dmLine)), attachmentRow(it.attachments, msgs.join(' '))));
  }

  function draftPost(draft, ts) {
    return h('div.post.dm.draft',
      h('div.author', h('span.name', 'Draft'), h('span.when', when(ts)), h('span.src', 'needs you')),
      h('div.content', renderCard({ kind: 'discord_draft', card_id: '', data: draft }, cardOpts)));
  }

  // a cleared context: the persona reads nothing above this line
  const cutLine = ts => h('div.ctxcut', { title: `Context cleared ${when(ts)}: Connor’s replies read nothing above this line.` },
    h('span', 'Context starts here'));

  // persisted history items of this module (history source "discord")
  api.itemRenderer('dm', it => dmPost(it));
  api.itemRenderer('draft', it => draftPost(it.draft, it.ts));
  api.itemRenderer('context_cut', it => cutLine(it.ts));

  // live cards: drafts go to the friend's DM; auto-replies show as the sent DM (persona.sent)
  api.cardRouter('discord_autoreply', () => true);
  api.cardRouter('discord_draft', d => {
    const data = d.data || {};
    api.alert();
    for (const v of api.targets(friendId(data.friend))) {
      if (api.isDuplicateCard(d, v.transcript)) continue;      // regenerated: the existing card updates itself
      api.add(v, draftPost({ ...data, status: 'pending' }, Date.now() / 1000));
      api.bump(v);
    }
    return true;
  });

  // "Reply to <friend>?" confirmations belong to that DM: discord_safety is the question about a reply
  // held back because it raises someone's safety, the one draft that asks
  api.confirmRouter(d => {
    const m = d.kind === 'discord_safety' && /^Reply to (.+)\?$/.exec(d.title || '');
    return m ? friendId(m[1]) : null;
  });

  conn.on('persona.context', d => {
    for (const v of api.targets(friendId(d.friend))) {
      api.add(v, cutLine(d.since));
      api.scroll(v, true);
    }
  });

  conn.on('persona.incoming', d => {
    for (const v of api.targets(friendId(d.friend))) {
      api.add(v, dmPost({ type: 'dm', dir: d.author === 'me' ? 'out' : 'in', friend: d.friend, author: d.group ? d.name : '',
        ts: d.ts, messages: [d.text], attachments: d.attachments }));
      api.bump(v, d.ts);
    }
  });
  conn.on('persona.sent', d => {
    const typed = d.via === 'typed';          // the user's own message: already read, and in view
    for (const v of api.targets(friendId(d.friend))) {
      api.add(v, dmPost({ type: 'dm', dir: 'out', friend: d.friend, ts: d.ts || Date.now() / 1000, messages: d.messages,
        via: d.via || (d.auto ? 'auto' : 'draft'), profile: d.profile, detail: d.detail }));
      if (typed) api.scroll(v, true);
      api.bump(v, d.ts, typed);
    }
  });
}

// ------------------------------------------------------------------ Modules tab section
// The module is turned on and off by the Enabled box in the section's heading. Everything else is in the Discord tab:
// answering and Pause, the background client, the people Connor answers, the voice, the tuning (Advanced).
function section(body, m) {
  body.append(h('div.row.wrap', { dataset: { note: 'discord-pointer' } },
    h('span', 'Answering, Pause, the background client, friends and groups are in the Discord tab. Whether Connor sends, and whether it asks first: the Discord sends row of General’s Confirmations.'),
    h('button.small', { onclick: () => m.ctx.switchTab('persona') }, 'Discord tab…'),
    h('button.small', { onclick: () => m.ctx.switchTab('confirmations') }, 'Confirmations…')),
  h('div.hint', 'Friends’ names also help speech recognition.'));
}

defineModule({
  id: 'discord',
  tabs: [personaTab],
  section,
  chat,
  cards: { discord_draft: renderDiscordDraft, discord_autoreply: renderAutoreply },
  cardOpts: {
    discord_draft: {
      label: 'discord',
      // a regenerated draft re-emits a card with the same draft_id; the existing card updates itself
      isDuplicate: (card, root) => {
        const d = (card && card.data) || {};
        if (!d.regenerated || d.draft_id == null) return false;
        return !!root.querySelector(`.card[data-draft-id="${CSS.escape(String(d.draft_id))}"]`);
      },
    },
    discord_autoreply: { label: 'discord' },
  },
});
