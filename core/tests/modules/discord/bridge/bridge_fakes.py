"""A simulated Discord Stable UI that produces `uia.Node` trees shaped like the
real accessibility tree (see the selector notes in connor/modules/discord/bridge/client.py)."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

from connor.modules.discord.bridge import winapi
from connor.modules.discord.bridge.client import DISCORD_EPOCH_MS
from connor.modules.discord.bridge.uia import Node

CH_ID = "343215063907434496"
T0 = 1793563000.0


def snowflake(ts: float, seq: int = 0) -> str:
    return str(((int(ts * 1000) - DISCORD_EPOCH_MS) << 22) | seq)


class FNode(Node):
    def __init__(self, role="group", name="", aid="", cls="", children=None, on_invoke=None,
                 value_fn=None, focus_fn=None, rect=None, val="", on_scroll=None, scroll_info_fn=None,
                 set_scroll_fn=None):
        super().__init__(role=role, name=name, aid=aid, cls=cls, children=list(children or []), val=val)
        self._on_invoke, self._value_fn, self._focus_fn, self._rect = on_invoke, value_fn, focus_fn, rect
        self._on_scroll, self._scroll_info_fn, self._set_scroll_fn = on_scroll, scroll_info_fn, set_scroll_fn

    def scroll_info(self):
        return self._scroll_info_fn() if self._scroll_info_fn else None

    def set_scroll(self, percent):
        return bool(self._set_scroll_fn and self._set_scroll_fn(percent))

    def invoke(self) -> bool:
        if self._on_invoke is None:
            return False
        self._on_invoke()
        return True

    def scroll_down(self) -> bool:
        return bool(self._on_scroll and self._on_scroll())

    def scroll_into_view(self) -> bool:
        on_view = getattr(self, "_on_view", None)
        if on_view is None:
            return False
        on_view()
        return True

    def value(self):
        return self._value_fn() if self._value_fn else None

    def has_focus(self) -> bool:
        return bool(self._focus_fn and self._focus_fn())

    def rect(self):
        return self._rect


def T(name):
    return FNode("text", name)


@dataclass
class Msg:
    author: str
    text: str
    ts: float
    id: str = ""
    attachment: bool = False
    edited: bool = False
    emoji: str = ""
    # media accessories: dicts {kind: image|gif|file|sticker|embed, url, name, expose (href in UIA)}
    media: list = field(default_factory=list)
    reactions: bool = False
    reply_to: str = ""                    # id of the message this one replies to
    system: bool = False                  # "X added Y to the group": no author, cls systemMessage_*
    sending: bool = False                 # live: cls isSending_*, under an id that changes when it lands


def media_nodes(m: Msg, fake: "FakeDiscord | None" = None) -> list:
    """Accessory subtrees shaped like Discord's markup (imageWrapper / gifv embed / file / sticker / embed).
    With `fake`: media get screen rects (for crops) and clicking an image opens the viewer."""
    out = []
    for j, a in enumerate(m.media):
        url, expose, name = a.get("url", ""), a.get("expose", True), a.get("name", "")
        k = a["kind"]
        rect = (300, 200 + 120 * j, 420, 300 + 120 * j) if fake is not None else None
        viewer_url = a.get("viewer_url") or url
        open_viewer = (lambda u=viewer_url: fake.open_viewer(u)) if fake is not None else None
        if k == "image":
            out.append(FNode("group", cls="imageWrapper_d4597d", children=[
                *([FNode("link", "", cls="originalLink_d4597d", val=url)] if expose and url else []),
                FNode("button", "Image", cls="clickableWrapper_d4597d", rect=rect, on_invoke=open_viewer, children=[
                    FNode("image", name or "Image", cls="lazyImg_d4597d", rect=rect)])]))
        elif k == "gif":
            out.append(FNode("group", cls="embedWrapper_b558d0 embedMedia_b558d0 gifv_b558d0", children=[
                *([FNode("link", "", cls="originalLink_d4597d", val=url)] if expose and url else []),
                FNode("group", cls="embedVideo_b558d0", rect=rect),
                FNode("button", "Add to Favorites", cls="gifFavoriteButton_b558d0")]))
        elif k == "file":
            out.append(FNode("group", cls="file_b558d0", children=[
                FNode("link", name, cls="fileNameLink_b558d0", val=url if expose else ""), T("12.3 KB")]))
        elif k == "sticker":
            out.append(FNode("group", cls="stickerContainer_b558d0", children=[
                FNode("image", name, cls="sticker_b558d0", rect=rect)]))
        elif k == "embed":
            out.append(FNode("group", cls="embedFull_b558d0 embed_b558d0", children=[
                FNode("link", name, cls="embedTitleLink_b558d0", val=url if expose else ""),
                T("a description")]))
    if m.reactions:
        out.append(FNode("group", cls="reactions_ec6b19", children=[
            FNode("button", "1 reaction, press to react with joy", cls="reaction_ec6b19",
                  children=[FNode("image", ":joy:"), T("1")])]))
    return out


@dataclass
class DM:
    display: str
    username: str
    msgs: list[Msg] = field(default_factory=list)
    unread: int = 0
    group: bool = False
    channel: str = ""


class FakeDiscord:
    def __init__(self, me=("Sammy", "sammy704")):
        self.me = me
        self.dms: list[DM] = []
        self.channel: str | None = None       # display name of the open DM, None = Friends
        self.compose = ""
        self.focused = False
        self.active = False
        self.selected = False                 # Ctrl+A landed
        self.select_all_works = True
        self.key_lag = 0.0                    # editing keys take effect this much later
        self.lagging: list = []
        self.switcher: str | None = None      # quick switcher query, None = closed
        self.logged_in = True
        self.window_ok = True
        self.enter_works = True
        self.list_hidden: set[str] = set()    # DMs scrolled out of the virtualized list
        self.dm_list_scrolls = False          # the DM list has a scrollbar (a long list)
        self.dm_list_pct = 0.0                # past 40 %, what list_hidden hides is rendered
        self.clock = 0.0
        self.keys: list = []
        self.lock = threading.RLock()
        self.focus_on_open = False
        self.servers: list[str] = []          # server names shown by the quick switcher
        self.switcher_ignores_at = False      # simulate servers leaking into '@' results
        self.server_open: str | None = None
        self.redirect_open: str | None = None # invoking any user result opens THIS DM instead
        # GIF picker
        self.expr_tab: str | None = None      # expression picker tab open: None | "gif" | "emoji" | "sticker"
        self.gif_view = "categories"          # GIF tab view: "categories" | "favorites"
        self.gif_button_shown = False         # separate composer GIF button (wide windows only)
        self.favorites: list[tuple[str, str]] = []   # (slug = button name, media url)
        self.fav_page = 6                     # virtualized grid: rendered items per "screen"
        self.fav_offset = 0
        self.expose_fav_urls = False          # live: no URL exposed for favorites
        self.picked: list[str] = []           # slugs of GIFs sent from the picker
        self.scroll_percent = True            # grid exposes ScrollPattern percentages (live: yes)
        self.compose_delay = 0                # snapshots after opening a DM before its composer exists
        self.compose_never_opens = 0          # the first N opens never render a composer (needs re-open)
        self._compose_wait = 0
        self.opens = 0
        self.deliver_after = 0                # own messages appear only after this many snapshots
        self._queued: list = []
        self.hide_new = False                 # own new messages are never rendered
        self.hidden_ids: set[str] = set()
        self.scrolled_up_at: int | None = None   # chat scrolled up: only the first N messages render
        self.viewer: str | None = None        # media viewer open (value: original URL or "")
        self.viewer_opens = True              # clicking an image opens the viewer
        self.viewer_link = True               # the viewer exposes an 'Open in Browser' link (href)
        self.viewer_opened = 0
        self.capture_uniform = False          # PrintWindow gives a blank frame (crop rejected)
        self.captures = 0
        self.pending: list[str] = []          # files attached to the composer, not sent yet
        self.sent_images: list[tuple[list[str], str]] = []   # (file names, caption) per sent message
        self.upload_menu = False              # '+' menu open
        self.dialog_open = False              # native "Upload a File" dialog open
        self.paste_works = True               # posted Ctrl+V of a clipboard image attaches it
        self.plus_opens_dialog = False        # some versions: '+' opens the file dialog directly
        self.reopen_view: str | None = None   # GIF tab reopens in this view ("favorites"/"trending")
        self.render_stages = 0                # snapshots before a freshly opened panel shows its tiles
        self._stage_left = 0
        self.scroll_calls = 0
        self.gif_url_embeds = True            # a bare Tenor URL renders as embed only (text hidden)
        self.embed_url_exposed = True
        # replies (live, Stable 1.0.9267): right click -> menu -> Reply -> bar over the composer
        self.replies: dict[str, str] = {}     # DM -> message id its reply bar points at (kept per channel)
        self.menu_for: str | None = None      # message id whose context menu is open
        self.menu_opens = True                # a posted right click opens the menu
        self.menu_has_reply = True            # the menu lists Reply
        self.menu_off_by_one = False          # the menu opens on the message above the point
        self.reply_item_works = True          # invoking / clicking Reply opens the bar
        self.bar_stuck = False                # 'Cancel reply' and Escape do nothing
        self.dev_mode = True                  # the menu carries 'Copy Message ID'
        self.scrolled_off: set[str] = set()   # message ids above the viewport until scrolled into view
        self.scrolled_into: list[str] = []
        self.emoji_box_hidden = False         # a typed :name: becomes a picture the box can't read back
        self.autocomplete_on = False          # typing ':x' opens a popup that swallows Enter
        self.autocomplete_sticky = False      # the popup stays open until Escape, whatever comes next
        self.autocomplete = False

    # ------------------------------------------------------------ helpers
    def dm(self, display) -> DM:
        return next(d for d in self.dms if d.display == display)

    def add_dm(self, display, username=None, msgs=(), unread=0, group=False, channel=None) -> DM:
        d = DM(display, username or ("" if group else display.lower()), [], unread, group,
               channel or str(int(CH_ID) + len(self.dms)))
        for i, m in enumerate(msgs):
            if not m.id:
                m.id = snowflake(m.ts, i)
            d.msgs.append(m)
        self.dms.append(d)
        return d

    def incoming(self, display, text, ts=None, author=None):
        with self.lock:
            d = self.dm(display)
            ts = ts or (T0 + 1000 + len(d.msgs))
            d.msgs.append(Msg(author or display, text, ts, snowflake(ts, len(d.msgs))))
            if self.channel != display:
                d.unread += 1

    def open(self, display):
        display = self.redirect_open or display
        self.server_open = None
        self.channel = display
        self.dm(display).unread = 0
        self.compose = ""
        self.focused = self.focus_on_open
        self.switcher = None
        self.opens += 1
        # live: the title switches at once, the chat + composer render a moment later
        self._compose_wait = self.compose_delay if self.opens > self.compose_never_opens else 10 ** 9

    def title(self) -> str:
        if not self.logged_in:
            return "Discord"
        if self.server_open:
            return f"#general | {self.server_open} - Discord"
        if self.channel and self.dm(self.channel).group:     # live: a group's title has no @
            return f"{self.channel} - Discord"
        return f"@{self.channel} - Discord" if self.channel else "Friends - Discord"

    # ------------------------------------------------------------ tree
    def build(self) -> Node:
        with self.lock:
            return self._build().link_parents()

    def _build(self) -> Node:
        root = FNode("window", self.title(), cls="Chrome_WidgetWin_1")
        if not self.logged_in:
            root.children.append(FNode("edit", "Email or Phone Number"))
            return root
        strip = FNode("group", "Direct Messages", aid="guild-list-unread-dms")
        for d in self.dms:
            if d.unread and not d.group:
                s = "message" if d.unread == 1 else "messages"
                strip.children.append(FNode("group", children=[T(f"{d.display} , {d.unread} unread {s}")]))
        root.children.append(strip)
        nav = FNode("group", "Private channels", cls="privateChannels_e6b769")
        nav.children.append(FNode("button", "Find or start a conversation", cls="button_a22cb0",
                                  on_invoke=lambda: setattr(self, "switcher", "")))
        lst = FNode("list", "Direct Messages", cls="content_d125d2")
        lst.children.append(FNode("listitem", "Friends4", cls="channel__972a0 container_e45859", children=[
            FNode("link", "Friends 4", cls="link__972a0", on_invoke=lambda: setattr(self, "channel", None))]))
        for d in self.dms:
            if d.display in self.list_hidden and self.dm_list_pct <= 40.0:
                continue
            kind = "group" if d.group else "direct"
            status = "3 Members" if d.group else "Idle"
            link = FNode("link", f"{'unread, ' if d.unread else ''}{d.display} ({kind} message), {status}",
                         cls="link__972a0", on_invoke=(lambda dd=d: self.open(dd.display)),
                         val=f"https://discord.com/channels/@me/{d.channel}",
                         children=([] if d.group else [FNode("image", f"{d.username}, Idle")]) + [T(d.display)])
            lst.children.append(FNode("listitem", d.display, cls="channel__972a0 dm__972a0 container_e45859",
                                      children=[link]))
        nav.children.append(FNode("group", cls="scroller_Bce46W thin_tqapBM scrollerBase_a1", children=[lst],
                                  scroll_info_fn=(lambda: (self.dm_list_pct, 10.0)) if self.dm_list_scrolls else None,
                                  set_scroll_fn=lambda p: setattr(self, "dm_list_pct", p) or True))
        root.children.append(nav)
        panel = FNode("group", "User status and settings", cls="panels__5e434", children=[
            FNode("button", "Manage profile and status", cls="accountPopoutButton__37e49"),
            FNode("group", cls="container_dfb989", children=[T(self.me[0])]),
            FNode("group", cls="subtext_", children=[T(self.me[1]), T("Idle")]),
        ])
        root.children.append(panel)
        if self.switcher is not None:
            users_only = self.switcher.startswith("@") and not self.switcher_ignores_at
            q = self.switcher.lstrip("@").lower()
            opts = []
            for i, s in enumerate(self.servers):
                if q and not users_only and s.lower().startswith(q):
                    def open_server(ss=s):
                        self.server_open, self.channel, self.switcher = ss, None, None
                    opts.append(FNode("listitem", f"{s}, Server", aid=f"quick-switcher-uid_1-item-s{i}",
                                      cls="result__71961", on_invoke=open_server))
            for i, d in enumerate(self.dms):
                if q and not d.group and (d.display.lower().startswith(q) or d.username.startswith(q)):
                    opts.append(FNode("listitem", f"{d.display}, User, {d.username}",
                                      aid=f"quick-switcher-uid_1-item-{i}", cls="result__71961",
                                      on_invoke=(lambda dd=d: self.open(dd.display))))
            root.children.append(FNode("group", "Quick Switcher", children=[
                FNode("combobox", "Quick Switcher", cls="input_ac6cb0"),
                FNode("group", "Results", children=[FNode("list", children=opts)])]))
        self._tick_deliveries()
        if self.channel:
            d = self.dm(self.channel)
            ml = FNode("list", f"Messages in {d.display}", cls="scrollerInner__36d07")
            if d.group:                                  # live: the chat's start has that chat's ID too
                ml.children.append(FNode("group", aid=f"chat-messages-{d.channel}-1", cls="container_w6h4R2"))
            ml.children.append(FNode("thumb", "November 1, 2026", cls="divider__5126c"))
            prev = None
            shown = [m for m in d.msgs if m.id not in self.hidden_ids]
            if self.scrolled_up_at is not None:          # virtualized: nothing below the viewport
                shown = shown[:self.scrolled_up_at]
            for i, m in enumerate(shown):
                if m.system:                             # live: text in message-content, no username
                    ml.children.append(FNode("listitem", f"{m.text}3:54 PM", aid=f"chat-messages-{d.channel}-{m.id}",
                                             cls="messageListItem__5126c", children=[
                        FNode("group", cls="message_SY cozyMessage_SY systemMessage_SY groupStart_SY", children=[
                            FNode("group", aid=f"message-content-{m.id}", children=[T(m.text)])])]))
                    prev = None
                    continue
                kids = []
                if m.reply_to:                           # live: over the header, preview = target's id
                    target = next((x for x in d.msgs if x.id == m.reply_to), None)
                    kids.append(FNode("group", f"{self.me[0]} replying to {target.author if target else ''}",
                                      aid=f"message-reply-context-{m.id}", cls="repliedMessage__5126c", children=[
                        FNode("button", "Jump To Reply", cls="repliedMessageClickableSpine__5126c"),
                        FNode("button", target.author if target else "", cls="username_2i8Bfm clickable_2i8Bfm"),
                        FNode("button", target.text if target else "", cls="repliedTextPreview__5126c", children=[
                            FNode("group", aid=f"message-content-{m.reply_to}", cls="repliedTextContent__5126c",
                                  children=[T(target.text if target else "")])])]))
                if m.author != prev or m.reply_to:
                    kids.append(FNode("group", aid=f"message-username-{m.id}", children=[
                        FNode("button", m.author, children=[T(m.author)])]))
                prev = m.author
                hide = any(a.get("hides_text") for a in m.media)
                content = [T(m.text)] if m.text and not hide else []
                if m.emoji:
                    content.append(FNode("image", m.emoji))
                if m.edited:
                    content.append(T("(edited)"))
                y = (-500 if m.id in self.scrolled_off else 60) + 40 * i       # one row per message
                rect = (640, y, 1000, y + 30)
                kids.append(FNode("group", aid=f"message-content-{m.id}", children=content, rect=rect,
                                  cls="messageContent_2i8Bfm isSending_2i8Bfm" if m.sending else "messageContent_2i8Bfm"))
                if m.attachment:
                    kids.append(FNode("group", aid=f"message-accessories-{m.id}", children=[FNode("article")]))
                elif m.media or m.reactions:
                    kids.append(FNode("group", aid=f"message-accessories-{m.id}", children=media_nodes(m, self)))
                item = FNode("custom", f"{m.author} , {m.text} , 3:00 PM", children=kids)
                li = FNode("listitem", f"{m.author}3:00 PM{m.text}",
                           aid=f"chat-messages-{d.channel}-{m.id}", cls="messageListItem__5126c",
                           children=[item], rect=(600, y, 1400, y + 34))
                li._on_view = lambda mid=m.id: self._scroll_into_view(mid)
                ml.children.append(li)
            chat = [ml]
            for q in self._queued:
                if q[1] is d and q[3]:
                    chat.append(FNode("group", cls="uploadProgress_c4a1b2", children=[
                        T(q[3]), FNode("group", cls="progressBar_c4a1b2")]))
            if self.scrolled_up_at is not None:
                chat.append(FNode("button", "Jump To Present", cls="barButtonMain_b2c4f0",
                                  on_invoke=lambda: setattr(self, "scrolled_up_at", None)))
            root.children.append(FNode("group", "chat", cls="scroller__5126c", rect=(600, 40, 1400, 700), children=chat))
            root.children.append(FNode("edit", f"Message {'' if d.group else '@'}{d.display}",
                                       cls="markup__75297 editor__1b31f slateTextArea_ec4baf",
                                       value_fn=lambda: self._box_value() or "\ufeff\n",
                                       focus_fn=lambda: self.focused, rect=(700, 800, 900, 860)))
            if self._compose_wait > 0:                 # chat still loading: no composer yet
                self._compose_wait -= 1
                root.children.pop()
            # live (Stable 1.0.9266, Nov 2026, narrow hidden window): form > channelTextArea >
            # inner > [attach, slate, buttons__ ["Send a gift", "Add Emoji", "Apps"]]; the separate
            # GIF/sticker buttons only appear on wide windows (`gif_button_shown`)
            row = [FNode("button", "Send a gift", cls="button__74017 button__24af7 noHover__24af7")]
            if self.gif_button_shown:
                row.append(FNode("button", "Open GIF picker", cls="button__74017 button__24af7",
                                 on_invoke=lambda: self._toggle_picker("gif")))
            row += [FNode("button", "Add Emoji", cls="emojiButtonNormal__04eed emojiButton__04eed "
                          "emojiButton__74017 button__74017", on_invoke=lambda: self._toggle_picker("emoji")),
                    FNode("button", "Apps", cls="button_e6e74f")]
            uploads = []
            for i, name in enumerate(self.pending):
                uploads.append(FNode("listitem", cls="upload_e1ed2b", children=[
                    T(name), FNode("button", "Spoiler Attachment"), FNode("button", "Modify Attachment"),
                    FNode("button", "Remove Attachment", on_invoke=(lambda k=i: self._remove_pending(k)))]))
            area = [FNode("list", cls="channelAttachmentArea_b77158", children=uploads)] if uploads else []
            bar = []
            pending = self.replies.get(d.display)
            if pending:
                target = next((x for x in d.msgs if x.id == pending), None)
                bar = [FNode("group", aid="channel-reply-bar-a11y-description", cls="hiddenVisually_b18fe2"),
                       FNode("button", f"Replying to {target.author if target else ''}"),
                       FNode("button", "Cancel reply", cls="closeButton_7ec75", on_invoke=self._cancel_reply)]
            root.children.append(FNode("group", cls="form_f75fb0", children=[
                FNode("group", cls="channelTextArea_f75fb0 channelTextArea__74017", children=[*bar, *area,
                    FNode("group", cls="inner__74017 sansAttachButton__74017", children=[
                        FNode("button", "More message options", cls="attachButton__0923f", rect=(500, 800, 530, 830),
                              on_invoke=self._plus),
                        FNode("group", cls="buttons__74017", children=row)])])]))
            if self.viewer is not None:
                link = [FNode("link", "Open in Browser", cls="anchor_edefb8", val=self.viewer)] \
                    if self.viewer_link and self.viewer else []
                root.children.append(FNode("group", cls="layer_bc663c", children=[
                    FNode("group", "Image", cls="modal_f53d1a mediaViewer_a3f0e2", children=[
                        FNode("image", "Image", cls="image_a3f0e2"), FNode("button", "Close"), *link])]))
            if self.upload_menu:
                root.children.append(FNode("menu", "Channel Actions", children=[
                    FNode("menuitem", "Upload a File", on_invoke=self._open_dialog),
                    FNode("menuitem", "Create Thread"), FNode("menuitem", "Use Apps")]))
            if self.expr_tab:
                root.children.append(self._expression_picker())
            if self.menu_for is not None:
                root.children.append(self._message_menu())
        return root

    # ------------------------------------------------------------ replies
    def message_at(self, y: int) -> Msg | None:
        """The message under screen row y, the way the rows are laid out in _build."""
        shown = [m for m in self.dm(self.channel).msgs if m.id not in self.hidden_ids]
        for i, m in enumerate(shown):
            top = (-500 if m.id in self.scrolled_off else 60) + 40 * i
            if top <= y < top + 34:
                return m
        return None

    def right_click(self, x: int, y: int) -> None:
        if not (self.active and self.channel and self.menu_opens):
            return
        m = self.message_at(y)
        if m is None:
            return
        shown = self.dm(self.channel).msgs
        self.menu_for = shown[max(0, shown.index(m) - 1)].id if self.menu_off_by_one else m.id

    def _pick_reply(self) -> None:
        if self.reply_item_works and self.menu_for:
            self.replies[self.channel] = self.menu_for
            self.focused = True           # live: Discord puts the focus back in the box
        self.menu_for = None

    def _message_menu(self) -> Node:
        items = [FNode("menuitem", "Add Reaction", aid="message-add-reaction", cls="item_c1e9c4")]
        if self.menu_has_reply:
            items.append(FNode("menuitem", "Reply", aid="message-reply", cls="item_c1e9c4",
                               on_invoke=self._pick_reply, rect=(620, 300, 760, 330)))
        items.append(FNode("menuitem", "Copy Text", aid="message-copy-text", cls="item_c1e9c4"))
        if self.dev_mode:
            items.append(FNode("menuitem", "Copy Message ID", aid=f"message-devmode-copy-id-{self.menu_for}",
                               cls="item_c1e9c4"))
        return FNode("menu", "Message Actions", aid="message", cls="menu_c1e9c4", children=items)

    def _cancel_reply(self) -> None:
        if not self.bar_stuck:
            self.replies.pop(self.channel, None)

    def _scroll_into_view(self, mid: str) -> None:
        self.scrolled_into.append(mid)
        self.scrolled_off.discard(mid)

    def _box_value(self) -> str:
        v = self.compose
        if self.emoji_box_hidden:
            import re
            v = re.sub(r":\w+:", "", v)
        return v

    # ------------------------------------------------------------ media viewer
    def open_viewer(self, url: str):
        if self.active and self.viewer_opens:
            self.viewer = url or ""
            self.viewer_opened += 1

    # ------------------------------------------------------------ uploads
    def _plus(self):
        if not self.active:
            return
        if self.plus_opens_dialog:
            self.dialog_open = True
        else:
            self.upload_menu = not self.upload_menu

    def _open_dialog(self):
        if self.active:
            self.upload_menu, self.dialog_open = False, True

    def _remove_pending(self, k: int):
        if self.active and k < len(self.pending):
            self.pending.pop(k)

    def paste_image(self, path: str) -> None:
        self.keys.append(("paste_image", path))
        if self.paste_works and self.active and self.focused and self.channel:
            import os
            self.pending.append(os.path.basename(path))

    def submit_dialog(self, path: str) -> bool:
        if not self.dialog_open:
            return False
        import os
        self.dialog_open = False
        self.pending.append(os.path.basename(path))
        return True

    # ------------------------------------------------------------ expression / GIF picker
    @property
    def picker(self) -> str | None:
        """GIF view shown ("categories" | "favorites"), None when no GIF tab is open."""
        return self.gif_view if self.expr_tab == "gif" else None

    def _toggle_picker(self, tab: str):
        if not self.active:
            return                          # live: popouts ignore clicks while the window isn't active
        if self.expr_tab:
            self.expr_tab = None
        else:
            self._open_tab(tab)

    def _open_tab(self, tab: str):
        """Opening the picker. `reopen_view` simulates Discord restoring the last GIF view
        (Favorites scrolled somewhere / Trending) instead of the category grid; `render_stages`
        = snapshots in which the freshly opened panel shows only its search box."""
        self.expr_tab = tab
        if self.reopen_view:
            self.gif_view = self.reopen_view
        else:
            self.gif_view, self.fav_offset = "categories", 0
        self._stage_left = self.render_stages

    def _expression_picker(self) -> Node:
        tabs = []
        for key, label in (("gif", "GIFs"), ("sticker", "Stickers"), ("emoji", "Emoji")):
            def sel(k=key):
                self._open_tab(k)
            tabs.append(FNode("tabitem", label, aid=f"{key}-picker-tab", cls="navItem_c3d04b", children=[
                FNode("button", label, cls="navButton_c3d04b", on_invoke=sel)]))
        panel = (self._picker_tree() if self.expr_tab == "gif" else
                 FNode("group", aid=f"{self.expr_tab}-picker-tab-panel", children=[FNode("edit", "Search")]))
        return FNode("group", "Expression Picker", cls="positionContainer_c3d04b", children=[
            FNode("group", cls="drawerSizingWrapper_c3d04b", children=[
                FNode("group", cls="contentWrapper_c3d04b", children=[
                    FNode("tab", "Expression Picker", cls="navList_c3d04b", children=tabs), panel])])])

    def _pick_gif(self, slug: str, url: str):
        """Clicking a GIF in the picker sends it to the open channel and closes the picker."""
        if not self.active or not self.channel:
            return
        d = self.dm(self.channel)
        ts = T0 + 2000 + len(d.msgs)
        self._deliver(d, Msg(self.me[0], url, ts, snowflake(ts, len(d.msgs)),
                             media=[{"kind": "gif", "url": url, "expose": self.embed_url_exposed,
                                     "hides_text": True}]))
        self.picked.append(slug)
        self.expr_tab = None

    # ------------------------------------------------------------ delivery of own messages
    def _deliver(self, d: "DM", m: "Msg", upload: str | None = None):
        """Own message -> chat. `deliver_after` builds of delay (an 'uploading' item for
        `upload` meanwhile), `hide_new` = never rendered (e.g. virtualized away)."""
        if self.hide_new:
            self.hidden_ids.add(m.id)
        if self.deliver_after > 0:
            self._queued.append([self.deliver_after, d, m, upload])
        else:
            d.msgs.append(m)

    def _tick_deliveries(self):
        for q in list(self._queued):
            q[0] -= 1
            if q[0] <= 0:
                q[1].msgs.append(q[2])
                self._queued.remove(q)

    def _scroll(self) -> bool:
        if self.picker != "favorites" or self.fav_offset + self.fav_page >= len(self.favorites):
            return False
        self.fav_offset += self.fav_page // 2
        return True

    def _picker_tree(self) -> Node:
        kids = []
        back = FNode("button", "Back", cls="backButton_fed6d3",
                     on_invoke=lambda: setattr(self, "gif_view", "categories"))
        if self._stage_left > 0:                       # live: search box first, tiles ~0.5 s later
            self._stage_left -= 1
            header = [FNode("edit", "Search Klipy", cls="input__75098")]
        elif self.picker == "categories":
            def to_favs():
                self.gif_view, self.fav_offset = "favorites", 0
            # live: button 'Favorites' cls=result__2dc39 > categoryFade > categoryText > text
            def tile(name, inv=None):
                return FNode("button", name, cls="result__2dc39", on_invoke=inv, children=[
                    FNode("group", cls="categoryFade_d02962", children=[
                        FNode("group", cls="categoryText_d02962", children=[T(name)])])])
            kids = [tile("Favorites", to_favs), tile("Trending GIFs", lambda: setattr(self, "gif_view", "trending")),
                    tile("hello"), tile("lol")]
            header = [FNode("edit", "Search Klipy", cls="input__75098")]
        elif self.picker == "trending":
            header = [back, FNode("text", "Trending GIFs", children=[T("Trending GIFs")]),
                      FNode("edit", "Search Klipy", cls="input__75098")]
            kids = [FNode("button", f"trend-{i}", cls="result__2dc39", children=[FNode("group", cls="gif__2dc39")])
                    for i in range(4)]
        else:
            # live: button '<slug>' cls=result__2dc39 > [favButton 'Remove from Favorites',
            # hiddenVisually text, gif__ group 'Unable to play media.'] - no URL anywhere
            header = [back, FNode("text", "Favorites", children=[T("Favorites")]),
                      FNode("edit", "Search Favorites", cls="input__75098")]
            for slug, url in self.favorites[self.fav_offset:self.fav_offset + self.fav_page]:
                kids.append(FNode("button", slug, cls="result__2dc39", rect=(0, 0, 10, 10),
                                  val=url if self.expose_fav_urls else "",
                                  on_invoke=(lambda s=slug, u=url: self._pick_gif(s, u)),
                                  children=[FNode("button", "Remove from Favorites",
                                                  cls="favButton__2dc39 gifFavoriteButton__43deb selected__43deb"),
                                            FNode("group", cls="hiddenVisually_b18fe2",
                                                  children=[T("Remove from Favorites")]),
                                            FNode("group", "Unable to play media.", cls="gif__2dc39")]))
        return FNode("group", aid="gif-picker-tab-panel", cls="contentWrapper_c3d04b", children=[
            FNode("group", cls="gifPicker_d0f4b9", children=[
                FNode("group", cls="header_d0f4b9", children=header),
                FNode("group", cls="results__2dc39 scrollbarGutterStable__99f8c scrollerBase__99f8c",
                      on_scroll=self._scroll, scroll_info_fn=self._scroll_info, set_scroll_fn=self._set_scroll,
                      children=kids)])])

    # live: ScrollPattern percentages; the favorites grid's viewport is ~0.1 % of the content
    def _max_off(self) -> int:
        return max(0, len(self.favorites) - self.fav_page)

    def _scroll_info(self):
        if self.picker != "favorites" or not self.scroll_percent or self._max_off() == 0:
            return None
        return self.fav_offset / self._max_off() * 100.0, self.fav_page / len(self.favorites) * 100.0

    def _set_scroll(self, pct) -> bool:
        if self._scroll_info() is None:
            return False
        self.scroll_calls += 1
        self.fav_offset = round(max(0.0, min(100.0, pct)) / 100.0 * self._max_off())
        return True

    # ------------------------------------------------------------ input
    def post_char(self, ch):
        with self.lock:
            self.keys.append(("char", ch))
            if self.switcher is not None:
                self.switcher += ch
            elif self.focused and self.active:
                self.compose += ch
                if self.autocomplete_on:
                    import re
                    open_now = re.search(r"(?:^|\s):\w+$", self.compose) is not None
                    self.autocomplete = open_now or (self.autocomplete and self.autocomplete_sticky)

    def post_key(self, vk):
        with self.lock:
            self.keys.append(("key", vk))
            if vk == winapi.VK_ESCAPE:
                self.switcher = None
                self.upload_menu = False
                if self.menu_for is not None:          # one popup per Escape
                    self.menu_for = None
                    return
                if self.autocomplete:
                    self.autocomplete = False
                    return
                if self.viewer is not None and self.active:
                    self.viewer = None
                    return
                if self.expr_tab == "gif" and self.gif_view != "categories" and self.active:
                    self.gif_view = "categories"       # live: Escape in Favorites goes Back first
                elif self.active or self.expr_tab is None:
                    self.expr_tab = None
                if self.channel and self.focused and not self.bar_stuck:
                    self.replies.pop(self.channel, None)   # live: cancels a reply, text stays in the box
            elif vk == winapi.VK_BACK and self.focused and self.active:
                self._edit(lambda: setattr(self, "compose", self.compose[:-1]))
            elif vk == winapi.VK_DELETE and self.focused and self.active and self.selected:
                self.selected = False
                self._edit(lambda: setattr(self, "compose", ""))
            elif vk == winapi.VK_RETURN and self.autocomplete:
                self.autocomplete = False              # picks the popup's entry, doesn't send
            elif vk == winapi.VK_RETURN and self.focused and self.active and self.channel and self.pending:
                if self.enter_works:                   # attachment(s) (+ caption) -> one message
                    d = self.dm(self.channel)
                    ts = T0 + 2000 + len(d.msgs)
                    self._deliver(d, Msg(self.me[0], self.compose.strip(), ts, snowflake(ts, len(d.msgs)),
                                         media=[{"kind": "image", "url": "", "name": n, "expose": False}
                                                for n in self.pending],
                                         reply_to=self.replies.pop(self.channel, "")), upload=self.pending[0])
                    self.sent_images.append((list(self.pending), self.compose.strip()))
                    self.pending, self.compose = [], ""
            elif vk == winapi.VK_RETURN and self.focused and self.active and self.channel:
                if self.enter_works and self.compose.strip():
                    d = self.dm(self.channel)
                    ts = T0 + 2000 + len(d.msgs)
                    m = Msg(self.me[0], self.compose, ts, snowflake(ts, len(d.msgs)),
                            reply_to=self.replies.pop(self.channel, ""))
                    t = self.compose.strip()
                    if self.gif_url_embeds and " " not in t and ("tenor.com/" in t or "giphy.com/" in t):
                        m.media = [{"kind": "gif", "url": t, "expose": self.embed_url_exposed, "hides_text": True}]
                    self._deliver(d, m)
                    self.compose = ""

    def _edit(self, apply) -> None:
        """An editing key. With key_lag the client works through them late, like a busy Discord."""
        if self.key_lag:
            self.lagging.append((self.clock + self.key_lag, apply))
        else:
            apply()

    def advance(self, s: float) -> None:
        self.clock += s
        while self.lagging and self.lagging[0][0] <= self.clock:
            self.lagging.pop(0)[1]()

    def sent_enter(self) -> int:
        return sum(1 for k in self.keys if k == ("key", winapi.VK_RETURN))


class FakeBackend:
    def __init__(self, fake: FakeDiscord):
        self.f = fake

    def window(self):
        return 1 if self.f.window_ok else None

    def snapshot(self, hwnd):
        return self.f.build()

    def title(self, hwnd):
        return self.f.title()

    def post_char(self, hwnd, ch):
        self.f.post_char(ch)

    def post_key(self, hwnd, vk):
        self.f.post_key(vk)

    def activate(self, hwnd):
        self.f.active = True
        self.f.keys.append(("activate",))

    def click(self, hwnd, x, y):
        self.f.keys.append(("click", x, y))
        if self.f.active and self.f.channel:
            self.f.focused = True

    def right_click(self, hwnd, x, y):
        self.f.keys.append(("right_click", x, y))
        self.f.right_click(x, y)

    def sleep(self, s):
        self.f.advance(s)

    def now(self):
        return self.f.clock

    def select_all(self, hwnd):
        self.f.keys.append(("select_all",))
        if not self.f.select_all_works:
            return False
        self.f.selected = bool(self.f.focused and self.f.active)
        return True

    # images (LiveBackend: clipboard + posted Ctrl+V / native file dialog)
    def paste_image(self, hwnd, path, until, timeout=4.0):
        self.f.paste_image(path)
        end = self.f.clock + timeout
        while self.f.clock < end:
            if until():
                return True
            self.f.clock += 0.2
        return False

    def file_dialog(self, hwnd, path, timeout=6.0):
        self.f.keys.append(("dialog", path))
        return self.f.submit_dialog(path)

    def cancel_file_dialog(self, hwnd):
        self.f.dialog_open = False

    def capture(self, hwnd):
        """Synthetic window capture (origin 0,0): a gradient, or a blank frame."""
        from PIL import Image
        self.f.captures += 1
        img = Image.new("RGB", (1000, 900), (30, 30, 30))
        if not self.f.capture_uniform:
            px = img.load()
            for y in range(0, 900, 3):
                for x in range(250, 480, 3):
                    px[x, y] = ((x * 7) % 256, (y * 5) % 256, 120)
        return img, (0, 0)


class _Modules:
    """settings.modules stand-in: section(id) -> the given namespace."""

    def __init__(self, **sections):
        self.__dict__.update(sections)
        self.enabled = {}

    def section(self, module_id):
        return getattr(self, module_id, None)


def settings_ns(discord):
    """A SettingsStore stand-in whose .s.modules.section("discord") is `discord`."""
    from types import SimpleNamespace
    return SimpleNamespace(s=SimpleNamespace(modules=_Modules(discord=discord)))
