"""Pure Discord name helpers shared by the bridge (quick switcher, title checks) and the send tools.
Kept here so bridge/ and tools/ don't import each other."""
from __future__ import annotations

import difflib
import re
import unicodedata

from ...tools.pc import _win
from .settings import channel_id_of  # noqa: F401

# A group DM is addressed as "group:<channel id>" wherever a DM takes a friend's name. Its name can
# change and need not be unique, so nothing is ever looked up by a group's name once it's chosen.
GROUP_KEY = "group:"


def group_key(channel_id: str) -> str:
    return f"{GROUP_KEY}{channel_id}"


def group_id(key: str | None) -> str:
    """The channel ID in a group's key, "" for anything else."""
    k = str(key or "").strip()
    return k[len(GROUP_KEY):] if k.startswith(GROUP_KEY) and k[len(GROUP_KEY):].isdigit() else ""


def is_group(key: str | None) -> bool:
    return bool(group_id(key))


def _gid(g) -> str:
    return str(g.get("id") if isinstance(g, dict) else getattr(g, "id", "") or "")


def _gname(g) -> str:
    return str(g.get("name") if isinstance(g, dict) else getattr(g, "name", "") or "")


def find_group(groups, key: str | None):
    """The settings entry for a group's key (or bare channel ID), None when it has none."""
    cid = group_id(key) or channel_id_of(key)
    return next((g for g in groups or [] if _gid(g) == cid), None) if cid else None


def _name_key(s: str) -> str:
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", str(s or "")).casefold()).strip()


def match_groups(groups, name: str) -> list:
    """Groups that `name` means, for "send it to the <name> group". By the exact name first, said
    with or without "the" and "group", then close spellings at 0.85 or better."""
    n = _name_key(name)
    if not n:
        return []
    bare = re.sub(r"^(?:the|our|my)\s+", "", n)
    bare = re.sub(r"\s+(?:group(?:\s+(?:chat|dm))?|gc)$", "", bare)
    hits = [g for g in groups or [] if _name_key(_gname(g)) in (n, bare)]
    if hits:
        return hits
    return [g for g in groups or [] if _gname(g)
            and difflib.SequenceMatcher(None, bare, _name_key(_gname(g))).ratio() >= 0.85]


def clean_recipient(r: str) -> str:
    return r.strip().lstrip("@#").strip()


def is_channel(recipient: str) -> bool:
    return recipient.strip().startswith("#")


def switcher_query(recipient: str) -> str:
    """Quick-switcher text. Discord's switcher searches users, channels and servers;
    a leading '@' restricts it to users (DMs) and '#' to text channels. Without the
    prefix a name with a space can match a server instead of the friend."""
    name = clean_recipient(recipient)
    return ("#" if is_channel(recipient) else "@") + name


_MARKER = re.compile(r"^\[(?:GIF|IMAGE|CARD): .+\]$")          # the persona's picture/GIF lines
_BARE_URL = re.compile(r"^https?://\S+$", re.I)                # Discord hides these and shows the embed


def apply_prefix(prefix: str | None, text: str) -> str:
    """`text` as it goes out to a DM with this prefix. Text only: a bare URL is a GIF or embed
    that the prefix would turn back into visible link text, and a marker isn't text at all.
    Safe to call twice: text that already starts with the prefix is left alone."""
    p, t = (prefix or "").strip(), (text or "").strip()
    if not p or not t or _MARKER.match(t) or _BARE_URL.match(t):
        return text
    if t == p or (t.startswith(p) and t[len(p):len(p) + 1].isspace()):
        return text
    return f"{p} {t}"


def strip_prefix(prefix: str | None, text: str) -> str:
    """`text` without the prefix, for reading sent messages back as the user's own words.
    Discord renders markdown, so a prefix like **this** reads back without its stars."""
    p, t = (prefix or "").strip(), str(text or "").strip()
    if not p:
        return text
    for cand in (p, re.sub(r"[*_~`|]", "", p).strip()):
        if cand and t.startswith(cand) and t[len(cand):len(cand) + 1].isspace():
            return t[len(cand):].strip()
    return text


def friend_prefix(friends, *names) -> str:
    """The prefix set for the friend these names or ids belong to, "" when there is none."""
    from .persona.friends import match_friend
    f = match_friend(friends or [], *names)
    return str(getattr(f, "prefix", "") or "") if f is not None else ""


def chat_prefix(friends, groups, name: str) -> str:
    """The prefix of a friend's DM or, for a group's key, of that group."""
    if not is_group(name):
        return friend_prefix(friends, name)
    g = find_group(groups, name)
    return str(getattr(g, "prefix", "") or "") if g is not None else ""


def title_matches(title: str, recipient: str) -> bool:
    """Fuzzy check that a Discord window title shows the recipient's DM/channel.
    Titles look like '@name - Discord', '#channel | Server - Discord',
    'Discord | @name' (varies by version). For a user recipient the title must be
    a DM ('@...'), so a server or channel with a similar name never counts."""
    r = _win.norm(clean_recipient(recipient))
    if not r or not title:
        return False
    t = re.sub(r"(?i)(\s*[-|–—]\s*discord(?: ptb| canary)?\s*$)|(^\s*discord\s*[-|–—]\s*)", "", title).strip()
    if not t or t.lower() == "discord":
        return False
    if not is_channel(recipient) and not t.startswith("@"):
        return False
    nt = _win.norm(t)
    if f" {r} " in f" {nt} ":                       # whole-word containment
        return True
    rc = r.replace(" ", "")
    for seg in re.split(r"\s+[|\-–—•]\s+", t):
        sn = _win.norm(seg)
        if not sn:
            continue
        if sn == r or sn.replace(" ", "") == rc:
            return True
        if len(rc) >= 4 and rc in sn.replace(" ", ""):
            return True
        if _win.fuzzy_score(r, sn) >= 0.9:
            return True
    return False
