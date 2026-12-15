"""Live translation sessions: shared state from every entry point, the live card and its
persisted transcript, agent tools, VRChat routing of finals. No Azure, no audio."""
import asyncio
import json
import threading

import pytest

from connor import db as dbmod
from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub
from connor.modules.live_translation.session import LiveTranslation
from connor.translate import languages


# ---------------------------------------------------------------- languages
@pytest.mark.parametrize("value, code, locale, target", [
    ("Japanese", "ja", "ja-JP", "ja"), ("ja", "ja", "ja-JP", "ja"), ("ja-JP", "ja", "ja-JP", "ja"),
    ("english", "en", "en-US", "en"), ("the Spanish language", "es", "es-ES", "es"),
    ("Mandarin", "zh", "zh-CN", "zh-Hans"), ("Traditional Chinese", "zh", "zh-TW", "zh-Hant"),
    ("pt-PT", "pt", "pt-PT", "pt-pt"), ("en-GB", "en", "en-GB", "en"), ("de-AT", "de", "de-AT", "de"),
    ("日本語", "ja", "ja-JP", "ja"),
])
def test_language_resolution(value, code, locale, target):
    lang = languages.resolve(value)
    assert (lang.code, lang.locale, lang.target) == (code, locale, target)


def test_language_auto_and_unknown():
    assert languages.resolve("auto", allow_auto=True).is_auto
    assert languages.resolve("auto") is None and languages.resolve("") is None
    assert languages.resolve("Klingon") is None


# ---------------------------------------------------------------- manager with a fake interpreter
class FakeInterp:
    instances = []

    def __init__(self, on_sub, on_err):
        self.on_sub, self.on_err = on_sub, on_err
        self.started, self.stopped, self.phrases = None, False, None
        FakeInterp.instances.append(self)

    def start(self, target, from_locale, to_target):
        self.started = (target, from_locale, to_target)
        return {"device": "Speakers (Test)", "source": "loopback"}

    def stop(self):
        self.stopped = True

    def update_phrases(self, words):
        self.phrases = words

    def say(self, original, translated, final=True):       # called from an SDK-like thread
        t = threading.Thread(target=self.on_sub, args=({"original": original, "translated": translated,
                                                         "final": final, "source": "loopback"},))
        t.start()
        t.join()


async def _resolve():
    return ("loopback", "Speakers (Test)"), False, ""


def make_mgr(ready=(True, "")):
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events = []
    hub.on_event(lambda t, d: events.append((t, json.loads(json.dumps(d)))))
    persisted = []

    async def persist(sid, data):
        persisted.append((sid, json.loads(json.dumps(data))))
        return True
    FakeInterp.instances = []
    mgr = LiveTranslation(hub, make_interpreter=FakeInterp, resolve_target=_resolve,
                          backend_ready=lambda: ready, persist=persist)
    return mgr, hub, events, persisted


async def until(cond, n=200):
    for _ in range(n):
        if cond():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not met")


def of(events, t):
    return [d for k, d in events if k == t]


async def test_session_lifecycle_card_and_persistence():
    mgr, hub, events, persisted = make_mgr()
    r = await mgr.start("English", "Japanese", origin="ui")
    assert r["ok"] and r["from_lang"] == "ja" and r["to_lang"] == "en" and r["device"] == "Speakers (Test)"
    it = FakeInterp.instances[-1]
    assert it.started == (("loopback", "Speakers (Test)"), "ja-JP", "en")
    card = of(events, "card")[-1]
    assert card["kind"] == "live_translation" and card["data"]["running"] and card["data"]["lines"] == []
    assert card["data"]["session_id"] == r["session_id"] and r["card_id"] == card["card_id"]
    st = of(events, "interpreter.state")[-1]
    assert st["running"] and st["session_id"] == r["session_id"] and st["card_id"] == card["card_id"]

    it.say("駅はどこ", "Where is the", final=False)
    it.say("駅はどこですか", "Where is the station?")
    await until(lambda: len(of(events, "interpreter.subtitle")) == 2)
    await mgr.flush()
    subs = of(events, "interpreter.subtitle")
    assert all(s["session_id"] == r["session_id"] and s["to_lang"] == "en" for s in subs)
    assert [s["final"] for s in subs] == [False, True]                   # order kept

    out = await mgr.stop("user")
    assert out["was_running"] and out["lines"] == 1 and it.stopped
    sid, data = persisted[-1]
    assert sid == r["session_id"] and data["running"] is False and data["stop_reason"] == "user"
    assert data["lines"] == [{"original": "駅はどこですか", "translated": "Where is the station?",
                              "ts": data["lines"][0]["ts"]}]
    st = of(events, "interpreter.state")[-1]
    assert not st["running"] and st["stopped_session_id"] == r["session_id"]
    assert of(events, "interpreter.stopped")[-1]["session_id"] == r["session_id"]
    assert (await mgr.stop())["was_running"] is False


async def test_same_languages_noop_and_switch_restarts():
    mgr, hub, events, persisted = make_mgr()
    a = await mgr.start("en", "ja")
    b = await mgr.start("English", "Japanese")
    assert b["already"] and b["session_id"] == a["session_id"] and len(of(events, "card")) == 1
    c = await mgr.start("German", "ja")
    assert c["ok"] and c["session_id"] != a["session_id"] and len(of(events, "card")) == 2
    assert persisted[-1][0] == a["session_id"] and persisted[-1][1]["stop_reason"] == "switched"
    assert FakeInterp.instances[0].stopped and not FakeInterp.instances[1].stopped
    # a late subtitle from the old session is ignored
    FakeInterp.instances[0].say("x", "old")
    await asyncio.sleep(0.02)
    assert not [s for s in of(events, "interpreter.subtitle") if s["translated"] == "old"]
    await mgr.stop()


async def test_bad_language_and_missing_key():
    mgr, hub, events, _ = make_mgr()
    r = await mgr.start("Klingon")
    assert not r["ok"] and r["need"] == "to_lang"
    r = await mgr.start("en", "Elvish")
    assert not r["ok"] and r["need"] == "from_lang"
    mgr2, *_ = make_mgr(ready=(False, "Needs a key for Azure"))
    r = await mgr2.start("en")
    assert not r["ok"] and r["error"] == "Needs a key for Azure"
    assert not of(events, "card") and not mgr.running


async def test_azure_error_stops_session():
    mgr, hub, events, persisted = make_mgr()
    await mgr.start("en")
    FakeInterp.instances[-1].on_err("Azure Speech authentication failed")
    await until(lambda: persisted)
    assert not mgr.running and persisted[-1][1]["stop_reason"] == "error"


# ---------------------------------------------------------------- both entry points via the module's service
class FakeCore:
    def __init__(self, hub_, st):
        self.hub, self.settings, self.http = hub_, st, None
        self.services, self.service_errors = {}, {}


@pytest.fixture
async def voice(monkeypatch, tmp_path):
    """The live_translation module's service (hub commands + tools), fake interpreter."""
    from connor import secrets
    from connor.modules import import_tools
    from connor.modules.live_translation.service import TranslationService
    from connor.voice import azure_common
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    import_tools("live_translation")
    h = Hub()
    h.bind_loop(asyncio.get_running_loop())
    events = []
    h.on_event(lambda t, d: events.append((t, json.loads(json.dumps(d)))))
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}})
    core = FakeCore(h, st)
    svc = TranslationService(core)
    FakeInterp.instances = []
    svc.translation._make = FakeInterp
    svc.translation._resolve = _resolve

    async def no_persist(sid, data):
        return True
    svc.translation._persist = no_persist
    core.services["live_translation"] = svc
    await svc.start()
    yield svc, core, events
    await svc.stop()


async def test_ui_commands_and_status(voice):
    svc, core, events = voice
    h = core.hub
    r = await h.handlers["interpreter.start"]({"from_lang": "", "to_lang": "ja"}, None)
    assert r["ok"] and r["from_lang"] == "auto" and r["to_lang"] == "ja" and "source" not in r
    st = h.handlers["interpreter.status"]({}, None)
    assert st["running"] and st["session_id"] == r["session_id"] and st["origin"] == "ui"
    r2 = await h.handlers["interpreter.start"]({"from_lang": "", "to_lang": "ko"}, None)
    assert r2["session_id"] != r["session_id"] and FakeInterp.instances[-1].started[0] == ("loopback", "Speakers (Test)")
    await h.handlers["interpreter.stop"]({}, None)
    states = [d["running"] for d in of(events, "interpreter.state")]
    assert states == [True, False, True, False]                   # start, switch (stop+start), stop


async def test_a_stray_source_changes_nothing(voice):
    """An old client, or the model passing source anyway."""
    svc, core, events = voice
    h = core.hub
    r = await h.handlers["interpreter.start"]({"source": "mic", "from_lang": "ja", "to_lang": "en"}, None)
    assert r["ok"] and FakeInterp.instances[-1].started[0] == ("loopback", "Speakers (Test)")
    again = await h.handlers["interpreter.start"]({"from_lang": "ja", "to_lang": "en"}, None)
    assert again["already"]
    await h.handlers["interpreter.stop"]({}, None)
    for t in ("interpreter.state", "interpreter.subtitle"):
        assert all("source" not in d for d in of(events, t))


async def test_subtitle_events_carry_no_source():
    mgr, hub, events, _ = make_mgr()
    await mgr.start("en", "ja")
    FakeInterp.instances[-1].say("a", "b")             # the interpreter's dict has source: loopback
    await until(lambda: of(events, "interpreter.subtitle"))
    await mgr.flush()
    assert "source" not in of(events, "interpreter.subtitle")[0]
    await mgr.stop()


async def test_tool_has_no_source_and_says_it_cannot_hear_the_user(voice):
    from connor.tools import load_all, registry
    load_all()
    svc, core, events = voice
    spec = registry.tools["start_translation"]
    assert set(spec.params["properties"]) == {"to_lang", "from_lang"}
    assert "can't translate what the user says" in spec.description
    r = await registry.call(core, "start_translation", {"to_lang": "English", "source": "mic"})
    assert r.is_error and "Bad arguments" in r.blocks[0]["text"] and not svc.translation.running


async def test_agent_tools_drive_the_same_session(voice):
    from connor.tools import load_all, registry
    load_all()
    svc, core, events = voice
    r = await registry.call(core, "start_translation", {"to_lang": "English", "from_lang": "Japanese"}, "turn7")
    text = r.blocks[0]["text"]
    assert not r.is_error and "Translating from Japanese to English" in text and "stop translating" in text
    card = of(events, "card")[-1]
    assert card["kind"] == "live_translation" and card["turn_id"] == "turn7"
    assert core.hub.handlers["interpreter.status"]({}, None)["origin"] == "voice"
    r = await registry.call(core, "translation_status", {})
    assert "Japanese -> English" in r.blocks[0]["text"]
    r = await registry.call(core, "start_translation", {"to_lang": ""})
    assert r.is_error and "Ask the user" in r.blocks[0]["text"]
    r = await registry.call(core, "start_translation", {"to_lang": "Klingon"})
    assert r.is_error
    # the module section's Stop works for a voice-started session
    await core.hub.handlers["interpreter.stop"]({}, None)
    assert not of(events, "interpreter.state")[-1]["running"]
    r = await registry.call(core, "stop_translation", {})
    assert "No live translation" in r.blocks[0]["text"]
    r = await registry.call(core, "translation_status", {})
    assert "off" in r.blocks[0]["text"]


def test_tools_are_eager():
    from connor.modules import import_tools
    from connor.tools import registry
    import_tools("live_translation")
    assert {t.name for t in registry.of_module("live_translation") if t.eager} == {
        "start_translation", "stop_translation", "translation_status"}


# ---------------------------------------------------------------- card persistence (real chat_log)
async def test_card_transcript_persisted_and_replayed(tmp_path, monkeypatch):
    from connor.agent import history
    monkeypatch.setattr(dbmod.db, "path", tmp_path / "t.sqlite3")
    monkeypatch.setattr(dbmod.db, "_conn", None)
    try:
        dbmod.db.ensure_schema("CREATE TABLE chat_log(id INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT, "
                               "role TEXT, text TEXT, meta TEXT, ts REAL, conv TEXT DEFAULT 'general');")
        hub = Hub()
        hub.bind_loop(asyncio.get_running_loop())
        hub.on_event(history.record_event)                     # what the agent service installs
        FakeInterp.instances = []
        mgr = LiveTranslation(hub, make_interpreter=FakeInterp, resolve_target=_resolve,
                              backend_ready=lambda: (True, ""))  # default persist -> history
        r = await mgr.start("en", "ja")
        # an unrelated card with the same session-scoped card id from an older session
        await history.log_row(None, "card", "live_translation",
                              {"card_id": r["card_id"], "kind": "live_translation",
                               "data": {"session_id": "older", "running": True}})
        FakeInterp.instances[-1].say("こんにちは", "Hello")
        await until(lambda: mgr.session and mgr.session.lines)
        await mgr.stop()

        class Core:
            port, token, services = 1, "t", {}
        items = (await history.history(Core, "general"))["items"]
        cards = {it["data"]["session_id"]: it["data"] for it in items if it["type"] == "card"}
        assert cards[r["session_id"]]["running"] is False
        assert cards[r["session_id"]]["lines"][0]["translated"] == "Hello"
        assert cards["older"]["running"] is True                # untouched
    finally:
        await dbmod.db.stop()


# ---------------------------------------------------------------- VRChat routing
async def test_vrchat_gets_finals_only_queued_with_tag(tmp_path):
    from connor.modules.vrchat import service as vrs
    from tests.modules.vrchat.test_vrchat_service import make

    core, svc, sender, clock = make(tmp_path)
    hub = core.hub
    hub.bind_loop(asyncio.get_running_loop())
    await svc.start()
    sub = lambda tr, final=True: {"session_id": "s1", "original": "x", "translated": tr, "final": final,  # noqa: E731
                                  "to_lang": "en", "source": "listen"}
    await hub.emit("interpreter.subtitle", sub("Where is the", final=False))
    await hub.emit("interpreter.subtitle", sub("Where is the station?"))
    await hub.emit("interpreter.subtitle", sub("Thank you."))
    for _ in range(2000):
        if not (svc._tjob and not svc._tjob.done()):
            break
        await asyncio.sleep(0)
    assert sender.chat_texts() == ["[EN] Where is the station?", "[EN] Thank you."]   # no partials, none cancelled
    t = [ts for ts, _ in sender.chats()]
    from connor.modules.vrchat.chatbox import MIN_INTERVAL_S
    assert t[1] - t[0] >= MIN_INTERVAL_S - 1e-6                                                          # paced
    # backlog: more than TRANSLATION_BACKLOG waiting -> oldest dropped
    for i in range(8):
        svc._enqueue_translation(f"line {i}", "en")
    assert len(svc._tq) <= vrs.TRANSLATION_BACKLOG and svc.translations_dropped >= 4
    await svc.stop()


async def test_vrchat_translation_switches(tmp_path):
    from tests.modules.vrchat.test_vrchat_service import make
    core, svc, sender, clock = make(tmp_path, chatbox_translations=False)
    core.hub.bind_loop(asyncio.get_running_loop())
    await svc.start()
    await core.hub.emit("interpreter.subtitle", {"translated": "Hello", "final": True, "to_lang": "en"})
    await asyncio.sleep(0.01)
    assert sender.chat_texts() == []
    core.settings.update({"modules": {"vrchat": {"chatbox_translations": True}}})
    await core.hub.emit("interpreter.subtitle", {"translated": "Hello", "final": True, "to_lang": "en"})
    for _ in range(500):
        if sender.chat_texts():
            break
        await asyncio.sleep(0)
    assert sender.chat_texts() == ["[EN] Hello"]                    # always tagged: translation_tag is not a setting
    core.settings.update({"modules": {"vrchat": {"chatbox_enabled": False}}})
    await core.hub.emit("interpreter.subtitle", {"translated": "Nope", "final": True, "to_lang": "en"})
    await asyncio.sleep(0.01)
    assert sender.chat_texts() == ["[EN] Hello"]
    await svc.stop()
