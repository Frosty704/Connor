"""Soft confirmations: proceed by themselves after N seconds unless interrupted."""
import asyncio
from types import SimpleNamespace as NS

from PIL import Image

from connor.agent.service import spoken_confirm
from connor.hub import Hub


def make_hub(events):
    hub = Hub()
    hub.loop = asyncio.get_running_loop()

    async def emit(t, d=None, **_):
        events.append((t, dict(d or {})))
    hub.emit = emit
    return hub


async def test_auto_approves_after_countdown():
    ev = []
    hub = make_hub(ev)
    t0 = hub.loop.time()
    assert await hub.confirm("Sending", "To: Bob", auto_approve_s=0.3) is True
    assert 0.25 < hub.loop.time() - t0 < 1.0
    req = next(d for t, d in ev if t == "confirm.request")
    assert req["auto_approve"] is True and req["timeout"] == 0.3
    assert ev[-1] == ("confirm.resolved", {"confirm_id": req["confirm_id"], "approved": True, "auto": True,
                                           "choice": "yes"})


async def test_interrupt_cancels():
    ev = []
    hub = make_hub(ev)
    task = asyncio.create_task(hub.confirm("Sending", "To: Bob", auto_approve_s=2))
    await asyncio.sleep(0.05)
    assert hub.resolve_confirm(hub.pending_confirm().id, False)
    assert await task is False and ev[-1][1]["auto"] is False


async def test_send_now():
    hub = make_hub([])
    task = asyncio.create_task(hub.confirm("Sending", auto_approve_s=5))
    await asyncio.sleep(0.05)
    hub.resolve_confirm(hub.pending_confirm().id, True)
    assert await asyncio.wait_for(task, 1) is True


async def test_waits_while_user_is_talking():
    hub = make_hub([])
    hub.SOFT_SPEECH_GRACE_S = 0.3
    hub.state["hearing"] = True                     # user started answering
    task = asyncio.create_task(hub.confirm("Sending", auto_approve_s=0.2))
    await asyncio.sleep(0.5)
    assert not task.done()                          # past the deadline, still waiting
    hub.state["hearing"] = False
    await asyncio.sleep(0.1)
    hub.resolve_confirm(hub.pending_confirm().id, False)   # their "stop" arrives
    assert await task is False


async def test_ptt_held_counts_as_talking():
    hub = make_hub([])
    hub.state.update(listening=True, continuous=False)
    assert hub.user_talking()
    hub.state.update(listening=True, continuous=True, hearing=False)
    assert not hub.user_talking()


async def test_regular_confirm_unchanged():
    ev = []
    hub = make_hub(ev)
    assert await hub.confirm("Send?", timeout=0.1) is False
    assert next(d for t, d in ev if t == "confirm.request")["auto_approve"] is False


def test_spoken_text():
    assert spoken_confirm({"title": "Sending", "spoken": "Sending the image to Bob in 5 seconds."}) == \
        "Sending the image to Bob in 5 seconds."
    assert spoken_confirm({"title": "Send?", "detail": "To: Bob"}) == "Send to Bob? Say yes or no."


# --------------------------------------------------------------------------- discord image tool
class Ctx:
    """The tool's context, with the real hub behind confirm (settings.confirm decides by kind)."""

    def __init__(self, soft, approve=True, secs=5.0, events=None):
        from connor.config import Settings
        self.settings = NS(modules=NS(discord=NS(send_enabled=True, friends=[])))
        conf = Settings.model_validate({"confirm": {"discord_sends": {"mode": "soft" if soft else "ask"},
                                                    "soft_s": secs}})
        self.hub = make_hub(events if events is not None else [])
        self.hub.core = NS(settings=NS(s=conf))
        self._approve, self.calls, self.cards = approve, [], []
        self.bridge = NS(status={"running": True, "logged_in": True, "mode": "hidden"}, images=[],
                         last_send_status="confirmed", readiness=lambda: "ready")

        async def ensure_ready(start=None, timeout=45.0):
            return "ready"
        self.bridge.ensure_ready = ensure_ready

        async def send_image(friend, path, caption=""):
            self.bridge.images.append(friend)
            return True
        self.bridge.send_image = send_image

    def service(self, name):
        return self.bridge if name == "discord_bridge" else None

    async def card(self, kind, data):
        self.cards.append(kind)

    async def confirm(self, title, detail="", kind="generic", auto_approve_s=None, spoken=None, **soft):
        self.calls.append((title, kind, auto_approve_s, spoken, soft))
        if self._approve is None:                           # nobody answers: the hub decides
            return await self.hub.confirm(title, detail, kind, auto_approve_s=auto_approve_s, spoken=spoken, **soft)
        return self._approve

    async def run_sync(self, fn, *a):
        return fn(*a)

    def file_url(self, p):
        return f"file:///{p}"


async def test_image_tool_passes_its_kind_and_soft_text(tmp_path):
    from connor.modules.discord.tools import image as DI
    img = tmp_path / "p.png"
    Image.new("RGB", (8, 8)).save(img)
    ctx = Ctx(soft=True)
    res = await DI.discord_send_image(ctx, "tomfox", "path", path=str(img))
    title, kind, secs, spoken, soft = ctx.calls[0]
    assert kind == "discord_image" and secs is None           # the setting decides, not the tool
    assert soft["soft_title"] == "Sending this image on Discord" and "{seconds}" in soft["soft_spoken"]
    assert not res.is_error and ctx.bridge.images == ["tomfox"]


async def test_image_soft_send_is_what_it_was(tmp_path):
    """The 5 s opt-out of before, on the Discord sends row set to Go ahead unless I say no: same title,
    same words, same wait, and it goes out unless stopped."""
    from connor import confirm_policy
    from connor.config import Settings
    from connor.modules.discord.tools import image as DI
    img = tmp_path / "p.png"
    Image.new("RGB", (8, 8)).save(img)
    goes_ahead = Settings.model_validate({"confirm": {"discord_sends": {"mode": "soft"}}}).confirm
    assert confirm_policy.policy(goes_ahead, "discord_image").soft_s == 5.0               # the default wait
    ev = []
    ctx = Ctx(soft=True, approve=None, secs=2.0, events=ev)
    ctx.hub.SOFT_SPEECH_GRACE_S = 0.0
    res = await DI.discord_send_image(ctx, "tomfox", "path", path=str(img))
    req = next(d for t, d in ev if t == "confirm.request")
    assert req["title"] == "Sending this image on Discord" and req["kind"] == "discord_image"
    assert req["auto_approve"] is True and req["timeout"] == 2.0
    assert req["spoken"] == "Sending the image to tomfox in 2 seconds. Say stop to cancel."
    assert ev[-1][1]["auto"] is True and not res.is_error and ctx.bridge.images == ["tomfox"]
    _, _, _, spoken, soft = ctx.calls[0]
    assert confirm_policy.soft_spoken(req["title"], "", spoken, soft["soft_spoken"], 5.0) == \
        "Sending the image to tomfox in 5 seconds. Say stop to cancel."      # word for word, as before


async def test_image_ask_mode_waits_for_yes(tmp_path):
    from connor.modules.discord.tools import image as DI
    img = tmp_path / "p.png"
    Image.new("RGB", (8, 8)).save(img)
    ev = []
    ctx = Ctx(soft=False, approve=None, events=ev)
    task = asyncio.create_task(DI.discord_send_image(ctx, "tomfox", "path", path=str(img)))
    for _ in range(100):
        if ctx.hub.pending_confirm():
            break
        await asyncio.sleep(0.01)
    req = next(d for t, d in ev if t == "confirm.request")
    assert req["title"] == "Send this image on Discord?" and req["auto_approve"] is False and req["timeout"] == 90.0
    assert "spoken" not in req
    ctx.hub.resolve_confirm(req["confirm_id"], False)
    res = await asyncio.wait_for(task, 2)
    assert "Cancelled" in res.summary() and ctx.bridge.images == []


def test_no_desktop_driver_exists():
    # the main-client automation was removed: sends only go through the background client
    from connor.modules.discord.tools import send as D
    assert not hasattr(D, "Driver") and not hasattr(D, "_driver")
