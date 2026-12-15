"""Friend lookup against settings.modules.discord.friends (case-insensitive name / alias / user id)."""
from __future__ import annotations

import re
from typing import Any, Iterable

from ....personas.retrieve import norm_name


def clean_name(s: Any) -> str:
    s = str(s or "").replace(" ", " ").replace("\xa0", " ").strip().lstrip("@").strip()
    return re.sub(r"#\d{1,4}$", "", s).strip()


def friend_keys(f) -> set[str]:
    keys = {norm_name(f.name)}
    for a in getattr(f, "aliases", []) or []:
        if norm_name(a):
            keys.add(norm_name(a))
    if getattr(f, "user_id", ""):
        keys.add(str(f.user_id).strip())
    keys.discard("")
    return keys


def match_friend(friends: Iterable, *names_or_ids: Any):
    """First configured friend matching any of the given names/ids, else None."""
    wanted = {norm_name(n) for n in names_or_ids if n} | {str(n).strip() for n in names_or_ids if n}
    wanted.discard("")
    if not wanted:
        return None
    for f in friends:
        if friend_keys(f) & wanted:
            return f
    return None
