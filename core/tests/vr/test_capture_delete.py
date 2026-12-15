"""Deleting captures: the files and the metadata go, only inside the captures folder, a capture that is waiting
for the owner's question is cancelled first, and a tool asked about a deleted id says so plainly."""
from __future__ import annotations

import asyncio
import os

import numpy as np
import pytest
from PIL import Image

from connor.capture import store as store_mod
from connor.capture.store import TOMBSTONES, CaptureStore
from connor.vr.mock import FakeMirror, FakeOpenVR
from connor.vr.service import VRService

from helpers import FakeAgent, FakeCore


def run(coro):
    return asyncio.run(coro)


def shot(store: CaptureStore, source: str = "vr_frame"):
    return store.save(Image.new("RGB", (30, 20), (200, 10, 10)), source, {"k": 1})


def make(tmp_path, **settings):
    core = FakeCore(tmp_path, **settings)
    store = CaptureStore(tmp_path / "captures")
    svc = VRService(core, ovr=FakeOpenVR(), process_probe=lambda: False,
                    mirror_factory=lambda rt: FakeMirror(np.full((100, 100, 4), 50, np.uint8)),
                    fallback_grab=None, capture_store=store, poll_interval=0.01,
                    autosubmit_s=0.15, d3d_factory=None, generated_dir=tmp_path)
    return core, svc, store


def hand_frame(svc):
    img = np.full((40, 60, 4), 200, np.uint8)
    return svc._handle_frame_capture(img, "vr_frame", {"uv_rect": [0, 0, 1, 1]}, False)


# --------------------------------------------------------------------------- the store
def test_delete_removes_the_image_and_its_row(tmp_path):
    store = CaptureStore(tmp_path / "captures")
    a, b = shot(store), shot(store, "desktop")
    assert a.path.exists() and a.path.with_suffix(".json").exists()
    r = store.delete([a.id])
    assert r["deleted"] == [a.id] and r["missing"] == r["refused"] == r["failed"] == [] and r["bytes"] > 0
    assert not a.path.exists() and not a.path.with_suffix(".json").exists()      # the image and its metadata row
    assert store.get(a.id) is None and [c.id for c in store.list()] == [b.id]
    assert b.path.exists() and b.path.with_suffix(".json").exists()               # the other one is untouched
    assert store.was_deleted(a.id) and not store.was_deleted(b.id) and not store.was_deleted("20200101-000000-000")
    assert store.stats()["count"] == 1


def test_delete_all_takes_every_capture_and_nothing_else(tmp_path):
    store = CaptureStore(tmp_path / "captures")
    caps = [shot(store) for _ in range(3)]
    (store.root / "notes.txt").write_text("not a capture")
    (store.root / "sub").mkdir()
    (store.root / "sub" / "keep.png").write_bytes(b"x")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"x")
    before = store.stats()
    assert before["count"] == 3 and before["bytes"] > 0
    r = store.delete(all=True)
    assert sorted(r["deleted"]) == sorted(c.id for c in caps) and r["bytes"] == before["bytes"]
    assert store.stats() == {"count": 0, "bytes": 0} and store.list() == []
    assert (store.root / "notes.txt").exists() and (store.root / "sub" / "keep.png").exists() and outside.exists()
    assert all(store.was_deleted(c.id) for c in caps)


@pytest.mark.parametrize("bad", ["../victim", "..\\victim", "sub/victim", "a.b", "", " ", "..", "victim.png", None, 7])
def test_ids_outside_the_folder_are_refused(tmp_path, bad):
    store = CaptureStore(tmp_path / "captures")
    shot(store)
    victim = tmp_path / "victim.png"
    victim.write_bytes(b"precious")
    (tmp_path / "victim.json").write_text("{}")
    r = store.delete([bad])
    assert r["deleted"] == [] and len(r["refused"]) == 1
    assert victim.read_bytes() == b"precious" and (tmp_path / "victim.json").exists()
    assert store.stats()["count"] == 1


def test_an_absolute_path_is_refused(tmp_path):
    store = CaptureStore(tmp_path / "captures")
    victim = tmp_path / "victim.png"
    victim.write_bytes(b"precious")
    r = store.delete([str(victim), str(victim.with_suffix(""))])
    assert r["deleted"] == [] and len(r["refused"]) == 2 and victim.exists()


def test_a_link_out_of_the_folder_is_not_followed(tmp_path):
    store = CaptureStore(tmp_path / "captures")
    store.root.mkdir()
    victim = tmp_path / "victim.png"
    victim.write_bytes(b"precious")
    try:
        os.symlink(victim, store.root / "link.png")
    except (OSError, NotImplementedError):
        pytest.skip("this account may not create symlinks")
    assert store.delete(["link"])["refused"] == ["link"] and victim.exists()
    assert store.delete(all=True)["deleted"] == [] and victim.exists()


def test_an_id_that_is_not_there_is_missing_not_deleted(tmp_path):
    store = CaptureStore(tmp_path / "captures")
    r = store.delete(["20200101-000000-000"])
    assert r["missing"] == ["20200101-000000-000"] and r["deleted"] == []
    assert not store.was_deleted("20200101-000000-000") and not (store.root / TOMBSTONES).exists()


def test_the_deleted_list_stays_small(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "MAX_TOMBSTONES", 2)
    store = CaptureStore(tmp_path / "captures")
    caps = [shot(store) for _ in range(3)]
    for c in caps:
        store.delete([c.id])
    assert [store.was_deleted(c.id) for c in caps] == [False, True, True]


# --------------------------------------------------------------------------- the VR service and hub commands
def test_a_waiting_capture_is_cancelled_before_it_is_deleted(tmp_path):
    async def main():
        core, svc, store = make(tmp_path, capture_auto_ask=True)       # auto-ask would submit it after 0.15 s
        core.hub.bind_loop(asyncio.get_running_loop())
        agent = core.services["agent"] = FakeAgent()
        await svc.start()
        try:
            await hand_frame(svc)
            cid = svc.pending.capture_id
            assert cid and store.get(cid) is not None
            r = await core.hub.handlers["vr.capture.delete"]({"ids": [cid]}, None)
            assert r["deleted"] == [cid] and r["cancelled"] == cid
            assert not (store.root / f"{cid}.png").exists() and not (store.root / f"{cid}.json").exists()
            assert svc.pending.capture_id is None and svc.take_pending_capture() is None
            ev = [d for t, d in core.events if t == "vr.capture.deleted"]
            assert ev == [{"ids": [cid], "all": False, "bytes": r["bytes"], "cancelled": cid}]
            await asyncio.sleep(0.4)                                      # well past autosubmit_s
            assert agent.submits == []                                    # nothing was asked about a picture that is gone
        finally:
            await svc.stop()
    run(main())


def test_deleting_another_capture_leaves_the_waiting_one(tmp_path):
    async def main():
        core, svc, store = make(tmp_path)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        try:
            old = shot(store)
            await hand_frame(svc)
            cid = svc.pending.capture_id
            r = await core.hub.handlers["vr.capture.delete"]({"ids": [old.id]}, None)
            assert r["deleted"] == [old.id] and r["cancelled"] is None
            assert svc.take_pending_capture() == cid and store.get(cid) is not None
        finally:
            await svc.stop()
    run(main())


def test_delete_all_over_the_hub_and_the_stats_command(tmp_path):
    async def main():
        core, svc, store = make(tmp_path)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        try:
            for _ in range(2):
                shot(store)
            await hand_frame(svc)
            st = await core.hub.handlers["vr.capture.stats"]({}, None)
            assert st["count"] == 3 and st["bytes"] > 0
            r = await core.hub.handlers["vr.capture.delete"]({"all": True}, None)
            assert len(r["deleted"]) == 3 and r["bytes"] == st["bytes"] and r["cancelled"]
            assert svc.take_pending_capture() is None
            assert await core.hub.handlers["vr.capture.stats"]({}, None) == {"count": 0, "bytes": 0}
            ev = [d for t, d in core.events if t == "vr.capture.deleted"]
            assert len(ev) == 1 and ev[0]["all"] is True and sorted(ev[0]["ids"]) == sorted(r["deleted"])
        finally:
            await svc.stop()
    run(main())


def test_a_delete_with_nothing_named_is_an_error_and_a_refused_id_is_reported(tmp_path):
    async def main():
        core, svc, store = make(tmp_path)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        try:
            for bad in ({}, {"ids": []}, {"ids": "x"}, {"all": "yes"}, {"ids": ["a"] * 501}):
                with pytest.raises(ValueError):
                    await core.hub.handlers["vr.capture.delete"](bad, None)
            keep = tmp_path / "victim.png"
            keep.write_bytes(b"x")
            r = await core.hub.handlers["vr.capture.delete"]({"ids": ["../victim"]}, None)
            assert r["refused"] == ["../victim"] and r["deleted"] == [] and keep.exists()
            assert not [t for t, _ in core.events if t == "vr.capture.deleted"]      # nothing went, nothing announced
        finally:
            await svc.stop()
    run(main())


# --------------------------------------------------------------------------- a tool asked about a deleted capture
def test_discord_image_tool_says_the_capture_was_deleted(tmp_path, monkeypatch):
    from connor.modules.discord.tools.image import resolve_image
    store = CaptureStore(tmp_path / "captures")
    monkeypatch.setattr(store_mod, "store", store)
    cap = shot(store)
    p, _ = run(resolve_image(None, "capture", capture_id=cap.id))
    assert p == cap.path
    store.delete([cap.id])
    with pytest.raises(ValueError, match="that capture was deleted"):
        run(resolve_image(None, "capture", capture_id=cap.id))
    with pytest.raises(ValueError, match="No such capture"):
        run(resolve_image(None, "capture", capture_id="20200101-000000-000"))


def test_popup_card_of_a_deleted_capture_says_so():
    from connor.vr import popup
    said: list[str] = []
    real = popup.Canvas.text

    def spy(self, s, *a, **k):
        said.append(str(s))
        return real(self, s, *a, **k)
    popup.Canvas.text = spy
    try:
        popup.render_card("capture", {"capture_id": "c1", "url": "http://x/files/captures/c1.png"}, {})
        assert "Image deleted" in said
        said.clear()
        popup.render_card("capture", {"capture_id": "c1", "url": "u"}, {"u": Image.new("RGB", (20, 20))})
        assert "Image deleted" not in said
    finally:
        popup.Canvas.text = real
