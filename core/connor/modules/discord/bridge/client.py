"""Discord UI logic on top of `uia.Node` snapshots (backend-agnostic, testable).

Everything here is synchronous and runs on the bridge worker thread.

Selectors (verified against Discord Stable 1.0.9266, English UI, Nov 2026; PTB and Canary, which
the bridge can run too, have not been checked live and can be ahead of these):
  * account panel   button cls `accountPopoutButton_*` -> texts [display, username, status]
  * DM list         listitem cls has `dm_*` -> link "unread, tomfox (direct message), Pinned, Idle"
                    + image "tomfox, Idle" (username, status)
  * group DM        (verified live, Stable 1.0.9267) link "book club (group message), 3 Members", its
                    href ends in the channel ID. Title "book club - Discord" (no @), composer
                    "Message book club", list "Messages in book club". There's no quick switcher
                    route, so it's opened by the ID in the link, and the ID in the message list's
                    aids proves which chat is open. System lines ("X added Y") are listitems
                    whose message group has cls `systemMessage_*` and no author.
  * unread DM strip group aid `guild-list-unread-dms` -> text "tomfox , 1 unread message"
  * home            listitem link named "Friends" / "Friends 4" (badge)
  * message list    list "Messages in tomfox" (cls `scrollerInner_*`)
                    listitem aid `chat-messages-<channel>-<message>`
                      aid `message-username-<id>`  (only on the first message of a group)
                      aid `message-content-<id>`   (text, links, emoji images)
                      aid `message-accessories-<id>` (attachments / embeds)
  * compose         edit cls `slateTextArea_*`, name "Message @tomfox"
  * replies         (verified live, Stable 1.0.9267) posted right click on a message -> menu aid
                    `message` -> menuitem aid `message-reply` (+ `message-devmode-copy-id-<id>`
                    with developer mode) -> button "Replying to tomfox" + button "Cancel reply"
                    above the composer, whose name and focus stay. A sent reply has group aid
                    `message-reply-context-<id>` holding `message-content-<replied message id>`.
                    A posted WM_MOUSEMOVE doesn't render the hover toolbar. Escape cancels a
                    pending reply, even with text in the box.
  * quick switcher  button "Find or start a conversation" -> combobox + options
                    "tomfox, User, tomfox"
  * window title    "@tomfox - Discord" when a DM is open, "Friends - Discord" at home
  * link href       Node.val (UIA Value): verified live on links ("https://discord.com/channels/@me/<id>")
  * media (from Discord's DOM, not yet seen live): image = button "Image" > image alt;
                    gifv embed = video group (cls embedVideo_) + "Add to Favorites" button;
                    file = link cls fileNameLink_ (name = filename); sticker = image cls sticker_
  * GIF picker      (verified live) composer "Add Emoji" (cls emojiButton_*; narrow window has no GIF
                    button) -> tab aid `gif-picker-tab` -> panel aid `gif-picker-tab-panel` ->
                    button 'Favorites' cls result__* -> favorites = button '<slug>' cls result__*
                    (+ favButton child); slug only, no URL. Needs the window active (hidden desktop).
"""
from __future__ import annotations

import difflib
import logging
import random
import re
import time
from dataclasses import dataclass
from typing import Protocol

from ..common import channel_id_of, group_id, group_key
from . import winapi
from .uia import Node

log = logging.getLogger(__name__)

DISCORD_EPOCH_MS = 1420070400000
MAX_LEN = 2000


class Backend(Protocol):
    def window(self) -> int | None: ...
    def snapshot(self, hwnd: int) -> Node | None: ...
    def title(self, hwnd: int) -> str: ...
    def post_char(self, hwnd: int, ch: str) -> None: ...
    def post_key(self, hwnd: int, vk: int) -> None: ...
    def activate(self, hwnd: int) -> None: ...                 # active window of the HIDDEN desktop
    def click(self, hwnd: int, x: int, y: int) -> None: ...    # posted click, screen coords
    # optional: def wheel(self, hwnd, x, y, delta) -> None     # posted mouse wheel, screen coords
    # optional: def right_click(self, hwnd, x, y) -> None      # posted right click, screen coords
    def sleep(self, s: float) -> None: ...
    def now(self) -> float: ...


SELECT_DELETE_WAIT_S = 1.5    # select all + Delete: one edit, so it lands quickly
CLEAR_WAIT_S = 4.0            # one Backspace per character: a long draft needs a while


class NotReady(RuntimeError):
    pass


# --------------------------------------------------------------------------- helpers
_NON_ALNUM = re.compile(r"[\W_]+", re.UNICODE)


def _fold(s: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFKC", s or "").casefold()


def norm(s: str) -> str:
    """Case-insensitive, symbol-insensitive name key: 'LULU', 'LuLu ♥' -> 'lulu'.
    Unicode letters/digits are kept (names like 'ғᴀᴄᴇʟᴇss' don't collapse to nothing)."""
    return _NON_ALNUM.sub(" ", _fold(s)).strip()


def alnum(s: str) -> str:
    return _NON_ALNUM.sub("", _fold(s))


def snowflake_ts(mid: str | int | None) -> float | None:
    try:
        return ((int(mid) >> 22) + DISCORD_EPOCH_MS) / 1000.0
    except (TypeError, ValueError):
        return None


def clean_compose_value(v: str | None) -> str:
    return (v or "").replace("\ufeff", "").replace("\u200b", "").strip()


def prepare_text(text: str) -> str:
    """Single line (Enter would send early; Shift state can't be posted reliably)."""
    t = re.sub(r"[ \t]*\r?\n[ \t]*", " ", (text or "").strip())
    return re.sub(r"[ \t]{2,}", " ", t)


def title_channel(title: str) -> str | None:
    """'@tomfox - Discord' -> 'tomfox', also with a build's name after it; anything else -> None."""
    m = re.match(r"^@(.+?) - Discord(?: PTB| Canary)?$", title or "")
    return m.group(1) if m else None


@dataclass
class DMEntry:
    display: str
    username: str
    unread: bool
    group: bool
    link: Node
    channel: str = ""             # channel ID from the link's href


@dataclass
class Account:
    display: str = ""
    username: str = ""

    def names(self) -> set[str]:
        return {n.lower() for n in (self.display, self.username) if n}


# --------------------------------------------------------------------------- parsing
def account(root: Node) -> Account | None:
    btn = root.find(lambda n: n.role == "button" and n.has_cls("accountPopoutButton"))
    if btn is None:
        btn = root.find(lambda n: n.role == "button" and n.name == "Manage profile and status")
    if btn is None:
        return None
    # names are siblings of the button: [display] [username, status]
    t = btn.texts()
    if not t and btn.parent is not None:
        t = [x for c in btn.parent.children if c is not btn for x in c.texts()]
    return Account(display=t[0] if t else "", username=t[1] if len(t) > 1 else "")


def logged_in(root: Node) -> bool:
    return account(root) is not None


_DM_LINK = re.compile(r"^(?P<unread>unread, )?(?P<name>.+?) \((?P<kind>direct|group) message\)")


def dm_entries(root: Node) -> list[DMEntry]:
    out = []
    for li in root.find_all(lambda n: n.role == "listitem" and n.has_cls("dm_")):
        link = li.find(lambda n: n.role == "link")
        if link is None:
            continue
        m = _DM_LINK.match(link.name)
        if not m:
            continue
        user = ""
        img = li.find(lambda n: n.role == "image" and ", " in n.name)
        if img is not None:
            user = img.name.rsplit(", ", 1)[0]
        out.append(DMEntry(display=m.group("name").strip(), username=user, unread=bool(m.group("unread")),
                           group=m.group("kind") == "group", link=link, channel=channel_id_of(link.val)))
    return out


_UNREAD = re.compile(r"^(?P<name>.+?) , (?P<n>[\d,]+) unread messages?$")


def unread_strip(root: Node) -> list[tuple[str, int]]:
    """Avatars Discord shows above the server list for DMs with unread messages."""
    box = root.by_aid("guild-list-unread-dms")
    if box is None:
        return []
    out = []
    for n in box.walk():
        if n.role == "text":
            m = _UNREAD.match(n.name)
            if m:
                out.append((m.group("name").strip(), int(m.group("n").replace(",", ""))))
    return out


def home_link(root: Node) -> Node | None:
    return root.find(lambda n: n.role == "link" and re.match(r"^Friends( \d+)?$", n.name or "") is not None)


def compose_box(root: Node) -> Node | None:
    ed = root.find(lambda n: n.role == "edit" and n.has_cls("slateTextArea"))
    return ed or root.find(lambda n: n.role == "edit" and n.name.startswith("Message @"))


def message_list(root: Node) -> Node | None:
    lst = root.find(lambda n: n.role == "list" and n.has_cls("scrollerInner"))
    return lst or root.find(lambda n: n.role == "list" and n.name.startswith("Messages in "))


_CHAT_AID = re.compile(r"^chat-messages-(\d+)-")


def open_channel(root: Node) -> str:
    """The channel ID of the chat on screen, from its own message ids, "" with no chat rendered.
    A title can read the same for two chats. This can't, so groups are verified by it."""
    lst = message_list(root)
    for c in lst.children if lst is not None else ():
        m = _CHAT_AID.match(c.aid or "")
        if m:
            return m.group(1)
    return ""


def dm_list_scroller(root: Node) -> Node | None:
    """What scrolls the DM list: live, a group with a class named exactly `scroller`."""
    box = root.find(lambda n: n.role == "list" and n.name == "Direct Messages")
    while box is not None and not any(t.split("_")[0] == "scroller" for t in box.cls.split()):
        box = box.parent
    return box


def chat_scroller(root: Node) -> Node | None:
    """The chat's scrolling element: the class named exactly `scroller`. The message list
    (scrollerInner) has that prefix, but it is as tall as the whole chat and doesn't scroll."""
    box = message_list(root)
    while box is not None and not any(t.split("_")[0] == "scroller" for t in box.cls.split()):
        box = box.parent
    return box


def message_item(root: Node, mid: str) -> Node | None:
    """The list item of message `mid` in the open channel's list. A snowflake is unique, so
    finding it in the DM that was verified means the message really is in that DM."""
    lst = message_list(root)
    if lst is None or not mid:
        return None
    return next((li for li in lst.children if li.role == "listitem" and li.aid.startswith("chat-messages-")
                 and li.aid.endswith(f"-{mid}")), None)


def reply_bar(root: Node) -> Node | None:
    """The "Replying to <name>" bar over the composer, or None."""
    form = root.find(lambda n: n.has_cls("channelTextArea")) or root
    return form.find(lambda n: n.role == "button" and (n.name or "").startswith("Replying to ")) \
        or form.by_aid("channel-reply-bar-a11y-description")


def cancel_reply_button(root: Node) -> Node | None:
    form = root.find(lambda n: n.has_cls("channelTextArea")) or root
    return form.find(lambda n: n.role == "button" and (n.name or "").strip().lower() == "cancel reply")


def reply_menu_item(root: Node) -> Node | None:
    return root.find(lambda n: n.role == "menuitem" and n.aid == "message-reply")


def replied_id(li: Node, mid: str) -> str | None:
    """Which message `mid` replies to: its id, "" for a reply whose target isn't shown (deleted,
    or media with no text to preview), None when it isn't a reply."""
    ctx = li.by_aid(f"message-reply-context-{mid}")
    if ctx is None:
        return None
    for n in ctx.walk():
        m = re.fullmatch(r"message-content-(\d+)", n.aid or "")
        if m:
            return m.group(1)
    return ""


def replied_name(li: Node, mid: str) -> str:
    """Whose message `mid` replies to, "" when it isn't a reply. Live: a button cls `username_*`
    in the reply context, which also shows the target's id unless that message is gone."""
    ctx = li.by_aid(f"message-reply-context-{mid}")
    btn = ctx.find(lambda n: n.role == "button" and n.has_cls("username")) if ctx is not None else None
    return (btn.name or "").strip() if btn is not None else ""


def _content_text(node: Node | None) -> str:
    if node is None:
        return ""
    parts = node.texts()
    if parts and parts[-1].strip() == "(edited)":
        parts = parts[:-1]
    return re.sub(r"\s+", " ", "".join(parts)).strip()


# --------------------------------------------------------------------------- media / attachments
_URL = re.compile(r"https?://[^\s<>\"'`]+", re.I)
_GIF_HOSTS = ("tenor.com", "giphy.com", "gfycat.com", "klipy.com")
_IMG_EXT = {"png", "jpg", "jpeg", "webp", "bmp", "heic", "avif", "tif", "tiff"}
_VID_EXT = {"mp4", "webm", "mov", "mkv", "m4v", "avi"}
_GENERIC_LABELS = {"", "image", "gif", "video", "attachment", "file", "sticker", "embed", "play", "link",
                   "add to favorites", "remove from favorites", "open original", "open in browser"}
# subtrees in the accessories that aren't media (reactions, buttons, thread/reply chrome)
_SKIP_CLS = ("reaction", "threadSuggestion", "repliedMessage", "hoverBar", "buttonContainer")


def _host_path(url: str) -> tuple[str, str]:
    m = re.match(r"^[a-z]+://([^/?#]+)([^?#]*)", url or "", re.I)
    if not m:
        return "", ""
    return m.group(1).lower(), m.group(2)


def _ext(path_or_name: str) -> str:
    m = re.search(r"\.([a-z0-9]{2,5})$", (path_or_name or "").lower())
    return m.group(1) if m else ""


def _url_of(n: Node) -> str | None:
    for s in (n.val, n.name):
        m = _URL.match((s or "").strip())
        if m:
            return m.group(0).rstrip(").,!?")
    return None


def is_gif_url(url: str | None) -> bool:
    host, path = _host_path(url or "")
    return (any(host == h or host.endswith("." + h) for h in _GIF_HOSTS)
            or _ext(path) in ("gif", "gifv"))


def media_kind(url: str | None, label: str = "", role: str = "", cls: str = "", gif_hint: bool = False) -> str:
    """image|gif|video|file|sticker|embed for one media element."""
    host, path = _host_path(url or "")
    lab, c = (label or "").lower(), (cls or "").lower()
    ext = _ext(path) or _ext(lab)
    if "sticker" in c or lab.endswith(" sticker") or lab.startswith("sticker"):
        return "sticker"
    # strong evidence: URL host / file extension
    if is_gif_url(url) or ext == "gif":
        return "gif"
    if ext in _VID_EXT:
        return "video"
    if ext in _IMG_EXT:
        return "image"
    # weak evidence: classes / labels / a "GIF" badge somewhere in the accessories
    if "gif" in c or lab == "gif" or gif_hint:
        return "gif"
    if "video" in c or lab == "video" or role == "video":
        return "video"
    if role == "image" or lab == "image" or "image" in c:
        return "image"
    if host.endswith(("discordapp.com", "discordapp.net", "discord.com")) and "/attachments/" in path:
        return "file"
    if ext and not url and role == "link":
        return "file"
    if "file" in c and role == "link":
        return "file"
    return "embed"


def _media_name(url: str | None, label: str, kind: str) -> str:
    lab = (label or "").strip()
    if lab and lab.lower() not in _GENERIC_LABELS and not _URL.match(lab):
        return lab
    if url:
        host, path = _host_path(url)
        seg = path.rstrip("/").rsplit("/", 1)[-1]
        if seg:
            return seg
        return host
    return kind


def _is_emoji(n: Node) -> bool:
    return n.role == "image" and re.fullmatch(r":[\w~+-]+:", n.name or "") is not None


def _skipped(n: Node) -> bool:
    if any(n.has_cls(p) for p in _SKIP_CLS):
        return True
    return n.role == "button" and "reaction" in (n.name or "").lower()


def _accessory_media(acc: Node, keep_nodes: bool = False) -> list[dict]:
    gif_hint = any((n.role in ("text", "image") and (n.name or "").strip().upper() == "GIF")
                   or any("gif" in t.lower() for t in n.cls.split()) for n in acc.walk())
    items: list[dict] = []
    stack = [acc]
    while stack:
        n = stack.pop()
        if n is not acc and _skipped(n):
            continue
        if n.role == "link":
            url = _url_of(n)
            label = n.name if not _URL.match((n.name or "").strip()) else ""
            if not label:
                img = n.find(lambda x: x.role == "image" and x.name and not _is_emoji(x))
                label = img.name if img is not None else ""
            if url or label:
                items.append({"url": url, "label": label, "role": "link", "cls": n.cls, "node": n})
            continue                                   # an image inside a link is the same item
        if n.role == "image" and not _is_emoji(n) and n.name:
            items.append({"url": _url_of(n), "label": n.name, "role": "image", "cls": n.cls, "node": n})
            continue
        if n.role in ("group", "custom", "other") and any(k in n.cls.lower() for k in ("video", "gifv")) \
                and not n.find(lambda x: x is not n and x.role in ("link", "image")):
            items.append({"url": _url_of(n), "label": n.name, "role": "video", "cls": n.cls, "node": n})
            continue
        stack.extend(reversed(n.children))
    out: list[dict] = []
    for it in items:
        kind = media_kind(it["url"], it["label"], it["role"], it["cls"], gif_hint)
        d = {"url": it["url"], "kind": kind, "name": _media_name(it["url"], it["label"], kind)}
        if keep_nodes:
            d["_node"] = it["node"]
        out.append(d)
    return out


def _text_media(content: Node | None, text: str) -> list[dict]:
    """Media URLs that are part of the message text (e.g. a Tenor link sent from the GIF picker)."""
    urls: list[str] = []
    if content is not None:
        for n in content.walk():
            if n.role == "link":
                u = _url_of(n)
                if u:
                    urls.append(u)
    urls += [m.group(0).rstrip(").,!?") for m in _URL.finditer(text or "")]
    out = []
    for u in urls:
        _host, path = _host_path(u)
        kind = media_kind(u)
        if kind == "embed" and not (_ext(path) in _IMG_EXT | _VID_EXT):
            continue                                  # ordinary web link: stays text only
        out.append({"url": u, "kind": kind, "name": _media_name(u, "", kind)})
    return out


def _merge_media(items: list[dict]) -> list[dict]:
    """Dedupe by URL; drop URL-less generic entries when a URL'd one exists."""
    out: list[dict] = []
    by_url: dict[str, dict] = {}
    for it in items:
        u = it["url"]
        if u:
            key = u.rstrip("/").lower()
            prev = by_url.get(key)
            if prev is not None:
                if prev["kind"] == "embed" and it["kind"] != "embed":
                    prev["kind"] = it["kind"]
                if prev["name"] == _media_name(u, "", prev["kind"]) and it["name"] != prev["name"]:
                    prev["name"] = it["name"]
                continue
            by_url[key] = it
        out.append(it)
    if by_url:
        has_gif = any(it["kind"] == "gif" for it in by_url.values())
        out = [it for it in out if it["url"] or (it["name"].lower() not in _GENERIC_LABELS and
                                                 not (has_gif and it["kind"] == "gif"))]
    return out


def message_media(li: Node, mid: str, text: str, keep_nodes: bool = False) -> list[dict]:
    """Attachments of one message item. keep_nodes: also '_node' (the UIA element) per
    accessory item, for opening the media viewer / cropping (never leaves the worker)."""
    content = li.by_aid(f"message-content-{mid}")
    acc = li.by_aid(f"message-accessories-{mid}")
    items = _text_media(content, text)
    if acc is not None:
        items += _accessory_media(acc, keep_nodes)
    return _merge_media(items)


def media_text(atts: list[dict]) -> str:
    """Text stand-in for a message without text: its URLs, else '[kind: name]' tags."""
    urls = [a["url"] for a in atts if a.get("url")]
    if urls:
        return " ".join(dict.fromkeys(urls))
    tags = [f"[{a['kind']}: {a['name']}]" if a["name"] and a["name"] != a["kind"] else f"[{a['kind']}]"
            for a in atts]
    return " ".join(tags) or "[attachment]"


def parse_messages(root: Node, me: Account | None) -> list[dict]:
    """Visible messages of the open channel, oldest first.

    Each: {author: "me"|"them", name, text, ts, id, attachments: [{url, kind, name}]}.
    A message without text gets its media URLs (or "[gif: name]"-style tags, or
    "[attachment]") as text."""
    lst = message_list(root)
    if lst is None:
        return []
    my = me.names() if me else set()
    out: list[dict] = []
    author = ""
    for li in lst.children:
        if li.role != "listitem" or not li.aid.startswith("chat-messages-"):
            continue
        mid = li.aid.rsplit("-", 1)[-1]
        if li.find(lambda n: n.has_cls("systemMessage")) is not None:
            author = ""                     # "X added Y": nobody's words, and no author to carry on
            continue
        uname = li.by_aid(f"message-username-{mid}")
        if uname is not None:
            t = uname.texts()
            author = t[0] if t else (uname.find(lambda n: n.role == "button") or uname).name
        elif not author:
            # first visible item is a group continuation: "Author , text , time" label
            lab = li.find(lambda n: " , " in n.name and n is not li)
            if lab is not None:
                author = lab.name.split(" , ", 1)[0]
        content = li.by_aid(f"message-content-{mid}")
        text = _content_text(content)
        atts = message_media(li, mid, text)
        if not text:
            acc = li.by_aid(f"message-accessories-{mid}")
            if not atts and (acc is None or not acc.children):
                continue                    # system line (call, pin...) - skip
            text = media_text(atts)
        m = {"author": "me" if author.lower() in my else "them", "name": author, "text": text,
             "ts": snowflake_ts(mid) or time.time(), "id": mid, "attachments": atts}
        ref = replied_id(li, mid)
        if ref is not None:
            m["reply_to"] = ref
            m["reply_to_name"] = replied_name(li, mid)
        if content is not None and content.has_cls("isSending"):
            m["sending"] = True             # live: for ~0.3 s after Enter, under an id that then changes
        out.append(m)
    return out


_ID_TOKEN = re.compile(r"^\d{5,}$|^(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9]{10,}$|^[A-Za-z0-9]{16,}$")


def _slug_words(seg: str) -> str:
    seg = re.sub(r"\.(gif|gifv|mp4|webm|webp|png|jpe?g)$", "", seg or "", flags=re.I)
    toks = [t for t in re.split(r"[-_+\s]+|%20", seg) if t]
    if len(toks) > 2 and toks[-1].isdigit() and toks[-2].lower() == "gif":
        toks.pop()                                     # tenor: slug-gif-<id>
    elif len(toks) > 1 and _ID_TOKEN.match(toks[-1]):
        toks.pop()                                     # giphy: slug-<id>
    if len(toks) > 1 and toks[-1].lower() == "gif":
        toks.pop()
    return " ".join(toks).strip().lower()


def gif_title(url: str) -> str:
    """Readable title from a GIF URL slug:
    tenor.com/view/cat-dance-gif-123 -> 'cat dance'; giphy.com/gifs/funny-cat-3o7TKSjRrf -> 'funny cat'."""
    _host, path = _host_path(url)
    segs = [s for s in path.split("/") if s]
    title = _slug_words(segs[-1] if segs else "")
    if not title or title in ("tenor", "giphy", "klipy", "gif", "media", "view") or _ID_TOKEN.match(title):
        return "gif"
    return title


def slug_title(slug: str) -> str:
    """Title for a picker favorite's slug: 'hop-on-vrchat-vrchat' -> 'hop on vrchat vrchat',
    'cat-dance-gif-123' -> 'cat dance'. Opaque ids ('GvsXaYhWQAAsFvx') stay as they are."""
    s = (slug or "").strip()
    if not re.search(r"[-_+\s]", s):
        return s                                       # single token: keep (ids, "l8wjuln51gb")
    return _slug_words(s) or s


_GIF_BUTTON_LABELS = {"open gif picker", "gif", "gifs", "select gif", "open gifs", "gif picker"}
_EMOJI_BUTTON_LABELS = {"add emoji", "select emoji", "open emoji picker", "emoji", "add emoji, gif or sticker"}


def composer_buttons(root: Node) -> Node | None:
    """The button row right of the message box (cls `buttons__*` in the chat form)."""
    form = root.find(lambda n: n.has_cls("channelTextArea"))
    scope = form or root
    return scope.find(lambda n: n.has_cls("buttons_")) or form


def gif_button(root: Node) -> Node | None:
    """Composer's own GIF button. Discord only shows it when the chat is wide enough;
    narrow windows (like the hidden one, Nov 2026: row = "Send a gift", "Add Emoji",
    "Apps") reach GIFs through the expression picker (`emoji_button` -> GIFs tab)."""
    scope = composer_buttons(root) or root
    for n in scope.walk():
        if n.role != "button":
            continue
        lab = (n.name or "").strip().lower()
        if lab in _GIF_BUTTON_LABELS or n.has_cls("gifButton") or n.has_cls("gifPickerButton"):
            return n
    return None


def emoji_button(root: Node) -> Node | None:
    """Composer's expression-picker button ("Add Emoji", cls `emojiButton__*`)."""
    scope = composer_buttons(root) or root
    for n in scope.walk():
        if n.role == "button" and (n.has_cls("emojiButton") or (n.name or "").strip().lower() in _EMOJI_BUTTON_LABELS):
            return n
    return None


MEDIA_KINDS = {"image", "gif", "video", "sticker"}
_VIEWER_LINK_NAMES = ("open in browser", "open original", "original", "open in new tab", "download")
_DISCORD_MEDIA_HOSTS = ("cdn.discordapp.com", "media.discordapp.net", "images-ext-1.discordapp.net",
                        "images-ext-2.discordapp.net")


def media_targets(msgs: list[dict], include_me: bool = False, max_msgs: int = 3,
                  ids: set[str] | None = None) -> list[dict]:
    """Newest (up to max_msgs) messages from the friend since the account's last message
    that have image/GIF/video/sticker attachments without a url/path yet."""
    out = []
    for m in reversed(msgs):
        if m.get("author") == "me" and not include_me:
            break
        if ids is not None and m.get("id") not in ids:
            continue
        if any(a.get("kind") in MEDIA_KINDS and not a.get("url") and not a.get("path")
               for a in m.get("attachments") or []):
            out.append(m)
            if len(out) >= max_msgs:
                break
    return out


def media_viewer(root: Node) -> Node | None:
    """Discord's media viewer / image modal (opened by clicking an image), or None: an element
    with a viewer-ish class, else the modal layer around an 'Open in Browser'-style link."""
    v = root.find(lambda n: any(k in n.cls.lower() for k in _VIEWER_CLS))
    if v is not None:
        return v
    link = root.find(_viewer_link_pred)
    if link is None:
        return None
    node = link
    while node.parent is not None and node.parent is not root:
        if any(k in node.cls.lower() for k in ("modal", "layer", "backdrop")) or node.role == "window":
            return node
        node = node.parent
    return link.parent or link


_VIEWER_CLS = ("mediaviewer", "zoomlightbox", "imagemodal", "carouselmodal", "lightbox", "mediamodal")


def _viewer_link_pred(n: Node) -> bool:
    return n.role in ("link", "button", "menuitem") and (n.name or "").strip().lower() in _VIEWER_LINK_NAMES


def viewer_url(viewer: Node | None) -> str | None:
    """The original media URL inside the viewer: a link named 'Open in Browser' / 'Open
    original' with an href (UIA Value), else any link to Discord's media CDN."""
    if viewer is None:
        return None
    for n in viewer.walk():
        if _viewer_link_pred(n) and _url_of(n):
            return _url_of(n)
    for n in viewer.walk():
        u = _url_of(n) if n.role in ("link", "image") else None
        if u and _host_path(u)[0] in _DISCORD_MEDIA_HOSTS:
            return u
    return None


def _crop_ok(img) -> bool:
    """Reject empty / near-uniform crops (loading placeholders, 'Unable to play media')."""
    if img is None or img.width < 12 or img.height < 12:
        return False
    try:
        small = img.convert("L").resize((24, 24))
        lo, hi = small.getextrema()
        return hi - lo >= 12
    except Exception:
        return False


_REMOVE_ATTACHMENT = ("remove attachment", "delete attachment", "remove upload")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024        # Discord's free upload limit


def pending_uploads(root: Node) -> list[Node]:
    """Files attached to the composer but not sent yet (Discord's upload preview above the
    message box: one item per file, each with a 'Remove Attachment' button; area cls
    `channelAttachmentArea*`). Returns the remove buttons (or the items)."""
    form = root.find(lambda n: n.has_cls("channelTextArea")) or root
    btns = [n for n in form.walk() if n.role == "button" and (n.name or "").strip().lower() in _REMOVE_ATTACHMENT]
    if btns:
        return btns
    area = form.find(lambda n: n.has_cls("channelAttachmentArea") or n.has_cls("uploadArea"))
    if area is None:
        return []
    return [n for n in area.children if n.role in ("listitem", "group", "custom")] or [area]


def _uploading(root: Node, filename: str) -> bool:
    """An upload-in-progress item (progress bar / 'uploading' class / the file's name) in the
    chat area - Discord shows these between Enter and the finished message."""
    lst = message_list(root)
    scope = lst.parent if lst is not None and lst.parent is not None else root
    fn = (filename or "").strip().lower()
    for n in scope.walk():
        c = n.cls.lower()
        if any(k in c for k in ("uploadprogress", "progressbar", "uploading", "progresscontainer")):
            return True
        if fn and n.role == "text" and (n.name or "").strip().lower() == fn:
            return True
    return False


def attach_button(root: Node) -> Node | None:
    """Composer's '+' ("More message options" / "Upload a File", cls attachButton*)."""
    form = root.find(lambda n: n.has_cls("channelTextArea")) or root
    return form.find(lambda n: n.role == "button" and (n.has_cls("attachButton") or (n.name or "").strip().lower()
                                                       in ("more message options", "upload a file", "upload")))


def upload_menu_item(root: Node) -> Node | None:
    return root.find(lambda n: n.role in ("menuitem", "button", "listitem")
                     and (n.name or "").strip().lower().startswith("upload a file"))


def gif_picker(root: Node) -> Node | None:
    p = root.by_aid("gif-picker-tab-panel")
    return p or root.find(lambda n: n.has_cls("gifPicker") or n.aid == "gif-picker")


def expression_picker(root: Node) -> Node | None:
    """The emoji/GIF/sticker popout (any tab), or None when closed."""
    tab = root.find(lambda n: n.aid in ("gif-picker-tab", "emoji-picker-tab", "sticker-picker-tab")
                    or n.aid.endswith("-picker-tab-panel"))
    if tab is not None:
        node = tab
        while node.parent is not None and not (node.has_cls("positionContainer") or node.has_cls("expressionPicker")
                                               or node.has_cls("contentWrapper")):
            node = node.parent
        return node if node.parent is not None else tab
    return root.find(lambda n: n.has_cls("expressionPicker") or n.has_cls("emojiPicker"))


def gif_tab(root: Node) -> Node | None:
    t = root.by_aid("gif-picker-tab")
    if t is not None:
        return t
    pick = expression_picker(root)
    if pick is None:
        return None
    return pick.find(lambda n: n.role in ("tabitem", "tab", "button", "listitem")
                     and (n.name or "").strip().lower() in ("gifs", "gif"))


def _favorites_view(picker: Node) -> bool:
    """Favorites view: a 'Favorites' header and no category tiles (Trending etc.)."""
    return gif_view_state(picker) == "favorites"


def _back_button(picker: Node) -> Node | None:
    return picker.find(lambda n: n.role == "button" and ((n.name or "").strip().lower() == "back"
                                                         or n.has_cls("backButton")))


def favorites_tile(picker: Node) -> Node | None:
    """The 'Favorites' category tile (live: button 'Favorites' cls=result__* > categoryFade/Text)."""
    for n in picker.walk():
        if n.role == "button" and (n.name or "").strip() == "Favorites" and \
                n.find(lambda x: x.has_cls("categoryText") or x.has_cls("categoryFade")) is not None:
            return n
    t = picker.find(lambda n: n.has_cls("categoryText") and "Favorites" in n.texts())
    return t


def gif_view_state(picker: Node | None) -> str:
    """What the GIF tab shows (verified live, Stable 1.0.9266):
      categories  search box 'Search Klipy' + tiles (button 'Favorites', 'Trending GIFs', ...)
      favorites   Back + 'Favorites' header + 'Search Favorites' (+ result buttons with favButton)
      other       Back + another header (Trending GIFs / a category / search results)
      loading     panel present but not rendered yet (first ~0.5 s after opening)
      closed      no GIF panel"""
    if picker is None:
        return "closed"
    edits = [(n.name or "").strip().lower() for n in picker.walk() if n.role == "edit"]
    has_back = _back_button(picker) is not None
    if any(e == "search favorites" for e in edits) or (has_back and any(
            n.role in ("text", "header") and (n.name or "").strip() == "Favorites" for n in picker.walk())):
        return "favorites"
    if any(n.has_cls("favButton") for n in picker.walk()) and not favorites_tile(picker):
        return "favorites"
    if favorites_tile(picker) is not None:
        return "categories"
    if has_back:
        return "other"
    return "loading"


def debug_tree(node: Node | None, max_lines: int = 400) -> str:
    """Compact indented dump (role, name, aid, cls, val) for diagnostics."""
    if node is None:
        return "(none)"
    out: list[str] = []

    def rec(n: Node, d: int) -> None:
        if len(out) >= max_lines:
            return
        bits = [n.role]
        if n.name:
            bits.append(repr(n.name[:60]))
        if n.aid:
            bits.append(f"aid={n.aid}")
        if n.cls:
            bits.append(f"cls={n.cls[:60]}")
        if n.val:
            bits.append(f"val={n.val[:100]}")
        out.append("  " * d + " ".join(bits))
        for c in n.children:
            rec(c, d + 1)
    rec(node, 0)
    return "\n".join(out)


def _picker_gifs(picker: Node) -> tuple[list[dict], int]:
    """(entries, number of unnamed media items). Entry: {slug, title, url, node}.

    Live (Stable 1.0.9266, Nov 2026, provider Klipy): each favorite is
    `button '<slug>' cls=result__*` > [button 'Remove from Favorites' cls=favButton__*,
    hidden text, group cls=gif__* ('Unable to play media.')]. The name is the GIF's slug
    ('hop-on-vrchat-vrchat', 'GIF 5'); no href/src/description is exposed anywhere, so
    url is None unless some element carries a URL Value."""
    out: list[dict] = []
    seen: set[str] = set()
    blind = 0
    stack = [picker]
    while stack:
        n = stack.pop()
        is_fav = n.role == "button" and n.has_cls("result_") and any(c.has_cls("favButton") for c in n.children)
        url = _url_of(n) if n.role in ("link", "image", "listitem", "button", "group", "custom", "other") else None
        if is_fav or url:
            if url is None:
                inner = n.find(lambda x: x is not n and bool(_url_of(x)))
                url = _url_of(inner) if inner is not None else None
            label = (n.name or "").strip()
            if _URL.match(label) or label.lower() in _GENERIC_LABELS:
                label = ""
            if not label and url is None:
                blind += 1
                continue
            if not label:
                img = n.find(lambda x: x is not n and x.role == "image" and x.name
                             and x.name.lower() not in _GENERIC_LABELS and not _URL.match(x.name))
                label = img.name.strip() if img is not None else ""
            slug = label if is_fav and label else ""
            if not slug and url:
                segs = [s for s in _host_path(url)[1].split("/") if s]
                slug = segs[-1] if segs else url
            key = (url or slug).rstrip("/").lower()
            if key and key not in seen:
                seen.add(key)
                title = slug_title(slug) if is_fav else (label or gif_title(url))
                out.append({"slug": slug, "title": title, "url": url, "node": n})
            continue
        if n.role == "image" and not n.children:
            blind += 1
        stack.extend(reversed(n.children))
    return out, blind


def match_friend(entries: list[DMEntry], friend: str) -> DMEntry | None:
    """1:1 DM whose display name or username matches `friend` (exact, then fuzzy)."""
    f = norm(friend.lstrip("@"))
    dms = [e for e in entries if not e.group]
    for e in dms:
        if f and f in (norm(e.display), norm(e.username)):
            return e
    best, score = None, 0.0
    for e in dms:
        for cand in (e.display, e.username):
            s = difflib.SequenceMatcher(None, f, norm(cand)).ratio() if cand else 0.0
            if s > score:
                best, score = e, s
    return best if score >= 0.9 else None


_EMOJI_NAME = re.compile(r":[\w~+-]{2,}:")


def texts_match(sent: str, shown: str) -> bool:
    a, b = alnum(sent), alnum(shown)
    if not a:
        return clean_compose_value(sent) == clean_compose_value(shown)
    if a == b or a in b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8:
        return True
    # a typed :name: becomes an emoji picture that the message box may not read back as text,
    # which sinks the comparison when a long name sits in front of a short message
    plain = alnum(_EMOJI_NAME.sub("", sent))
    return plain != a and bool(plain) and (plain == b or plain in b)


def _bare_url(text: str) -> str | None:
    t = (text or "").strip()
    m = _URL.fullmatch(t)
    return m.group(0) if m else None


def message_matches(sent: str, m: dict) -> bool:
    """Is parsed message `m` the one we just sent? A message that is only a GIF/media
    URL is rendered by Discord as just the embed (the URL text is hidden), so compare
    against the attachment URLs too, and accept any media for a bare URL."""
    if texts_match(sent, m.get("text", "")):
        return True
    url = _bare_url(sent)
    if not url:
        return False
    atts = m.get("attachments") or []
    key = alnum(url)
    if any(a.get("url") and alnum(a["url"]) == key for a in atts):
        return True
    return bool(atts) and not any(a.get("url") for a in atts)   # embed whose URL isn't exposed


# --------------------------------------------------------------------------- driver
class DiscordUI:
    def __init__(self, backend: Backend, typing_cps: float = 14.0, rng: random.Random | None = None):
        self.b = backend
        self.typing_cps = typing_cps
        self.rng = rng or random.Random()
        self.me: Account | None = None
        self.last_error = ""
        self.last_debug = ""          # UIA dump of the relevant subtree when a GIF-picker step fails
        self.last_send_status = ""    # last media send: confirmed | unconfirmed | failed
        self.last_reply: dict = {}    # last send's reply: {wanted, opened, verified, why}
        self._compose_mismatch: tuple | None = None
        self._group: tuple[str, str] | None = None   # the group DM opened last: (channel ID, name)
        self.fav_resume: float | None = None   # favorites scan: scroll % to resume from (None = done)
        self.media_dir: str | None = None       # where cropped incoming media goes (None = no crops)
        self._media_cache: dict[str, dict] = {}  # "<msgid>:<i>" -> {url?, path?} (failures too)
        self.last_media_debug = ""
        self._wheel_scroll = False              # GIF grid: scroll with posted wheel (SetScrollPercent slow)
        self._wheel_tried = False

    # ---- state
    def hwnd(self) -> int:
        h = self.b.window()
        if not h:
            raise NotReady("Discord window not found on the bridge desktop")
        return h

    def root(self) -> Node:
        h = self.hwnd()
        r = self.b.snapshot(h)
        if r is None:
            raise NotReady("UI Automation snapshot failed")
        self.me = account(r)          # None when logged out
        return r

    def title(self) -> str:
        return self.b.title(self.hwnd())

    def _open_group(self) -> str | None:
        """The name of the group this worker opened, if that chat is still on screen."""
        if self._group is None:
            return None
        cid, display = self._group
        return display if open_channel(self.root()) == cid else None

    def current_dm(self) -> str | None:
        """The open chat's name: a 1:1 DM's from the title, a group's when its ID checks out."""
        return self._open_group() or title_channel(self.title())

    def current_key(self) -> str | None:
        """Like current_dm, with a group as its key: what the bridge files the chat under."""
        return group_key(self._group[0]) if self._open_group() is not None else title_channel(self.title())

    # ---- navigation
    def go_home(self) -> bool:
        if self._group is None and self.title().startswith("Friends"):
            return True
        link = home_link(self.root())
        if link is None or not link.invoke():
            return False
        self._group = None
        return self._wait(lambda: self.title().startswith("Friends"), 3.0)

    def open_dm(self, friend: str) -> str | None:
        """Open the 1:1 DM with `friend`, or the group whose key this is. Returns the chat's
        display name or None."""
        cid = group_id(friend)
        if cid:
            return self.open_group(cid)
        self._group = None
        cur = self.current_dm()
        root = self.root()
        e = match_friend(dm_entries(root), friend)
        if e is not None:
            # a group can be called "@name" and show the same title: its ID tells them apart
            if cur == e.display and (not e.channel or open_channel(root) in ("", e.channel)):
                return e.display
            if e.link.invoke() and self._wait(lambda: self.current_dm() == e.display, 4.0):
                return e.display
        if cur is not None and norm(cur) == norm(friend):
            return cur
        return self._open_via_switcher(friend)

    def open_group(self, cid: str) -> str | None:
        """Open a group DM by its channel ID: the link of its entry in the DM list. The quick
        switcher has no prefix for groups, and a name may be blank or shared, so the only proof
        it's open is that same ID on the chat's messages. Returns the group's name or None."""
        root = self.root()
        e = self._group_entry(root, cid)
        if e is None:
            self.last_error = f"no group with channel {cid} in the DM list"
            return None
        self._group = None
        if open_channel(root) != cid and not e.link.invoke():
            self.last_error = f"couldn't open the group {e.display!r}"
            return None
        if not self._wait(lambda: open_channel(self.root()) == cid, 6.0, 0.25):
            self.last_error = f"the group {e.display!r} didn't open"
            return None
        self._group = (cid, e.display)
        return e.display

    def _group_entry(self, root: Node, cid: str, budget_s: float = 20.0) -> DMEntry | None:
        """A group's entry in the DM list. The list is virtualized, and a group that's been quiet
        can sit far down it, so walk it if it isn't rendered, and go back to the top after."""
        def find(r: Node) -> DMEntry | None:
            return next((e for e in dm_entries(r) if e.group and e.channel == cid), None)
        e = find(root)
        box = dm_list_scroller(root) if e is None else None
        info = box.scroll_info() if box is not None else None
        if info is None:
            return e
        step = max(0.8 * (info[1] or 1.0), 0.5)
        end = self.b.now() + budget_s
        pct = 0.0
        while e is None and pct < 100.0 and self.b.now() < end:
            pct = min(100.0, pct + step)
            box.set_scroll(pct)
            self.b.sleep(0.25)
            r = self.root()
            e = find(r)
            box = dm_list_scroller(r) or box
        if e is None:
            box.set_scroll(0.0)
        return e

    def _open_via_switcher(self, friend: str) -> str | None:
        """Quick-switcher fallback for DMs scrolled out of the virtualized list.
        Discord's switcher searches users, channels AND servers, so: query with a
        leading '@' (users only, `switcher_query`), pick only options labelled
        "<display>, User, <username>", invoke it (never Enter) and verify the view
        that opened is that user's DM ('@display' title) before returning."""
        from ..common import switcher_query, title_matches
        if friend.strip().startswith("#"):
            self.last_error = "the bridge only handles DMs, not channels"
            return None
        query = switcher_query(friend)                    # '@name'
        root = self.root()
        btn = root.find(lambda n: n.role == "button" and n.name == "Find or start a conversation")
        if btn is None or not btn.invoke():
            self.last_error = f"no DM with {friend!r} in the list and the quick switcher didn't open"
            return None
        h = self.hwnd()
        self.b.sleep(0.6)
        box = self.root().find(lambda n: n.role == "combobox" and n.has_cls("input_"))
        if box is None:
            self.last_error = "quick switcher input not found"
            return None
        for ch in query:
            self.b.post_char(h, ch)
            self.b.sleep(0.05)
        self.b.sleep(0.9)
        f = norm(friend.lstrip("@"))
        is_id = friend.lstrip("@").strip().isdigit() and 15 <= len(friend.lstrip("@").strip()) <= 21
        pick = None
        users = []
        for opt in self.root().find_all(lambda n: n.role == "listitem" and n.aid.startswith("quick-switcher-")):
            parts = [p.strip() for p in opt.name.split(",")]
            if len(parts) >= 2 and parts[1] == "User":
                users.append((opt, parts[0]))
                if f in {norm(parts[0]), norm(parts[-1])}:
                    pick = (opt, parts[0])
                    break
        if pick is None and is_id and len(users) == 1:
            pick = users[0]          # a user ID is unique: the single user result is that person
        if pick is None:
            self.b.post_key(h, winapi.VK_ESCAPE)
            self.last_error = f"no user named {friend!r} in the quick switcher"
            return None
        opt, display = pick

        def opened() -> bool:
            cur = self.current_dm()                       # None unless the title is '@… - Discord'
            return cur is not None and (cur == display or title_matches(self.title(), friend))
        if opt.invoke() and self._wait(opened, 4.0):
            return self.current_dm()
        self.b.post_key(h, winapi.VK_ESCAPE)
        self.last_error = "quick switcher result didn't open the friend's DM"
        return None

    # ---- reading
    def read(self, friend: str, limit: int = 30) -> list[dict]:
        if self.open_dm(friend) is None:
            if not self.last_error:
                self.last_error = f"couldn't open DM with {friend!r}"
            return []
        self.b.sleep(0.3)
        msgs = [m for m in parse_messages(self.root(), self.me) if not m.get("sending")]
        return msgs[-limit:] if limit else msgs

    def ready_dm(self, friend: str, wait_s: float = 6.0) -> str | None:
        """Open the friend's DM and wait until its composer ("Message @<display>") is there.
        Live failure this fixes: after parking on Friends, invoking the DM link switches the
        window title at once, but the chat + composer render a moment later (longer for big
        DMs) - a send that checked the composer right away failed with "compose box not
        found / doesn't belong to the DM" and a retry a minute later worked. Waits up to
        `wait_s`, then re-opens the DM once (via Friends) and waits again."""
        for attempt in range(2):
            display = self.open_dm(friend)
            if display is None:
                return None
            if self._wait(lambda: self._compose(display) is not None, wait_s, step=0.3):
                return display
            log.info("composer for DM %r not ready after %.0f s (attempt %d)", display, wait_s, attempt + 1)
            if attempt == 0:
                try:
                    self.go_home()
                except NotReady:
                    pass
        self.last_error = "compose box not found / doesn't belong to the DM (re-opened once)"
        return None

    # ---- compose
    def _compose(self, display: str) -> Node | None:
        root = self.root()
        ed = compose_box(root)
        if ed is None:
            return None
        if self._group is not None and display == self._group[1]:
            # a group's box is that chat's when the chat's own ids say so: an unnamed group's label
            # is its members' names, which aren't checked, but it's never a 1:1 DM's "Message @name"
            if open_channel(root) != self._group[0] or (ed.name or "").startswith("Message @"):
                return None
            return ed
        # safety: the box must belong to this DM ("Message @tomfox"); case/symbols ignored
        if ed.name and norm(ed.name) != norm(f"Message @{display}"):
            if self._compose_mismatch != (ed.name, display):      # log once, not on every poll
                self._compose_mismatch = (ed.name, display)
                log.warning("compose box %r doesn't match DM %r", ed.name, display)
            return None
        return ed

    def focus_compose(self, display: str) -> Node | None:
        """Keyboard focus into the compose box. Chromium only routes posted keys to
        the page when its window is active (on the hidden desktop) and the web view
        has focus: activate + posted click in the box does both. UIA SetFocus alone
        is not enough (verified)."""
        h = self.hwnd()
        for _ in range(3):
            ed = self._compose(display)
            if ed is None:
                return None
            if ed.has_focus():
                return ed
            self.b.activate(h)
            self.b.sleep(0.2)
            r = ed.rect()
            if r:
                self.b.click(h, (r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
            self.b.sleep(0.3)
        ed = self._compose(display)
        return ed if ed is not None and ed.has_focus() else None

    def _compose_empty(self, display: str) -> bool:
        ed = self._compose(display)
        return ed is not None and not clean_compose_value(ed.value())

    def clear_compose(self, display: str) -> bool:
        """Empty the box without sending. Discord works through posted keys one at a time, and a
        long draft takes a while, so this waits for the box to empty rather than looking once
        after a fixed pause. Select all + Delete first: End only reaches the end of a line."""
        h = self.hwnd()
        for attempt in range(2):
            ed = self._compose(display)
            if ed is None:
                return False
            v = clean_compose_value(ed.value())
            if not v:
                return True
            if self.focus_compose(display) is None:
                self.last_error = "couldn't focus the message box to clear an existing draft"
                return False
            select_all = getattr(self.b, "select_all", None)
            if select_all is not None and select_all(h):
                self.b.post_key(h, winapi.VK_DELETE)
                if self._wait(lambda: self._compose_empty(display), SELECT_DELETE_WAIT_S, 0.1):
                    return True
            self.b.post_key(h, winapi.VK_END)
            for _ in range(len(v) + 2):
                self.b.post_key(h, winapi.VK_BACK)
                self.b.sleep(0.01)
            if self._wait(lambda: self._compose_empty(display), CLEAR_WAIT_S, 0.15):
                return True
        ed = self._compose(display)
        log.info("a draft of %d characters stayed in the message box", len(clean_compose_value(ed.value())) if ed else 0)
        return False

    def type_text(self, display: str, text: str) -> bool:
        """Type into the DM's compose box (no Enter). True if the box shows the text."""
        h = self.hwnd()
        ed = self._compose(display)
        if ed is None:
            self.last_error = "compose box not found"
            return False
        if clean_compose_value(ed.value()) and not self.clear_compose(display):
            self.last_error = self.last_error or "couldn't clear an existing draft"
            return False
        if self.focus_compose(display) is None:
            self.last_error = "couldn't focus the compose box"
            return False
        self.b.sleep(0.15)
        cps = max(self.typing_cps, len(text) / 20.0)        # never type longer than ~20 s
        for i, ch in enumerate(text):
            self.b.post_char(h, ch)
            self.b.sleep(max(0.005, self.rng.gauss(1.0 / cps, 0.3 / cps)))
            if i and i % 40 == 0 and self.current_dm() != display:
                self.last_error = "channel changed while typing"
                return False
        ok = self._wait(lambda: texts_match(text, clean_compose_value((self._compose(display) or Node()).value())), 2.0)
        if not ok:
            self.last_error = "compose box doesn't show the typed text"
        return ok

    # ---- replies
    def clear_reply(self) -> bool:
        """Cancel a pending reply so it can't catch the next message. Discord keeps one per
        channel, for as long as the client runs. True when no bar is left."""
        root = self.root()
        if reply_bar(root) is None:
            return True
        gone = lambda: reply_bar(self.root()) is None      # noqa: E731
        if self._press(cancel_reply_button(root), gone, 1.5):
            return True
        h = self.hwnd()                                    # Escape cancels it too (text stays in the box)
        self.b.activate(h)
        self.b.post_key(h, winapi.VK_ESCAPE)
        return self._wait(gone, 1.5)

    def _drop_stale_reply(self) -> bool:
        """Before any send: a bar left over from an earlier failure would turn it into a reply."""
        if self.clear_reply():
            return True
        self.last_error = "a reply bar is stuck over the message box and wouldn't clear"
        return False

    def _close_menu(self) -> None:
        if self.root().find(lambda n: n.role == "menu") is not None:
            self.b.post_key(self.hwnd(), winapi.VK_ESCAPE)
            self._wait(lambda: self.root().find(lambda n: n.role == "menu") is None, 1.0)

    def _in_view(self, root: Node, node: Node) -> bool:
        """Is `node` inside the chat's scroller? A posted click lands on whatever is at that
        point, so a message scrolled out of view must not be clicked by its coordinates."""
        r = node.rect()
        if not r:
            return False
        box = chat_scroller(root)
        v = box.rect() if box is not None else None
        return v is None or (r[1] >= v[1] and (r[1] + r[3]) // 2 < v[3])

    def _open_reply(self, display: str, mid: str) -> str:
        """Open Discord's reply on message `mid` of the open DM: right click -> Reply. "" when
        the bar is up and names that message's author, else why not (the bar may need clearing).
        Runs with the text already in the box: Escape cancels a reply, and send() needs Escape
        to close the emoji and mention popups, so typing has to come first."""
        click = getattr(self.b, "right_click", None)
        if click is None:
            return "this backend can't open a message's menu"
        # the chat renders a moment after the composer when the DM was only just opened
        self._wait(lambda: message_item(self.root(), mid) is not None, 2.0, 0.25)
        root = self.root()
        li = message_item(root, mid)
        if li is None:
            return "that message isn't in this chat"
        msg = next((m for m in parse_messages(root, self.me) if m["id"] == mid), None)
        for _ in range(4):                  # live: the first jump lands short, row heights are estimates
            if self._in_view(root, li):
                break
            li.scroll_into_view()
            self.b.sleep(0.4)
            root = self.root()
            li = message_item(root, mid)
            if li is None:
                return "that message isn't in this chat"
        else:
            return "couldn't bring that message into view"
        h = self.hwnd()
        self.b.activate(h)
        self.b.sleep(0.2)
        node = li.by_aid(f"message-content-{mid}")
        r = node.rect() if node is not None else None
        # inside the message's text; the left edge of a bare list item is its avatar, whose
        # right click is the user menu, so without text aim at the middle of the row
        if r:
            x, y = r[0] + 8, (r[1] + r[3]) // 2
        else:
            lr = li.rect()
            if not lr:
                return "that message has no place on screen"
            x, y = (lr[0] + lr[2]) // 2, (lr[1] + lr[3]) // 2
        click(h, x, y)
        if not self._wait(lambda: reply_menu_item(self.root()) is not None, 2.5, 0.2):
            self._close_menu()
            return "the message's menu has no Reply"
        root = self.root()
        dev = root.find(lambda n: n.aid.startswith("message-devmode-copy-id-"))
        if dev is not None and not dev.aid.endswith(f"-{mid}"):
            self._close_menu()
            return "the menu opened on a different message"
        if not self._press(reply_menu_item(root), lambda: reply_bar(self.root()) is not None, 2.0):
            self._close_menu()
            return "Reply didn't open the reply bar"
        bar = reply_bar(self.root())
        who = (bar.name or "")[len("Replying to "):].strip() if bar is not None else ""
        if who and msg is not None and norm(who) != norm(msg.get("name") or ""):
            return "the reply bar names someone else"
        return ""

    def _reply_failed(self, display: str, why: str) -> bool:
        """A reply couldn't be set up: note it and leave no bar behind, so what's in the box goes
        out as a normal message. False when a bar is stuck: then nothing may be sent at all."""
        self.last_reply["why"] = why
        log.warning("reply in %s falls back to a normal message: %s", display, why)
        return self._drop_stale_reply()

    def _note_reply(self, m: dict) -> None:
        """Compare what went out with what was asked for. Only ever logs: it was sent either way."""
        lr = self.last_reply
        if not lr.get("opened"):
            return
        ref = m.get("reply_to")
        lr["verified"] = ref == lr["wanted"] or ref == ""
        if not lr["verified"]:
            lr["why"] = "the sent message isn't a reply" if ref is None else "the sent message replies to another one"
            log.warning("reply check failed: %s", lr["why"])

    def send(self, friend: str, text: str, verify_s: float = 8.0, reply_to: str | None = None) -> bool:
        """Type `text` into the friend's DM and send it, as a reply to message id `reply_to` if
        given. A reply that can't be set up goes out as a normal message (`last_reply["why"]`);
        a bar that won't clear stops the send, so a message never lands as a stray reply."""
        self.last_error = ""
        self.last_send_status = "failed"
        self.last_reply = {"wanted": str(reply_to or ""), "opened": False, "verified": False, "why": ""}
        text = prepare_text(text)
        if not text:
            self.last_error = "empty message"
            return False
        if len(text) > MAX_LEN:
            self.last_error = f"message longer than {MAX_LEN} characters"
            return False
        if text.startswith("/"):
            self.last_error = "messages starting with '/' would trigger a slash command"
            return False
        display = self.ready_dm(friend)
        if display is None:
            self.last_error = self.last_error or f"couldn't open DM with {friend!r}"
            return False
        if not self._drop_stale_reply():
            return False
        try:
            return self._type_and_send(display, text, verify_s, str(reply_to or ""))
        finally:
            if self.last_reply.get("opened") and self.last_send_status == "failed":
                try:
                    if not self.clear_reply():
                        log.warning("a reply bar stayed up in %s after a failed send", display)
                except NotReady:
                    pass

    def _type_and_send(self, display: str, text: str, verify_s: float, reply_to: str) -> bool:
        before = {m["id"] for m in parse_messages(self.root(), self.me)}
        if not self.type_text(display, text):
            self.clear_compose(display)
            return False
        h = self.hwnd()
        if re.search(r"[:@#]", text):
            self.b.post_key(h, winapi.VK_ESCAPE)        # close emoji/mention autocomplete
            self.b.sleep(0.2)
        if reply_to:                                    # after that Escape, which cancels a reply
            why = self._open_reply(display, reply_to)
            self.last_reply["opened"] = not why
            if why and not self._reply_failed(display, why):
                self.clear_compose(display)
                return False
        ed = self._compose(display)
        if ed is None or self.current_dm() != display:
            self.last_error = "lost the DM before sending"
            self.clear_compose(display)
            return False
        if reply_to and not texts_match(text, clean_compose_value(ed.value())):
            self.last_error = "the message box lost the text while opening the reply"
            self.clear_compose(display)
            return False
        if not ed.has_focus() and self.focus_compose(display) is None:
            self.last_error = "compose box lost focus before sending"
            self.clear_compose(display)
            return False
        self.b.post_key(h, winapi.VK_RETURN)

        def sent() -> bool:
            root = self.root()
            ed2 = compose_box(root)
            if ed2 is not None and clean_compose_value(ed2.value()):
                return False
            for m in reversed(parse_messages(root, self.me)):
                if m["id"] not in before and m["author"] == "me" and message_matches(text, m):
                    self._note_reply(m)
                    return True
            return False

        if self._wait(sent, verify_s, step=0.4):
            self.last_send_status = "confirmed"
            return True
        ed = self._compose(display)
        if ed is not None and clean_compose_value(ed.value()):
            self.clear_compose(display)
            self.last_error = "Enter didn't send; draft cleared"
            self.last_send_status = "failed"
            return False
        # the box is empty, so Enter sent it; the chat may just be scrolled up - look again
        self._scroll_chat_to_bottom()
        if self._wait(sent, verify_s, step=0.5):
            self.last_send_status = "confirmed"
            return True
        # never report a message that went out as failed (callers would retry -> duplicates)
        self.last_send_status = "unconfirmed"
        self.last_error = "message left the box but wasn't seen in the chat"
        log.warning("send to %s UNCONFIRMED: %s", display, self.last_error)
        return True

    # ---- incoming media -> url / local pixels
    def apply_media_cache(self, msgs: list[dict]) -> None:
        import os
        for m in msgs:
            for i, a in enumerate(m.get("attachments") or []):
                key = f"{m.get('id')}:{i}"
                if key not in self._media_cache and self.media_dir and a.get("kind") in MEDIA_KINDS:
                    p = os.path.join(str(self.media_dir), f"{m.get('id')}_{i}.png")
                    if os.path.isfile(p):                    # cropped in an earlier session
                        self._media_cache[key] = {"path": p}
                c = self._media_cache.get(key)
                if c:
                    for k in ("url", "path"):
                        if c.get(k) and not a.get(k):
                            a[k] = c[k]

    def resolve_media(self, msgs: list[dict], include_me: bool = False, max_items: int = 3,
                      budget_s: float = 10.0, ids: set[str] | None = None) -> int:
        """Give the newest friend media (image/GIF/video/sticker without a URL) something the
        persona can look at, in place on `msgs` (the open DM's parsed messages):
          1. the original URL from Discord's media viewer (click the image, read the
             'Open in Browser' link's href via UIA Value, Escape) -> attachments[i]["url"]
          2. else the pixels: PrintWindow of the hidden window (repaint + 1 px nudge against
             stale frames) cropped to the element's bounding rectangle ->
             media_dir/<msgid>_<i>.png -> attachments[i]["path"]
        Bounded (max_items, budget_s); results AND failures are cached per message id, so
        polls never retry. Returns the number of items resolved now."""
        self.apply_media_cache(msgs)
        targets = media_targets(msgs, include_me=include_me, ids=ids)
        if not targets:
            return 0
        now = getattr(self.b, "now", time.monotonic)
        end = now() + budget_s
        done = tried = 0
        dumps: list[str] = []
        for m in reversed(targets):                      # oldest of the selection first
            mid = str(m.get("id") or "")
            root = self.root()
            li = root.find(lambda n: n.role == "listitem" and n.aid.endswith(f"-{mid}")
                           and n.aid.startswith("chat-messages-"))
            if li is None:
                continue
            live = message_media(li, mid, _content_text(li.by_aid(f"message-content-{mid}")), keep_nodes=True)
            dumps.append(f"--- message {mid}\n{debug_tree(li, 80)}")
            for i, a in enumerate(m.get("attachments") or []):
                key = f"{mid}:{i}"
                if a.get("kind") not in MEDIA_KINDS or a.get("url") or a.get("path") or key in self._media_cache:
                    continue
                if tried >= max_items or now() >= end:
                    break
                tried += 1
                node = live[i].get("_node") if i < len(live) else None
                res: dict = {}
                if node is not None:
                    if a.get("kind") != "sticker":
                        res["url"] = self._viewer_url(node, dumps)
                    if not res.get("url") and now() < end:
                        res["path"] = self._crop_media(node, mid, i)
                self._media_cache[key] = res
                for k, v in res.items():
                    if v:
                        a[k] = v
                if res.get("url") or res.get("path"):
                    done += 1
        self.last_media_debug = "\n".join(dumps)
        return done

    def _viewer_url(self, node: Node, dumps: list[str] | None = None) -> str | None:
        """Open the media viewer for `node`, read the original link, close it again."""
        target, hops = node, 0
        while target is not None and target.role != "button" and hops < 3:
            target, hops = target.parent, hops + 1
        target = target if target is not None and target.role == "button" else node
        node.scroll_into_view()
        url = None
        try:
            if self._press(target, lambda: media_viewer(self.root()) is not None, 2.5):
                v = media_viewer(self.root())
                url = viewer_url(v)
                if url is None:                          # the link may render a moment later
                    self.b.sleep(0.5)
                    v = media_viewer(self.root())
                    url = viewer_url(v)
                if dumps is not None:
                    dumps.append(f"--- viewer (url={url})\n{debug_tree(v, 150)}")
        finally:
            self._close_viewer()
        return url

    def _close_viewer(self) -> None:
        try:
            h = self.hwnd()
            for _ in range(3):
                if media_viewer(self.root()) is None:
                    return
                self.b.activate(h)
                self.b.post_key(h, winapi.VK_ESCAPE)
                self._wait(lambda: media_viewer(self.root()) is None, 1.0)
        except NotReady:
            pass

    def _crop_media(self, node: Node, mid: str, i: int) -> str | None:
        cap = getattr(self.b, "capture", None)
        if cap is None or self.media_dir is None:
            return None
        node.scroll_into_view()
        self.b.sleep(0.3)
        shot = cap(self.hwnd())
        if not shot:
            return None
        img, (wl, wt) = shot
        r = node.rect()
        if not r:
            return None
        box = (max(0, r[0] - wl), max(0, r[1] - wt), min(img.width, r[2] - wl), min(img.height, r[3] - wt))
        if box[2] - box[0] < 12 or box[3] - box[1] < 12:
            return None
        crop = img.crop(box)
        if not _crop_ok(crop):
            return None
        import os
        os.makedirs(self.media_dir, exist_ok=True)
        out = os.path.join(str(self.media_dir), f"{mid}_{i}.png")
        crop.save(out)
        return out

    # ---- images
    def _discard_uploads(self, display: str | None = None) -> None:
        """Remove every pending (unsent) attachment so no later message carries it."""
        for _ in range(6):
            btns = pending_uploads(self.root())
            if not btns:
                return
            btn = btns[0]
            if btn.role == "button":
                self._press(btn, lambda n=len(btns): len(pending_uploads(self.root())) < n, 1.5)
            else:
                break
        if pending_uploads(self.root()):
            log.warning("couldn't remove a pending Discord attachment")

    def send_image(self, friend: str, path: str, caption: str = "", verify_s: float = 30.0) -> bool:
        """Send an image file to `friend`'s DM: open the DM (same safety as send()), focus the
        composer, attach the file - posted Ctrl+V of the image on the clipboard (the user's
        clipboard is restored), falling back to '+' -> "Upload a File" -> native file dialog -
        optionally type a caption, Enter, and verify a new own message with an attachment.
        Any attachment left pending on failure is removed again (never sent later)."""
        import os
        self.last_error = ""
        self.last_debug = ""
        self.last_send_status = "failed"
        p = os.path.abspath(path or "")
        if not os.path.isfile(p):
            self.last_error = f"image not found: {path!r}"
            return False
        if os.path.splitext(p)[1].lower() not in IMAGE_EXTS:
            self.last_error = f"not an image file: {os.path.basename(p)!r}"
            return False
        if os.path.getsize(p) > MAX_UPLOAD_BYTES:
            self.last_error = "image larger than Discord's 10 MB upload limit"
            return False
        caption = prepare_text(caption or "")
        if caption.startswith("/"):
            self.last_error = "captions starting with '/' would trigger a slash command"
            return False
        if len(caption) > MAX_LEN:
            self.last_error = f"caption longer than {MAX_LEN} characters"
            return False
        display = self.ready_dm(friend)
        if display is None:
            self.last_error = self.last_error or f"couldn't open DM with {friend!r}"
            return False
        if not self._drop_stale_reply():
            return False
        h = self.hwnd()
        before = {m["id"] for m in parse_messages(self.root(), self.me)}
        self._discard_uploads()
        if self.clear_compose(display) is False:
            self.last_error = self.last_error or "couldn't clear an existing draft"
            return False
        attached = lambda: len(pending_uploads(self.root())) > 0      # noqa: E731
        sent_ok = False
        try:
            method = ""
            if self.focus_compose(display) is not None and self.current_dm() == display:
                paste = getattr(self.b, "paste_image", None)
                if paste is not None and paste(h, p, attached):
                    method = "paste"
            if not method:
                if self._attach_via_dialog(p, attached):
                    method = "dialog"
            if not method:
                self.last_error = self.last_error or "couldn't attach the image (paste and upload dialog both failed)"
                self.last_debug = debug_tree(self.root().find(lambda n: n.has_cls("channelTextArea")), 200)
                return False
            n = len(pending_uploads(self.root()))
            if n != 1:
                self.last_error = f"expected 1 pending attachment, found {n}"
                return False
            if self.current_dm() != display or self._compose(display) is None:
                self.last_error = "lost the DM before sending the image"
                return False
            if caption:
                if not self.type_text(display, caption):
                    return False
                if re.search(r"[:@#]", caption):
                    self.b.post_key(h, winapi.VK_ESCAPE)        # close emoji/mention autocomplete
                    self.b.sleep(0.2)
            ed = self._compose(display)
            if ed is None or (not ed.has_focus() and self.focus_compose(display) is None):
                self.last_error = "compose box lost focus before sending the image"
                return False
            self.b.post_key(h, winapi.VK_RETURN)
            mb = os.path.getsize(p) / (1024 * 1024)
            status = self._verify_upload(before, os.path.basename(p), window_s=min(30.0, 8.0 + mb))
            self.last_send_status = status
            if status == "failed":
                self.last_error = "image still pending in the message box after Enter (not sent; removed)"
                return False
            sent_ok = True                               # it left the composer: never report False now
            if status == "confirmed":
                log.info("sent image %s to %s via %s", os.path.basename(p), display, method)
            else:
                self.last_error = "image left the message box but the new message wasn't seen in the chat"
                log.warning("sent image %s to %s via %s - UNCONFIRMED (%s)", os.path.basename(p), display,
                            method, self.last_error)
            return True
        finally:
            if not sent_ok:
                cancel = getattr(self.b, "cancel_file_dialog", None)
                if cancel is not None:
                    cancel(h)
                self._discard_uploads()
                try:
                    self.clear_compose(display)
                except NotReady:
                    pass

    def _scroll_chat_to_bottom(self) -> None:
        """New messages render only near the viewport (virtualized list); the chat may sit
        scrolled up (e.g. after cropping an older image): 'Jump to present', else 100 %."""
        root = self.root()
        jump = root.find(lambda n: n.role in ("button", "link") and (n.name or "").strip().lower()
                         .startswith(("jump to present", "jump to bottom")))
        if jump is not None and jump.invoke():
            self.b.sleep(0.3)
            return
        node = chat_scroller(root)
        info = node.scroll_info() if node is not None else None
        if info is not None and info[0] < 99.5:
            node.set_scroll(100.0)
            self.b.sleep(0.3)

    def _verify_upload(self, before: set, filename: str, window_s: float) -> str:
        """After Enter on a message with an attachment:
          confirmed   - a new own message is in the chat
          failed      - the attachment is still pending in the composer (Enter didn't send)
          unconfirmed - it left the composer but no new message was seen in the window
        An 'uploading' item for the file keeps the wait going up to 30 s."""
        now = getattr(self.b, "now", time.monotonic)
        start = now()
        end = start + window_s
        last_scroll = -10.0
        while True:
            if now() - last_scroll >= 3.0:
                try:
                    self._scroll_chat_to_bottom()
                except NotReady:
                    pass
                last_scroll = now()
            try:
                root = self.root()
            except NotReady:
                root = None
            if root is not None:
                pending = bool(pending_uploads(root))
                if not pending and any(m["id"] not in before and m["author"] == "me"
                                       for m in parse_messages(root, self.me)):
                    return "confirmed"
                if not pending and _uploading(root, filename):
                    end = max(end, min(start + 30.0, now() + 3.0))
            if now() >= end:
                break
            self.b.sleep(0.5)
        try:
            return "failed" if pending_uploads(self.root()) else "unconfirmed"
        except NotReady:
            return "unconfirmed"

    def _attach_via_dialog(self, path: str, attached) -> bool:
        """'+' -> "Upload a File" (menu, or the + opens the dialog directly) -> native file
        dialog on the hidden desktop, filled and confirmed with window messages."""
        dialog = getattr(self.b, "file_dialog", None)
        if dialog is None:
            return False
        if self.root().find(lambda n: n.role == "menu") is not None:
            self.b.post_key(self.hwnd(), winapi.VK_ESCAPE)     # a leftover menu would eat the '+' click
            self.b.sleep(0.2)
        btn = attach_button(self.root())
        if btn is None:
            self.last_error = "no '+' (Upload a File) button in the composer"
            return False
        h = self.hwnd()
        if not self._press(btn, lambda: upload_menu_item(self.root()) is not None, 2.0):
            # some versions open the file dialog straight from '+'
            if dialog(h, path, 3.0):
                return self._wait(attached, 8.0)
            self.last_error = "'+' opened neither the upload menu nor a file dialog"
            return False
        item = upload_menu_item(self.root())
        self.b.activate(h)
        if not item.invoke():
            r = item.rect()
            if not r:
                self.last_error = "couldn't invoke 'Upload a File'"
                return False
            self.b.click(h, (r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
        if not dialog(h, path):
            self.last_error = "the upload file dialog didn't open / didn't accept the file"
            return False
        return self._wait(attached, 8.0)

    # ---- GIF picker
    def favorite_gifs(self, start_pct: float = 0.0, budget_s: float | None = None) -> list[dict]:
        """Open the composer's GIF picker -> Favorites, read the entries from `start_pct`
        down (scrolling the virtualized grid) for at most `budget_s` seconds, close the
        picker. `self.fav_resume` = scroll % to continue from, or None when the end was
        reached (callers loop in chunks so the worker can poll in between). Entries:
        {slug, title, url, pct}. Only UIA Invoke/Scroll and a posted Escape on the hidden
        window. Needs an open DM for the composer: if none is open, a 1:1 DM WITHOUT unread
        messages is opened (so nothing new gets marked read) and the client goes back to
        Friends afterwards. Returns [] + last_error on failure."""
        self.last_error = ""
        self.fav_resume = None
        root = self.root()
        if self.me is None:
            self.last_error = "not logged in"
            return []
        was_dm = self.current_dm()
        opened = False
        if compose_box(root) is None or was_dm is None:
            cands = [e for e in dm_entries(root) if not e.group and not e.unread]
            if not cands:
                self.last_error = "no 1:1 DM without unread messages to open the GIF picker in"
                return []
            e = cands[0]
            if not (e.link.invoke() and self._wait(lambda: self.current_dm() == e.display, 4.0)):
                self.last_error = f"couldn't open a DM ({e.display!r}) for the GIF picker"
                return []
            opened = True
            self._wait(lambda: compose_box(self.root()) is not None, 3.0)
        try:
            return self._read_favorites(start_pct, budget_s)
        finally:
            self._close_picker()
            if opened and was_dm is None:
                try:
                    self.go_home()
                except NotReady:
                    pass

    def _invoke_up(self, node: Node | None, cond, timeout: float = 2.5, hops: int = 3) -> bool:
        """Invoke `node`, else an inner button, else its ancestors, until cond() holds."""
        if node is None:
            return False
        tries = [node] + [n for n in node.walk() if n is not node and n.role == "button"][:2]
        up = node.parent
        while up is not None and hops > 0:
            tries.append(up)
            up, hops = up.parent, hops - 1
        for n in tries:
            if n.invoke() and self._wait(cond, timeout):
                return True
        return False

    def _press(self, node: Node | None, cond, timeout: float = 3.0) -> bool:
        """Activate the window (hidden desktop) and Invoke `node`; if that has no effect,
        post a click in its rect. Discord's popouts (expression picker) ignore / instantly
        close on clicks while the window isn't active - verified live: a bare UIA Invoke
        on "Add Emoji" changed nothing."""
        if node is None:
            return False
        h = self.hwnd()
        self.b.activate(h)
        self.b.sleep(0.2)
        if node.invoke() and self._wait(cond, timeout):
            return True
        r = node.rect()
        if r:
            self.b.activate(h)
            self.b.click(h, (r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
            return self._wait(cond, timeout)
        return False

    def _open_gif_picker(self) -> bool:
        has_gifs = lambda: gif_picker(self.root()) is not None      # noqa: E731
        root = self.root()
        if gif_picker(root) is not None:
            return True
        if expression_picker(root) is None:
            btn = gif_button(root)
            if btn is not None and self._press(
                    btn, lambda: gif_picker(self.root()) is not None or expression_picker(self.root()) is not None):
                pass
            else:
                ebtn = emoji_button(self.root())
                if ebtn is None:
                    row = composer_buttons(self.root())
                    labels = [n.name for n in (row.walk() if row else []) if n.role == "button" and n.name]
                    self.last_error = f"no GIF / emoji picker button in the composer (buttons: {labels})"
                    self.last_debug = debug_tree(row or self.root(), 120)
                    return False
                if not self._press(ebtn, lambda: expression_picker(self.root()) is not None):
                    self.last_error = f"expression picker didn't open (activate + Invoke/click on {ebtn.name!r})"
                    self.last_debug = debug_tree(self.root(), 4000)
                    return False
        if has_gifs():
            return True
        tab = gif_tab(self.root())
        if tab is None or not self._invoke_up(tab, has_gifs, 3.0):
            self.last_error = ("expression picker has no GIFs tab" if tab is None
                               else "GIFs tab of the expression picker couldn't be invoked")
            self.last_debug = debug_tree(expression_picker(self.root()), 200)
            return False
        return True

    def _open_favorites(self, timeout: float = 10.0) -> bool:
        """Picker open on GIFs -> Favorites, whatever state it reopens in (state machine on
        `gif_view_state`): loading -> wait; categories -> invoke the Favorites tile; other
        (Trending / a category / search results) -> Back; favorites -> done. Live failure
        before this: the panel renders in stages (search box first, tiles ~0.5 s later) and
        the tile lookup ran on the half-rendered panel."""
        self.last_debug = ""
        if not self._open_gif_picker():
            return False
        now = getattr(self.b, "now", time.monotonic)
        end = now() + timeout
        tried_tile = tried_back = 0
        state = "closed"
        while now() < end:
            picker = gif_picker(self.root())
            state = gif_view_state(picker)
            if state == "favorites":
                self.b.sleep(0.5)                             # let the grid render
                return True
            if state == "closed":
                if not self._open_gif_picker():
                    return False
                continue
            if state == "categories" and tried_tile < 3:
                tried_tile += 1
                tile = favorites_tile(picker)
                if self._invoke_up(tile, lambda: gif_view_state(gif_picker(self.root())) == "favorites", 2.5, hops=4):
                    continue
            elif state == "other" and tried_back < 3:
                tried_back += 1
                self._invoke_up(_back_button(picker),
                                lambda: gif_view_state(gif_picker(self.root())) in ("categories", "favorites"), 2.5)
                continue
            self.b.sleep(0.3)                                 # loading / retry
        self.last_error = {"categories": "GIF picker: invoking the 'Favorites' category had no effect",
                           "other": "GIF picker: stuck in another view (Back had no effect)",
                           "loading": "GIF picker: the GIF panel never finished rendering"}.get(
            state, f"GIF picker: unexpected state {state!r}")
        self.last_debug = debug_tree(gif_picker(self.root()), 300)
        return False

    def _picker_now(self, prev: Node | None) -> Node | None:
        """Fresh GIF panel: re-snapshot just its subtree when possible (live: ~5x cheaper
        than the whole window), else from a full snapshot."""
        if prev is not None:
            p = prev.resnapshot()
            if p is not None and p.aid == prev.aid and (p.children or not prev.children):
                return p
        return gif_picker(self.root())

    def _scan_favorites(self, stop=None, start_pct: float | None = None, budget_s: float | None = None,
                        max_steps: int = 5000) -> tuple[list[dict], int, dict | None, float | None]:
        """Walk the virtualized Favorites grid downwards. Live the grid holds thousands of
        favorites (viewport ~0.1 % of the content) and ScrollPattern's LargeIncrement moves
        less than a viewport, so it jumps ~0.8 viewport per step with SetScrollPercent and
        records each item's scroll % (`pct`) for later direct jumps. Fallback when the
        scroller has no percentages: LargeIncrement / ScrollIntoView of the last item.
        `stop(item)` -> True ends the scan on that item (its `node` is current, invokable).
        Returns (entries seen, max unnamed items, stopping item, resume % or None when the
        end was reached)."""
        now = getattr(self.b, "now", time.monotonic)
        t_end = now() + budget_s if budget_s else None
        found: dict[str, dict] = {}
        blind_max, idle, stuck = 0, 0, 0
        picker = gif_picker(self.root())
        if picker is None:
            return [], 0, None, None

        def scroller_of(p: Node) -> Node | None:
            return p.find(lambda n: n.has_cls("scroller")) or p.find(lambda n: n.role == "list")
        sc = scroller_of(picker)
        info0 = sc.scroll_info() if (start_pct is not None and sc is not None) else None
        if info0 is not None and abs(info0[0] - start_pct) > 1e-3:
            sc.set_scroll(start_pct)
            self.b.sleep(0.3)
        last_pct = -1.0
        for _ in range(max_steps):
            picker = self._picker_now(picker)
            if picker is None:
                break
            sc = scroller_of(picker)
            info = sc.scroll_info() if sc is not None else None
            pct = info[0] if info else 0.0
            items, blind = _picker_gifs(picker)
            blind_max = max(blind_max, blind)
            new = 0
            for it in items:
                k = (it["url"] or it["slug"]).rstrip("/").lower()
                if k not in found:
                    it["pct"] = round(pct, 4)
                    found[k] = it
                    new += 1
                if stop is not None and stop(it):
                    return list(found.values()), blind_max, it, pct
            if info is not None:
                view = info[1] if info[1] > 0 else 1.0
                if pct >= 99.95:
                    return list(found.values()), blind_max, None, None
                stuck = stuck + 1 if abs(pct - last_pct) < 1e-6 else 0
                if stuck >= 3:                                   # can't move further: treat as the end
                    return list(found.values()), blind_max, None, None
                last_pct = pct
                if t_end is not None and now() >= t_end:
                    return list(found.values()), blind_max, None, pct
                target = min(100.0, pct + self._fav_step(sc, items, view))
                self._scroll_to(sc, pct, target, view)
                self.b.sleep(0.12)
                continue
            # no percentages: page with LargeIncrement until nothing new shows up
            idle = idle + 1 if new == 0 else 0
            if idle >= 3:
                break
            moved = sc.scroll_down() if sc is not None else False
            if not moved and items:
                moved = bool(items[-1]["node"].scroll_into_view())
            if not moved and new == 0:
                break
            if t_end is not None and now() >= t_end:
                return list(found.values()), blind_max, None, None
            self.b.sleep(0.3)
        return list(found.values()), blind_max, None, None

    @staticmethod
    def _fav_step(sc: Node, items: list[dict], view: float) -> float:
        """Scroll step in %: put the lowest rendered item's top at the viewport top (the grid
        renders some overscan below the viewport, so this never skips an item), clamped to
        0.8 .. 3 viewports. Without geometry: 0.8 viewport."""
        base = max(view * 0.8, 0.01)
        r = sc.rect()
        if not r or r[3] <= r[1]:
            return base
        tops = [it["node"].rect() for it in items]
        tops = [t[1] for t in tops if t]
        if not tops:
            return base
        px = max(tops) - r[1]
        step = px / float(r[3] - r[1]) * view
        return max(base, min(step, view * 3.0))

    def _scroll_to(self, sc: Node, pct: float, target: float, view: float) -> None:
        """Live, UIA SetScrollPercent on the GIF grid takes ~2 s per call (measured: steps
        exactly 2.0 s apart, no stall for other UIA clients). Once a call is measured slow,
        switch to a posted mouse wheel over the grid (returns at once); if a wheel doesn't
        move the grid, go back to SetScrollPercent."""
        now = getattr(self.b, "now", time.monotonic)
        wheel = getattr(self.b, "wheel", None)
        r = sc.rect()
        if self._wheel_scroll and wheel is not None and r:
            h = self.hwnd()
            px = (target - pct) / max(view, 1e-6) * (r[3] - r[1])
            wheel(h, (r[0] + r[2]) // 2, (r[1] + r[3]) // 2, -int(round(px / 100.0 * 120)))
            self.b.sleep(0.15)
            info = sc.scroll_info()
            if info is not None and info[0] > pct + 1e-6:
                return
            self._wheel_scroll = False                 # wheel had no effect here
            log.info("GIF grid: posted wheel didn't scroll; back to SetScrollPercent")
        t0 = now()
        if not sc.set_scroll(target):
            sc.scroll_down()
        if wheel is not None and now() - t0 > 1.0 and not self._wheel_scroll and not self._wheel_tried:
            self._wheel_scroll = self._wheel_tried = True
            log.info("GIF grid: SetScrollPercent took %.1f s; switching to posted wheel", now() - t0)

    def _read_favorites(self, start_pct: float, budget_s: float | None) -> list[dict]:
        self.fav_resume = None
        if not self._open_favorites():
            return []
        # always position explicitly (also 0): the picker can reopen scrolled where it was left
        items, blind_max, _, resume = self._scan_favorites(start_pct=max(0.0, start_pct or 0.0), budget_s=budget_s)
        self.fav_resume = resume
        out = [{"slug": it["slug"], "title": it["title"], "url": it["url"], "pct": it.get("pct", 0.0)}
               for it in items]
        if not out and resume is None:
            self.last_error = (f"GIF Favorites showed {blind_max} unnamed items" if blind_max
                               else "GIF Favorites view has no entries (none favorited?)")
            self.last_debug = debug_tree(gif_picker(self.root()), 400)
        return out

    def send_favorite_gif(self, friend: str, slug: str, verify_s: float = 10.0, hint_pct: float | None = None,
                          scan_budget_s: float = 150.0) -> bool:
        """Send one of the account's favorite GIFs to `friend` by clicking it in the picker
        (Discord sends a GIF immediately when it's picked). Same DM safety as send():
        only a 1:1 DM that verifiably is the friend's; compose box must belong to it.
        `hint_pct` (the scroll % recorded by favorite_gifs) jumps straight to it; else the
        grid is walked from the top (slow with thousands of favorites). Exact slug/title
        match, else best fuzzy match >= 0.8. True only when a new own message appears."""
        self.last_error = ""
        self.last_send_status = "failed"
        slug = (slug or "").strip()
        if not slug:
            self.last_error = "empty GIF slug"
            return False
        display = self.ready_dm(friend)
        if display is None:
            self.last_error = self.last_error or f"couldn't open DM with {friend!r}"
            return False
        if not self._drop_stale_reply():
            return False
        before = {m["id"] for m in parse_messages(self.root(), self.me)}
        try:
            if not self._open_favorites():
                return False
            want = slug.lower()

            def exact(it) -> bool:
                return it["slug"].lower() == want or it["title"].lower() == want
            hit = None
            if hint_pct is not None:
                # a few viewports above the recorded position, then a short walk down
                _, _, hit, _ = self._scan_favorites(stop=exact, start_pct=max(0.0, hint_pct - 0.5), budget_s=12.0)
                if hit is None:
                    self._close_picker()
                    if not self._open_favorites():
                        return False
            items: list[dict] = []
            if hit is None:
                items, _, hit, _ = self._scan_favorites(stop=exact, budget_s=scan_budget_s)
            if hit is None:
                best, score = None, 0.0
                for it in items:
                    s = max(difflib.SequenceMatcher(None, norm(slug), norm(c)).ratio()
                            for c in (it["slug"], it["title"]))
                    if s > score:
                        best, score = it, s
                if best is None or score < 0.8:
                    self.last_error = f"no favorite GIF matching {slug!r} ({len(items)} favorites)"
                    return False
                # reopen at the top and walk to the fuzzy match (nodes from old pages are stale)
                self._close_picker()
                if not self._open_favorites():
                    return False
                target = best["slug"]
                _, _, hit, _ = self._scan_favorites(stop=lambda it: it["slug"] == target,
                                                    start_pct=max(0.0, best.get("pct", 0.0) - 0.5),
                                                    budget_s=scan_budget_s)
                if hit is None:
                    self.last_error = f"favorite GIF {target!r} disappeared from the picker"
                    return False
            if self.current_dm() != display or self._compose(display) is None:
                self.last_error = "lost the DM before picking the GIF"
                return False

            def seen() -> bool:
                return any(m["id"] not in before and m["author"] == "me"
                           for m in parse_messages(self.root(), self.me))

            def picker_closed() -> bool:                 # Discord closes the picker when a GIF is sent
                return gif_picker(self.root()) is None

            def confirm(timeout: float) -> bool:
                end = getattr(self.b, "now", time.monotonic)() + timeout
                while True:
                    self._scroll_chat_to_bottom()
                    if self._wait(seen, 3.0, step=0.4):
                        return True
                    if getattr(self.b, "now", time.monotonic)() >= end:
                        return False
            h = self.hwnd()
            self.b.activate(h)
            self.b.sleep(0.2)
            node = hit["node"]
            node.invoke()
            if self._wait(lambda: seen() or picker_closed(), verify_s, step=0.4):
                return self._gif_sent(confirm(verify_s), hit["slug"], display)
            # nothing happened (picker still open, no message): retry once with a posted click,
            # only if the item is still there - the first attempt didn't send
            picker = gif_picker(self.root())
            again = None
            if picker is not None:
                again = next((it for it in _picker_gifs(picker)[0] if it["slug"] == hit["slug"]), None)
            r = again["node"].rect() if again else None
            if r and not seen():
                self.b.activate(h)
                self.b.click(h, (r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
                if self._wait(lambda: seen() or picker_closed(), verify_s, step=0.4):
                    return self._gif_sent(confirm(verify_s), hit["slug"], display)
            self.last_error = f"picked favorite GIF {hit['slug']!r} but nothing was sent (picker still open)"
            return False
        finally:
            self._close_picker()

    def _gif_sent(self, confirmed: bool, slug: str, display: str) -> bool:
        """The pick went out (message seen, or the picker closed as it does on send): True
        either way - 'unconfirmed' (logged) when the message itself wasn't seen."""
        self.last_send_status = "confirmed" if confirmed else "unconfirmed"
        if not confirmed:
            self.last_error = f"GIF {slug!r} picked (picker closed) but the new message wasn't seen in the chat"
            log.warning("favorite GIF %r to %s - UNCONFIRMED", slug, display)
        return True

    def _close_picker(self) -> None:
        def closed() -> bool:
            r = self.root()
            return gif_picker(r) is None and expression_picker(r) is None
        try:
            if closed():
                return
            h = self.hwnd()
            # live: Escape inside Favorites goes Back to the category grid first; a second closes
            for _ in range(3):
                self.b.activate(h)          # posted keys only reach the page when it's active (hidden desktop)
                self.b.post_key(h, winapi.VK_ESCAPE)
                if self._wait(closed, 1.0):
                    return
            r = self.root()
            btn = gif_button(r) or emoji_button(r)
            if btn is not None:
                btn.invoke()
                self._wait(closed, 1.5)
        except NotReady:
            pass

    # ---- util
    def _wait(self, cond, timeout: float, step: float = 0.25) -> bool:
        now = getattr(self.b, "now", time.monotonic)
        end = now() + timeout
        while True:
            try:
                if cond():
                    return True
            except NotReady:
                pass
            if now() >= end:
                return False
            self.b.sleep(step)
