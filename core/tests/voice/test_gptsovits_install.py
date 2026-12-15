"""The GPT-SoVITS install, with stand-ins for the download, the unpacking and the graphics card: nothing here fetches,
unpacks or installs anything real."""
import hashlib
import io
import json
import re
from pathlib import Path

import pytest

from connor.voice import gptsovits_install as gi

GPU = {"name": "Test card", "vram_mb": 16000, "cc": 8}
PLENTY = 100 * 2**30


def listing(root: Path):
    return sorted((str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file())


class Recorder:
    """Stands in for fetch() and extract_7z(), and remembers the order things were asked in."""

    def __init__(self, tools: Path):
        self.tools, self.calls = tools, []
        self.marker_seen_by_extract = None

    def fetch(self, url, dest, size, digest, progress):
        self.calls.append(("fetch", url, dest.name, size, digest))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x")
        progress(size)

    def extract(self, exe, archive, target, progress):
        self.calls.append(("extract", exe.name, archive.name, target.name))
        self.marker_seen_by_extract = (target / gi.MARKER).exists()
        pkg = target / gi.PACKAGE
        for rel in gi.REQUIRED:
            f = pkg / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")
        progress({"stage": "extract", "percent": 80, "message": "unpacking the voice engine: 50 %"})


def run(tmp_path, rec=None, **kw):
    rec = rec or Recorder(tmp_path / "tools")
    events = []
    kw.setdefault("gpu", GPU)
    kw.setdefault("free_bytes", PLENTY)
    r = gi.install(progress=events.append, tools=tmp_path / "tools", fetch_fn=rec.fetch, extract_fn=rec.extract, **kw)
    return r, rec, events


# ------------------------------------------------------------------ the pins and what the UI says
def test_the_pins_are_filled_in_from_hugging_faces_metadata_and_the_costs_are_stated():
    assert gi.pinned()
    assert re.fullmatch(r"[0-9a-f]{40}", gi.REVISION) and re.fullmatch(r"[0-9a-f]{64}", gi.ARCHIVE_SHA256)
    assert gi.ARCHIVE_URL == f"https://huggingface.co/lj1995/GPT-SoVITS-windows-package/resolve/{gi.REVISION}/GPT-SoVITS-v2pro-20250604.7z"
    assert gi.ARCHIVE_SIZE == 8185086602 and round(gi.DOWNLOAD_MB / 1000, 1) == 8.2
    assert (gi.DISK_MB, gi.NEED_FREE_MB, gi.GPU_MB) == (14100, 23000, 1900)
    assert gi.SEVENZIP_URL.startswith("https://github.com/ip7z/7zip/releases/download/") and gi.SEVENZIP_SIZE == 602624
    assert gi.NEED_FREE_MB * 10**6 >= gi.DISK_MB * 10**6 + gi.ARCHIVE_SIZE       # room for the archive and what comes out of it
    assert gi.EXCLUDE == "frpc_windows_amd64_v0.2"


@pytest.mark.parametrize("name,empty", [("ARCHIVE_SHA256", ""), ("ARCHIVE_SHA256", "abc"), ("REVISION", ""), ("SEVENZIP_SHA256", "")])
def test_an_unpinned_value_refuses_before_anything_is_touched(tmp_path, monkeypatch, name, empty):
    monkeypatch.setattr(gi, name, empty)
    assert not gi.pinned()
    with pytest.raises(gi.InstallError, match="can't check the GPT-SoVITS files yet"):
        run(tmp_path)
    assert not (tmp_path / "tools").exists()


def test_the_download_hosts_are_the_official_ones_over_https_only():
    gi._check_url(gi.ARCHIVE_URL)
    gi._check_url(gi.SEVENZIP_URL)
    for url in ("https://us.aws.cdn.hf.co/xet-bridge-us/abc", "https://cas-bridge.xethub.hf.co/x",
                "https://release-assets.githubusercontent.com/github-production-release-asset/1/2"):
        gi._check_url(url, redirect=True)
    for url, redirect in (("http://huggingface.co/x", False), ("https://evil.example.com/x", False),
                          ("https://us.aws.cdn.hf.co/x", False),            # a redirect host is only for redirects
                          ("https://hf.co.evil.com/x", True), ("https://evilhf.co/x", True), ("http://us.aws.cdn.hf.co/x", True),
                          ("ftp://huggingface.co/x", False)):
        with pytest.raises(gi.InstallError, match="refusing to download"):
            gi._check_url(url, redirect=redirect)


# ------------------------------------------------------------------ refusals before any work
def test_no_nvidia_card_and_a_50_series_card_are_refused_in_plain_words_and_nothing_is_created(tmp_path):
    with pytest.raises(gi.InstallError, match="needs an NVIDIA graphics card"):
        run(tmp_path, gpu=None)
    with pytest.raises(gi.InstallError, match="RTX 50 series"):
        run(tmp_path, gpu={"name": "RTX 5090", "vram_mb": 32000, "cc": 12})
    assert not (tmp_path / "tools").exists()


def test_no_room_refuses_and_says_how_much_is_needed(tmp_path):
    with pytest.raises(gi.InstallError, match=r"about 23 GB needed while it installs, 5\.0 GB free"):
        run(tmp_path, free_bytes=5 * 10**9)
    assert not (tmp_path / "tools" / "_downloads").exists()


def test_a_half_downloaded_archive_counts_towards_the_room_needed(tmp_path):
    part = tmp_path / "tools" / "_downloads" / "gpt-sovits" / (gi.ARCHIVE + ".part")
    part.parent.mkdir(parents=True)
    part.write_bytes(b"x" * 1000)
    need = gi.DISK_MB * 10**6 + gi.ARCHIVE_SIZE - 1000 + (1 << 30)
    with pytest.raises(gi.InstallError, match="Not enough disk space"):
        run(tmp_path, free_bytes=need - 1)
    r, rec, _ = run(tmp_path, free_bytes=need)
    assert r["ok"]


def test_a_folder_that_is_not_ours_in_the_way_is_never_replaced(tmp_path):
    mine = tmp_path / "tools" / "gpt-sovits"
    mine.mkdir(parents=True)
    (mine / "notes.txt").write_text("not an install")
    with pytest.raises(gi.InstallError, match="isn't a GPT-SoVITS install made by Connor"):
        run(tmp_path)
    assert (mine / "notes.txt").read_text() == "not an install"


# ------------------------------------------------------------------ the install
def test_the_install_fetches_7zr_then_the_archive_unpacks_into_a_staging_folder_and_writes_the_marker_last(tmp_path):
    r, rec, events = run(tmp_path)
    tools = tmp_path / "tools"
    assert rec.calls[0] == ("fetch", gi.SEVENZIP_URL, "7zr.exe", gi.SEVENZIP_SIZE, gi.SEVENZIP_SHA256)
    assert rec.calls[1] == ("fetch", gi.ARCHIVE_URL, gi.ARCHIVE, gi.ARCHIVE_SIZE, gi.ARCHIVE_SHA256)
    assert rec.calls[2] == ("extract", "7zr.exe", gi.ARCHIVE, "gpt-sovits.partial")
    assert rec.marker_seen_by_extract is False                      # the marker doesn't exist while the files are going in
    final = tools / "gpt-sovits"
    assert r["ok"] and not r["skipped"] and r["path"] == str(final)
    marker = json.loads((final / gi.MARKER).read_text(encoding="utf-8"))
    assert marker["package"] == gi.PACKAGE and marker["version"] == "v2Pro" and marker["revision"] == gi.REVISION
    assert marker["sha256"] == gi.ARCHIVE_SHA256 and marker["source"] == gi.ARCHIVE_URL
    assert not (tools / "gpt-sovits.partial").exists() and not (tools / "_downloads" / "gpt-sovits").exists()   # the 8 GB goes back
    assert gi.installed(None, tools) and gi.check_folder(final)["package_dir"] == final / gi.PACKAGE
    stages = [e["stage"] for e in events]
    assert stages[0] == "check" and stages[-1] == "done" and events[-1]["percent"] == 100
    assert all(0 <= e["percent"] <= 100 for e in events)


def test_a_second_install_does_nothing_and_force_does_it_again(tmp_path):
    run(tmp_path)
    r, rec, events = run(tmp_path)
    assert r["skipped"] and rec.calls == [] and events[-1]["message"] == "already installed"
    r, rec, _ = run(tmp_path, force=True)
    assert not r["skipped"] and len(rec.calls) == 3


def test_an_unpacking_that_fails_leaves_no_install_and_no_staging_folder(tmp_path):
    rec = Recorder(tmp_path / "tools")

    def boom(exe, archive, target, progress):
        (target / "half").write_bytes(b"x")
        raise gi.InstallError("The voice engine couldn't be unpacked.")
    rec.extract = boom
    with pytest.raises(gi.InstallError, match="couldn't be unpacked"):
        run(tmp_path, rec)
    tools = tmp_path / "tools"
    assert not (tools / "gpt-sovits").exists() and not (tools / "gpt-sovits.partial").exists() and not gi.installed(None, tools)
    assert (tools / "_downloads" / "gpt-sovits" / gi.ARCHIVE).exists()      # the verified archive stays: a second try doesn't fetch it again


def test_an_archive_that_unpacks_to_the_wrong_thing_is_refused(tmp_path):
    rec = Recorder(tmp_path / "tools")

    def wrong(exe, archive, target, progress):
        (target / "something-else").mkdir()
    rec.extract = wrong
    with pytest.raises(gi.InstallError, match="missing files"):
        run(tmp_path, rec)
    assert not (tmp_path / "tools" / "gpt-sovits").exists()


def test_a_failed_force_does_not_remove_the_install_that_works(tmp_path):
    run(tmp_path)
    rec = Recorder(tmp_path / "tools")
    rec.fetch = lambda *a: (_ for _ in ()).throw(gi.InstallError("The download stopped."))
    with pytest.raises(gi.InstallError):
        run(tmp_path, rec, force=True)
    assert gi.installed(None, tmp_path / "tools")


# ------------------------------------------------------------------ the download itself
class Resp:
    def __init__(self, data: bytes, status=200, content_range=None):
        self.data, self.status = io.BytesIO(data), status
        self.headers = {"Content-Range": content_range} if content_range else {}

    def read(self, n=-1):
        return self.data.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def make_fetch(monkeypatch, body: bytes, honour_range=True):
    asked = []

    def fake_open(url, start=0, timeout=60):
        asked.append(start)
        if start and honour_range:
            return Resp(body[start:], 206, f"bytes {start}-{len(body) - 1}/{len(body)}")
        return Resp(body)
    monkeypatch.setattr(gi, "_open", fake_open)
    return asked


def test_a_download_is_checked_against_its_size_and_hash_and_kept_only_when_both_match(tmp_path, monkeypatch):
    body = b"the archive" * 1000
    make_fetch(monkeypatch, body)
    dest, seen = tmp_path / "d" / "a.7z", []
    gi.fetch("https://huggingface.co/x", dest, len(body), hashlib.sha256(body).hexdigest(), seen.append)
    assert dest.read_bytes() == body and seen[-1] == len(body) and not dest.with_name("a.7z.part").exists()
    asked = make_fetch(monkeypatch, body)
    gi.fetch("https://huggingface.co/x", dest, len(body), hashlib.sha256(body).hexdigest(), seen.append)     # a valid file is kept
    assert asked == []


def test_a_download_with_the_wrong_hash_is_deleted(tmp_path, monkeypatch):
    body = b"tampered" * 100
    make_fetch(monkeypatch, body)
    dest = tmp_path / "a.7z"
    with pytest.raises(gi.InstallError, match="didn't match its checksum"):
        gi.fetch("https://huggingface.co/x", dest, len(body), "0" * 64, lambda n: None)
    assert not dest.exists() and not dest.with_name("a.7z.part").exists()


def test_a_download_bigger_than_expected_is_cut_off_and_deleted(tmp_path, monkeypatch):
    make_fetch(monkeypatch, b"x" * 5000)
    dest = tmp_path / "a.7z"
    with pytest.raises(gi.InstallError, match="larger than expected"):
        gi.fetch("https://huggingface.co/x", dest, 100, "0" * 64, lambda n: None)
    assert not dest.with_name("a.7z.part").exists()


def test_a_stopped_download_carries_on_where_it_stopped(tmp_path, monkeypatch):
    body = bytes(range(256)) * 400
    dest = tmp_path / "a.7z"
    part = dest.with_name("a.7z.part")
    part.write_bytes(body[:30000])
    asked = make_fetch(monkeypatch, body)
    gi.fetch("https://huggingface.co/x", dest, len(body), hashlib.sha256(body).hexdigest(), lambda n: None)
    assert asked == [30000] and dest.read_bytes() == body


def test_a_server_that_ignores_the_range_starts_the_file_again(tmp_path, monkeypatch):
    body = bytes(range(256)) * 400
    dest = tmp_path / "a.7z"
    dest.with_name("a.7z.part").write_bytes(b"junk" * 100)
    make_fetch(monkeypatch, body, honour_range=False)
    gi.fetch("https://huggingface.co/x", dest, len(body), hashlib.sha256(body).hexdigest(), lambda n: None)
    assert dest.read_bytes() == body


def test_a_network_failure_keeps_the_part_and_says_to_try_again(tmp_path, monkeypatch):
    def fake_open(url, start=0, timeout=60):
        raise OSError("connection reset")
    monkeypatch.setattr(gi, "_open", fake_open)
    dest = tmp_path / "a.7z"
    dest.with_name("a.7z.part").write_bytes(b"x" * 10)
    with pytest.raises(gi.InstallError, match="Try Install again to carry on"):
        gi.fetch("https://huggingface.co/x", dest, 100, "0" * 64, lambda n: None)
    assert dest.with_name("a.7z.part").stat().st_size == 10


# ------------------------------------------------------------------ unpacking with 7zr.exe
def test_the_unpacking_command_leaves_out_the_share_tunnel_and_asks_for_no_password(tmp_path):
    a = gi.sevenzip_argv(tmp_path / "7zr.exe", tmp_path / "a.7z", tmp_path / "out dir")
    assert a[:3] == [str(tmp_path / "7zr.exe"), "x", str(tmp_path / "a.7z")] and f"-o{tmp_path / 'out dir'}" in a
    assert "-xr!frpc_windows_amd64_v0.2" in a and "-y" in a and not any(x.startswith("-p") for x in a)


class Dribble(io.BytesIO):
    """A pipe that hands over a few bytes at a time, as a progress line arrives."""

    def read(self, n=-1):
        return super().read(5)


class FakeProc:
    def __init__(self, out: bytes, code: int):
        self.stdout, self.code = Dribble(out), code

    def wait(self):
        return self.code

    def kill(self):
        pass


def test_the_unpacking_reports_its_percentages_and_a_failure_is_one_plain_sentence(tmp_path, monkeypatch):
    from connor import winproc
    monkeypatch.setattr(winproc, "spawn", lambda *a, **k: FakeProc(b"\r  3%\r 40%\r 99%\r100%", 0))
    seen = []
    gi.extract_7z(tmp_path / "7zr.exe", tmp_path / "a.7z", tmp_path / "out", seen.append)
    assert [e["message"] for e in seen][-1] == "unpacking the voice engine: 100 %" and seen[0]["percent"] < seen[-1]["percent"] <= 98
    monkeypatch.setattr(winproc, "spawn", lambda *a, **k: FakeProc(b"ERROR: Data error : x.dll", 2))
    with pytest.raises(gi.InstallError, match="couldn't be unpacked") as e:
        gi.extract_7z(tmp_path / "7zr.exe", tmp_path / "a.7z", tmp_path / "out", lambda d: None)
    assert "Data error" not in str(e.value)


# ------------------------------------------------------------------ an install that exists
def make_existing(root: Path, **marker) -> Path:
    pkg = root / gi.PACKAGE
    for rel in gi.REQUIRED:
        f = pkg / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    (root / gi.MARKER).write_text(json.dumps({"package": gi.PACKAGE, "version": "v2Pro", **marker}), encoding="utf-8")
    return root


def test_a_folder_with_the_marker_and_the_files_can_be_used_and_nothing_is_written_to_it(tmp_path):
    folder = make_existing(tmp_path / "theirs")
    before = listing(folder)
    info = gi.use_existing(folder)
    assert info["package_dir"] == folder / gi.PACKAGE and info["marker"]["version"] == "v2Pro"
    assert gi.installed(str(folder)) and gi.installed(folder)
    assert listing(folder) == before


@pytest.mark.parametrize("case,match", [
    ("missing", "doesn't exist"),
    ("no_marker", "has no GPT-SoVITS install"),
    ("bad_json", "has no GPT-SoVITS install"),
    ("other_version", "need v2Pro"),
    ("traversal", "incomplete"),
    ("no_python", "incomplete"),
    ("no_api", "incomplete"),
])
def test_a_folder_that_is_not_a_usable_install_is_refused_in_plain_words(tmp_path, case, match):
    folder = tmp_path / "x"
    if case == "missing":
        folder = tmp_path / "nope"
    else:
        make_existing(folder)
        marker = folder / gi.MARKER
        if case == "no_marker":
            marker.unlink()
        elif case == "bad_json":
            marker.write_text("{not json")
        elif case == "other_version":
            marker.write_text(json.dumps({"package": gi.PACKAGE, "version": "v4"}))
        elif case == "traversal":
            marker.write_text(json.dumps({"package": "..", "version": "v2Pro"}))
        elif case == "no_python":
            (folder / gi.PACKAGE / "runtime" / "python.exe").unlink()
        elif case == "no_api":
            (folder / gi.PACKAGE / "api_v2.py").unlink()
    with pytest.raises(gi.InstallError, match=match):
        gi.use_existing(folder)
    assert not gi.installed(str(folder))


def test_installed_reads_the_setting_and_an_empty_one_means_connors_own(tmp_path):
    tools = tmp_path / "tools"
    assert not gi.installed("", tools) and not gi.installed(None, tools)
    make_existing(tools / "gpt-sovits")
    assert gi.installed("", tools) and gi.installed(None, tools) and gi.installed("   ", tools)
    assert not gi.installed(str(tmp_path / "elsewhere"), tools)


# ------------------------------------------------------------------ removing
def test_remove_deletes_connors_own_install_and_leftovers_and_nothing_else(tmp_path):
    tools = tmp_path / "tools"
    make_existing(tools / "gpt-sovits")
    (tools / "gpt-sovits.partial").mkdir()
    (tools / "_downloads" / "gpt-sovits").mkdir(parents=True)
    (tools / "_downloads" / "gpt-sovits" / "a.7z.part").write_bytes(b"x")
    (tools / "_downloads" / "other").mkdir()
    (tools / "nemo-speech").mkdir()
    theirs = make_existing(tmp_path / "pointed-at")
    voices = tmp_path / "data" / "voices" / "v.connorvoice"
    voices.mkdir(parents=True)
    (voices / "manifest.json").write_text("{}")
    keep = listing(theirs), listing(tmp_path / "data")
    r = gi.uninstall(tools=tmp_path / "tools")
    assert r == {"ok": True, "removed": True}
    assert not (tools / "gpt-sovits").exists() and not (tools / "gpt-sovits.partial").exists() and not (tools / "_downloads" / "gpt-sovits").exists()
    assert (tools / "_downloads" / "other").is_dir() and (tools / "nemo-speech").is_dir()
    assert (listing(theirs), listing(tmp_path / "data")) == keep
    assert gi.uninstall(tools=tools)["removed"]                            # nothing there: still fine


def test_the_command_line_checks_a_folder_without_installing(tmp_path, capsys):
    folder = make_existing(tmp_path / "x")
    assert gi.main(["--use", str(folder)]) == 0
    assert gi.PACKAGE in capsys.readouterr().out
    assert gi.main(["--use", str(tmp_path / "nope")]) == 1
