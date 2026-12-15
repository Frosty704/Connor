"""The exact prompts Connor and the Discord persona send, for a fixed install in a throwaway folder.

`golden_prompts.json` was written by running this file on the commit before profiles existed
(fed2ec6), so it is what "byte-identical to today" means. Don't regenerate it on newer code to
make a test pass: a difference here is a change in what the model is sent. A deliberate change
is edited into the golden file by hand (see test_byte_identical.py's list).

`golden_prompts_unfiltered.json` is the same install with modules.discord.persona_safety =
"unfiltered". test_byte_identical checks it is the safe file with exactly the unfiltered lines
swapped, so it can't drift from the safe one.

    core\\.venv\\Scripts\\python core\\tests\\personas\\prompt_snapshot.py <out.json> [unfiltered]

Nothing here touches the real data folder, and no model is called.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import sys
from pathlib import Path
from types import SimpleNamespace as NS

os.environ.setdefault("CONNOR_NO_BG_INDEX", "1")

GOLDEN = Path(__file__).parent / "golden_prompts.json"
GOLDEN_UNFILTERED = Path(__file__).parent / "golden_prompts_unfiltered.json"

PROFILE = """# Texting persona: Dana

## Voice & tone
- Casual and short, light teasing ("ur just mad").

## Mechanics
- Lowercase, no end punctuation.

## Do not invent
- Plans, schedules, whereabouts.

## Things I added by hand
- Never bring up the group trip.
"""

RAW_SETTINGS = {
    "general": {"user_name": "Dana", "persona": "Calm and a little wry.", "assistant_name": "Connor"},
    "llm": {"fast_model": "claude-haiku-5-5", "smart_model": "claude-haiku-5-5"},
    "modules": {"discord": {"persona_enabled": True, "persona_effort": "high", "persona_thinking": True,
                            "burst_wait_s": 0,
                            "friends": [
                                {"name": "tomfox", "user_id": "222", "auto_reply": True, "notes": "gaming buddy"},
                                {"name": "lulu", "auto_reply": False, "aliases": ["Lu"]}]}},
}

CONV = [("them", "yo you on tonight"), ("me", "ye"), ("me", "gimme like 10 min"),
        ("them", "did u see the patch notes"), ("me", "nah whats new"),
        ("them", "they nerfed the sniper again"), ("me", "not again"), ("me", "devs hate us fr"),
        ("them", "ranked later?"), ("me", "maybe idk"), ("them", "gg"), ("me", "gg wp")]

_TIMES = re.compile(r"\[\w{3} \d\d:\d\d\]")
_NOW = re.compile(r"Current time: .*")
_LOCAL = re.compile(r"- Local time: .*")


def _clean(text: str) -> str:
    """Times depend on the clock and the zone; everything else must match exactly."""
    return _LOCAL.sub("- Local time: T", _NOW.sub("Current time: T", _TIMES.sub("[T]", text)))


def _blocks(system: list[dict]) -> list[dict]:
    return [{**b, "text": _clean(b["text"])} for b in system]


def write_install(root: Path) -> None:
    """An install as it stood before profiles: the owner's files, settings without the new keys."""
    from connor import paths
    from connor.modules.discord.persona import analyze, store
    data = root / "data"
    (data / "persona" / "friends").mkdir(parents=True, exist_ok=True)
    paths.DATA = data
    (root / "settings.json").write_text(json.dumps(RAW_SETTINGS), encoding="utf-8")
    store.ensure_schema()
    rows = []
    for i, (who, text) in enumerate(CONV):
        rows.append(("chan1", "tomfox", who, text, 1_700_000_000.0 + i * 40, str(10**17 + i), "test"))
    store.insert_messages(rows)
    st = analyze.compute_stats(store.conversations())
    st["generated"] = 0
    store.stats_path().write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    store.write_generated(store.persona_dir() / "style_stats.md", "# Measured style habits\n\nx\n")
    store.write_generated(store.profile_path(), "generated first\n")
    store.write_user(store.profile_path(), PROFILE)            # hand-edited after the build
    store.write_generated(store.friend_notes_path("tomfox"), "Banter, very short.\n")


async def snapshot(root: Path, safety: str | None = None) -> dict:
    """What gets sent today for `root`'s install. Call `write_install(root)` first.
    safety: set modules.discord.persona_safety first ("unfiltered"); None = leave the install as is."""
    from connor.agent.prompts import build_system
    from connor.config import SettingsStore
    from connor.hub import Hub
    from connor.modules.discord.persona.service import PersonaService

    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    settings = SettingsStore(root / "settings.json")
    if safety is not None:
        settings.update({"modules": {"discord": {"persona_safety": safety}}})
    core = NS(hub=hub, settings=settings, services={}, http=None, port=0, token="t")
    hub.core = core
    calls: list[dict] = []

    class Messages:
        async def create(self, **kw):
            calls.append(kw)
            return NS(content=[NS(type="text", text=json.dumps({"messages": ["ok"], "confidence": 0.9}))],
                      usage=NS(input_tokens=1, output_tokens=1), stop_reason="end_turn")

    svc = PersonaService(core)
    svc.llm_client = NS(messages=Messages())
    svc._rng = random.Random(7)

    out: dict = {"connor": _blocks(build_system(settings.s, None, "Likes tea.", ["- Discord: be careful."]))}
    recent = [{"author": "them", "name": "tomfox", "text": "they nerfed the sniper again", "ts": 1_700_000_100.0,
               "id": "m1"},
              {"author": "me", "name": "Dana", "text": "not again", "ts": 1_700_000_140.0, "id": "m2"},
              {"author": "them", "name": "tomfox", "text": "ranked later?", "ts": 1_700_000_180.0, "id": "m3"}]
    for name in ("tomfox", "lulu"):
        calls.clear()
        friend = svc.find_friend(name)
        await svc.generate(friend, list(recent), recent[-1], "keep it short" if name == "lulu" else None)
        kw = calls[0]
        out["discord_" + name] = {"system": _blocks(kw["system"]), "user": _clean(str(kw["messages"][0]["content"])),
                                  "options": {k: v for k, v in kw.items() if k not in ("system", "messages")}}
    return out


def _isolate(root: Path) -> None:
    from connor import paths
    from connor.db import db
    db._conn = None
    db.path = root / "test.sqlite3"
    paths.DATA = root / "data"


async def _main(dest: Path, safety: str | None = None) -> None:
    import tempfile

    from connor.db import db
    with tempfile.TemporaryDirectory(prefix="connor-snap-") as d:
        root = Path(d)
        _isolate(root)
        write_install(root)
        snap = await snapshot(root, safety)
        if db._conn:
            db._conn.close()
            db._conn = None
    dest.write_text(json.dumps(snap, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    print("wrote", dest, sum(len(json.dumps(v)) for v in snap.values()), "chars")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    asyncio.run(_main(Path(sys.argv[1]) if len(sys.argv) > 1 else GOLDEN, sys.argv[2] if len(sys.argv) > 2 else None))
    sys.stdout.flush()
    os._exit(0)
