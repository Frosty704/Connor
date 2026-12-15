"""pocket_install against stand-ins: a fake runner for `python -m venv` and pip, a fake downloader, a fake opener.
No pip, no download, no network, nothing outside tmp_path."""
import hashlib
import os
import re
import sys
from pathlib import Path

import pytest

from connor.voice import pocket_install as pi


# ------------------------------------------------------------------ stand-ins
def tiny_files(monkeypatch, contents=None):
    contents = contents or {"model.safetensors": b"m" * 11, "alba.safetensors": b"a" * 7, "tokenizer.json": b"{}tok"}
    files = tuple(pi.ModelFile(n, f"languages/english/{n}", "c" * 40, len(b), hashlib.sha256(b).hexdigest())
                  for n, b in contents.items())
    monkeypatch.setattr(pi, "FILES", files)
    return files, contents


class World:
    """Fake runner and fetch that record what the installer does, in order."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.models, self.tools = tmp_path / "models", tmp_path / "tools"
        self.files, self.contents = tiny_files(monkeypatch)
        self.events: list[tuple] = []
        self.runs: list[tuple[list, dict]] = []
        self.venv_code = 0
        self.pip_code = 0
        self.fetch_error: Exception | None = None
        self.base = tmp_path / "basepython"
        self.base.mkdir()
        (self.base / "python.exe").write_bytes(b"")
        self.markers_seen: list[bool] = []

    def run(self, argv, on_line, env):
        self.runs.append((list(argv), dict(env)))
        if "venv" in argv[1:3]:
            self.events.append(("venv",))
            if self.venv_code == 0:
                v = Path(argv[-1])
                (v / "Scripts").mkdir(parents=True)
                (v / "Scripts" / "python.exe").write_bytes(b"")
                (v / "pyvenv.cfg").write_text(f"home = {self.base}\n")
            on_line("a line from venv")
            return self.venv_code
        self.events.append(("pip",))
        for pkg in ("torch-2.15.0-cp311-win_amd64.whl (126.7 MB)", "numpy-2.4.6-cp311-cp311-win_amd64.whl (12.6 MB)"):
            on_line(f"Collecting {pkg.split('-')[0]}")
            on_line(f"  Downloading {pkg}")
        on_line("Installing collected packages: torch, numpy")
        return self.pip_code

    def fetch(self, f, dest, tick):
        self.events.append(("fetch", f.name))
        self.markers_seen.append(pi.marker_path(self.models).exists())
        if self.fetch_error is not None:
            raise self.fetch_error
        (dest / f.name).write_bytes(self.contents[f.name])
        tick(f.size)

    def install(self, **kw):
        progress = kw.pop("progress", None)
        return pi.install(models=self.models, tools=self.tools, run=self.run, fetch=self.fetch, progress=progress, **kw)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


# ------------------------------------------------------------------ the pins
def test_the_real_pins_are_complete_and_consistent():
    assert pi.pinned()
    assert [f.name for f in pi.FILES] == ["model.safetensors", "alba.safetensors", "tokenizer.json"]
    for f in pi.FILES:
        assert re.fullmatch(r"[0-9a-f]{64}", f.sha256) and re.fullmatch(r"[0-9a-f]{40}", f.revision) and f.size > 0
    assert pi.WEIGHTS_REPO == "kyutai/pocket-tts-without-voice-cloning"                  # the ungated repository
    assert {f.revision for f in pi.FILES[:2]} == {pi.WEIGHTS_REVISION} and pi.FILES[2].revision == pi.TOKENIZER_REVISION
    assert pi.MODEL.url == ("https://huggingface.co/kyutai/pocket-tts-without-voice-cloning/resolve/"
                            f"{pi.WEIGHTS_REVISION}/languages/english/model.safetensors")
    assert (pi.MODEL.size, pi.ALBA.size, pi.TOKENIZER.size) == (219029196, 6244152, 245020)
    assert pi.MODEL_BYTES == sum(f.size for f in pi.FILES)


def test_the_costs_in_the_ui_agree_with_the_measured_sizes():
    mb = (pi.MODEL_BYTES + pi.PACKAGES_BYTES) / 1e6
    assert abs(pi.DOWNLOAD_MB - mb) / mb < 0.05                      # 428 MB measured, shown as about 430
    assert pi.DISK_MB >= pi.DOWNLOAD_MB and pi.NEED_FREE_MB > pi.DISK_MB
    assert 500 <= pi.RAM_MB <= 2000 and pi.IDLE_UNLOAD_S == 600


def test_the_requirements_file_pins_every_package_to_one_version():
    text = pi.REQUIREMENTS.read_text(encoding="utf-8")
    lines = [ln.split("#", 1)[0].strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    assert len(lines) >= 40
    for ln in lines:
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*==[0-9][A-Za-z0-9.+!_-]*", ln), ln       # no ranges, urls, options
    pins = pi.requirement_pins()
    assert len(pins) == len(lines)                                    # none twice
    assert pins[pi.PACKAGE] == pi.PACKAGE_VERSION and {"torch", "numpy", "safetensors", "pyyaml", "sentencepiece",
                                                       "tokenizers", "huggingface-hub"} <= set(pins)
    assert "cu" not in pins["torch"] and "+" not in pins["torch"]     # the plain PyPI (CPU) wheel on Windows


@pytest.mark.parametrize("bad", ["torch>=2.5\n", "git+https://example.com/x.git\n", "--index-url https://x\n", "numpy\n"])
def test_a_requirements_file_with_a_loose_line_is_not_pinned(tmp_path, monkeypatch, bad):
    f = tmp_path / "req.txt"
    f.write_text("pocket-tts==4.0.1\ntorch==2.15.0\n" + bad, encoding="utf-8")
    monkeypatch.setattr(pi, "REQUIREMENTS", f)
    assert pi.requirement_pins() == {} and pi.pinned() is False


def test_python_range():
    assert [pi.python_ok(v) for v in ((3, 10), (3, 11), (3, 12), (3, 13), (3, 14), (3, 15))] == \
        [False, True, True, True, False, False]


# ------------------------------------------------------------------ refusing first
def test_an_empty_pin_refuses_before_touching_anything(world, monkeypatch):
    bad = (pi.ModelFile("model.safetensors", "x", "c" * 40, 5, ""),) + world.files[1:]
    monkeypatch.setattr(pi, "FILES", bad)
    with pytest.raises(pi.InstallError, match="can't check the Pocket files"):
        world.install()
    assert world.runs == [] and world.events == []
    assert not world.models.exists() and not world.tools.exists()


def test_a_missing_requirements_file_refuses_too(world, monkeypatch):
    monkeypatch.setattr(pi, "REQUIREMENTS", world.tmp / "nope.txt")
    with pytest.raises(pi.InstallError, match="can't check"):
        world.install()
    assert world.runs == [] and not world.tools.exists()


def test_a_python_out_of_range_refuses_first(world, monkeypatch):
    monkeypatch.setattr(pi, "python_ok", lambda version=None: False)
    with pytest.raises(pi.InstallError) as e:
        world.install()
    assert "3.11 to 3.13" in str(e.value) and "other voices still work" in str(e.value)
    assert world.runs == [] and not world.tools.exists() and not world.models.exists()


def test_not_enough_free_space_refuses_before_a_venv_is_made(world, monkeypatch):
    class Usage:
        free = 300 * 2**20
    monkeypatch.setattr(pi.shutil, "disk_usage", lambda p: Usage)
    with pytest.raises(pi.InstallError, match="Not enough disk space: 2000 MB needed, 300 MB free"):
        world.install()
    assert world.runs == [] and world.events == [] and not world.tools.exists()


# ------------------------------------------------------------------ the install
def test_install_goes_venv_pip_downloads_and_writes_the_marker_last(world):
    seen = []
    r = world.install(progress=seen.append)
    assert [e[0] if e[0] != "fetch" else e for e in world.events] == [
        "venv", "pip", ("fetch", "model.safetensors"), ("fetch", "alba.safetensors"), ("fetch", "tokenizer.json")]
    assert world.markers_seen == [False, False, False]               # not installed until the very end
    assert pi.installed(world.models, world.tools) and r["ok"] and r["skipped"] is False
    marker = (world.models / "pocket-tts" / ".installed").read_text(encoding="utf-8")
    assert pi.WEIGHTS_REPO in marker and "c" * 40 in marker
    pct = [d["percent"] for d in seen]
    assert pct == sorted(pct) and pct[-1] == 100 and seen[-1]["stage"] == "done"
    assert {"check", "venv", "pip", "download", "done"} <= {d["stage"] for d in seen}
    assert any("2 of" in d["message"] or "1 of" in d["message"] for d in seen if d["stage"] == "pip")
    assert all("Traceback" not in d["message"] and ".py" not in d["message"] for d in seen)


def test_the_venv_is_made_by_this_python_and_pip_runs_in_the_new_folder_only(world):
    world.install()
    (venv_argv, venv_env), (pip_argv, pip_env) = world.runs
    assert venv_argv == [sys.executable, "-m", "venv", str(pi.venv_dir(world.tools))]
    assert pip_argv[0] == str(pi.venv_python(world.tools)) and pip_argv[0] != sys.executable      # never Connor's own
    assert pip_argv[1:5] == ["-m", "pip", "install", "--isolated"]
    for flag in ("--no-input", "--only-binary=:all:", "--no-cache-dir"):
        assert flag in pip_argv
    assert pip_argv[pip_argv.index("--index-url") + 1] == "https://pypi.org/simple"
    assert pip_argv[pip_argv.index("-r") + 1] == str(pi.REQUIREMENTS)
    assert "--target" not in pip_argv and "--user" not in pip_argv
    assert pip_env["PIP_CONFIG_FILE"] == os.devnull                   # no pip.ini of the machine is read
    tmp = Path(pip_env["TEMP"])
    assert tmp.is_relative_to(world.tools) and tmp.name == "pocket-pip" and not tmp.exists()      # inside Connor, removed after


def test_a_given_python_makes_the_venv(world):
    world.install(python="C:/Some/Python311/python.exe")
    assert world.runs[0][0][0] == "C:/Some/Python311/python.exe"


def test_a_failed_venv_says_so_plainly_and_leaves_nothing_installed(world):
    world.venv_code = 1
    with pytest.raises(pi.InstallError) as e:
        world.install()
    assert "own Python folder" in str(e.value) and "python.org" in str(e.value)
    assert ".py" not in str(e.value) and "exit" not in str(e.value).lower()
    assert not pi.marker_path(world.models).exists() and not pi.venv_dir(world.tools).exists()
    assert [e[0] for e in world.events] == ["venv"]                   # no pip, no downloads
    assert not pi.installed(world.models, world.tools)


def test_a_failed_pip_says_so_and_there_is_no_marker_and_a_retry_starts_over(world):
    world.pip_code = 1
    with pytest.raises(pi.InstallError, match="speech packages couldn't be installed"):
        world.install()
    assert not pi.marker_path(world.models).exists() and not (pi.root_dir(world.tools) / "packages.json").exists()
    assert [e[0] for e in world.events] == ["venv", "pip"]
    world.pip_code = 0
    world.events.clear()
    world.install()
    assert [e[0] for e in world.events][:2] == ["venv", "pip"] and pi.installed(world.models, world.tools)


def test_a_download_that_fails_keeps_the_packages_and_the_retry_only_downloads(world):
    world.fetch_error = pi.InstallError("The download stopped (URLError). Try Install again to carry on.")
    with pytest.raises(pi.InstallError, match="Try Install again"):
        world.install()
    assert not pi.marker_path(world.models).exists() and not pi.installed(world.models, world.tools)
    world.fetch_error = None
    world.runs.clear()
    world.events.clear()
    world.install()
    assert world.runs == [] and [e[0] for e in world.events] == ["fetch"] * 3          # no second pip
    assert pi.installed(world.models, world.tools)


def test_a_second_install_does_nothing_and_force_does_everything_again(world):
    world.install()
    world.runs.clear()
    world.events.clear()
    r = world.install()
    assert r["skipped"] is True and world.runs == [] and world.events == []
    world.install(force=True)
    assert [e[0] for e in world.events][:2] == ["venv", "pip"]


def test_a_different_python_or_requirements_rebuild_the_packages(world, monkeypatch):
    world.install()
    note = pi.root_dir(world.tools) / "packages.json"
    import json
    d = json.loads(note.read_text(encoding="utf-8"))
    d["python"] = "3.99"                                              # the venv was made by another Python
    note.write_text(json.dumps(d), encoding="utf-8")
    assert pi.package_installed(world.tools)                          # it exists, but is it the right one?
    pi.marker_path(world.models).unlink()                             # (so install() has work to do)
    world.runs.clear()
    world.install()
    assert [r[0][1] for r in world.runs][:1] == ["-m"] and len(world.runs) == 2
    # and a changed requirements file does the same
    newreq = world.tmp / "req2.txt"
    newreq.write_text(pi.REQUIREMENTS.read_text(encoding="utf-8") + "extra==1.0\n", encoding="utf-8")
    monkeypatch.setattr(pi, "REQUIREMENTS", newreq)
    pi.marker_path(world.models).unlink()
    world.runs.clear()
    world.install()
    assert len(world.runs) == 2


def test_installed_needs_every_part(world):
    world.install()
    assert pi.installed(world.models, world.tools)
    d = world.models / "pocket-tts"
    checks = {
        "the marker": lambda: (d / ".installed").unlink(),
        "a model file": lambda: (d / "alba.safetensors").unlink(),
        "a model file of the wrong size": lambda: (d / "tokenizer.json").write_bytes(b"x"),
        "the venv's python": lambda: pi.venv_python(world.tools).unlink(),
        "the packages note": lambda: (pi.root_dir(world.tools) / "packages.json").unlink(),
    }
    for what, damage in checks.items():
        world.install(force=True)
        assert pi.installed(world.models, world.tools), what
        damage()
        assert not pi.installed(world.models, world.tools), what
    world.install(force=True)
    (world.base / "python.exe").unlink()                              # the Python the venv came from was uninstalled
    assert not pi.installed(world.models, world.tools)


# ------------------------------------------------------------------ downloading
class Resp:
    def __init__(self, body: bytes, status=200, start=None, fail_after=None):
        self.body, self.status = body, status
        self.headers = {"Content-Range": f"bytes {start}-{len(body) + start - 1}/{len(body) + start}"} if start is not None else {}
        self.pos, self.fail_after = 0, fail_after

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        if self.fail_after is not None and self.pos >= self.fail_after:
            raise OSError("connection reset")
        end = self.pos + (n if self.fail_after is None else min(n, self.fail_after - self.pos))
        chunk = self.body[self.pos:end]
        self.pos += len(chunk)
        return chunk


BODY = bytes(range(256)) * 40


@pytest.fixture
def file_and_opener(tmp_path, monkeypatch):
    f = pi.ModelFile("model.safetensors", "languages/english/model.safetensors", "d" * 40, len(BODY),
                     hashlib.sha256(BODY).hexdigest())
    monkeypatch.setattr(pi, "CHUNK", 1000)
    calls = []

    def install_opener(make):
        def fake_open(url, start=0, timeout=60):
            calls.append((url, start))
            return make(start)
        monkeypatch.setattr(pi, "_open", fake_open)
    dest = tmp_path / "dl"
    dest.mkdir()
    return f, dest, calls, install_opener


def test_download_writes_checks_and_renames(file_and_opener):
    f, dest, calls, opener = file_and_opener
    opener(lambda start: Resp(BODY))
    ticks = []
    pi.download(f, dest, ticks.append)
    assert (dest / f.name).read_bytes() == BODY and not (dest / (f.name + ".part")).exists()
    assert ticks[-1] == len(BODY) and calls == [(f.url, 0)]


def test_a_valid_file_already_there_is_kept_and_a_wrong_one_is_replaced(file_and_opener):
    f, dest, calls, opener = file_and_opener
    (dest / f.name).write_bytes(BODY)
    pi.download(f, dest, lambda n: None)
    assert calls == []
    (dest / f.name).write_bytes(b"damaged")
    opener(lambda start: Resp(BODY))
    pi.download(f, dest, lambda n: None)
    assert (dest / f.name).read_bytes() == BODY and len(calls) == 1


def test_a_half_done_download_carries_on_where_it_stopped(file_and_opener):
    f, dest, calls, opener = file_and_opener
    (dest / (f.name + ".part")).write_bytes(BODY[:3000])
    opener(lambda start: Resp(BODY[start:], status=206, start=start))
    pi.download(f, dest, lambda n: None)
    assert calls == [(f.url, 3000)] and (dest / f.name).read_bytes() == BODY


def test_a_server_that_sends_everything_again_after_a_range_request_is_handled(file_and_opener):
    f, dest, calls, opener = file_and_opener
    (dest / (f.name + ".part")).write_bytes(BODY[:3000])
    opener(lambda start: Resp(BODY))                                  # a plain 200 with the whole file
    pi.download(f, dest, lambda n: None)
    assert (dest / f.name).read_bytes() == BODY


def test_a_range_answer_that_starts_elsewhere_is_not_trusted(file_and_opener):
    f, dest, calls, opener = file_and_opener
    (dest / (f.name + ".part")).write_bytes(BODY[:3000])
    opener(lambda start: Resp(BODY, status=206, start=1))             # claims to start at byte 1
    pi.download(f, dest, lambda n: None)
    assert (dest / f.name).read_bytes() == BODY


def test_bytes_that_do_not_match_the_hash_are_deleted_and_refused(file_and_opener):
    f, dest, calls, opener = file_and_opener
    bad = bytearray(BODY)
    bad[500] ^= 1
    opener(lambda start: Resp(bytes(bad)))
    with pytest.raises(pi.InstallError, match="didn't match its checksum"):
        pi.download(f, dest, lambda n: None)
    assert list(dest.iterdir()) == []


def test_more_bytes_than_pinned_are_refused_and_deleted(file_and_opener):
    f, dest, calls, opener = file_and_opener
    opener(lambda start: Resp(BODY + b"extra"))
    with pytest.raises(pi.InstallError, match="larger than expected"):
        pi.download(f, dest, lambda n: None)
    assert list(dest.iterdir()) == []


def test_a_dropped_connection_keeps_the_part_for_the_next_try(file_and_opener):
    f, dest, calls, opener = file_and_opener
    opener(lambda start: Resp(BODY, fail_after=4000))
    with pytest.raises(pi.InstallError, match="Try Install again to carry on"):
        pi.download(f, dest, lambda n: None)
    assert (dest / (f.name + ".part")).stat().st_size == 4000 and not (dest / f.name).exists()


def test_downloads_come_from_hugging_face_only_and_redirects_only_to_its_cdn():
    pi._check_url("https://huggingface.co/kyutai/x")
    for bad in ("http://huggingface.co/x", "https://example.com/x", "https://hf.co/x", "https://huggingface.co.evil.com/x",
                "https://evilhf.co/x", "ftp://huggingface.co/x"):
        with pytest.raises(pi.InstallError):
            pi._check_url(bad)
    for good in ("https://us.aws.cdn.hf.co/xet-bridge-us/abc?x=1", "https://cdn-lfs.huggingface.co/repos/x",
                 "https://huggingface.co/api/resolve-cache/x"):
        pi._check_url(good, redirect=True)
    for bad in ("https://evilhf.co/x", "https://hf.co.evil.com/x", "http://cdn.hf.co/x", "https://github.com/x",
                "https://bucket.s3.amazonaws.com/x"):
        with pytest.raises(pi.InstallError):
            pi._check_url(bad, redirect=True)


def test_a_redirect_to_another_host_is_refused():
    import urllib.request
    h = pi._Redirects()
    req = urllib.request.Request("https://huggingface.co/x")
    with pytest.raises(pi.InstallError):
        h.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/file")
    assert h.redirect_request(req, None, 302, "Found", {}, "https://us.aws.cdn.hf.co/file") is not None


def test_no_token_is_ever_sent(monkeypatch):
    """The request carries a user agent and a range, never an Authorization header: the files are ungated."""
    sent = {}

    class Opener:
        def open(self, req, timeout=None):
            sent.update(req.header_items())
            raise OSError("stop")
    monkeypatch.setattr(pi.urllib.request, "build_opener", lambda *h: Opener())
    with pytest.raises(OSError):
        pi._open(pi.MODEL.url, start=100)
    assert {k.lower() for k in sent} == {"user-agent", "range"}


# ------------------------------------------------------------------ remove
def test_remove_deletes_only_pockets_own_folders(world):
    world.install()
    (world.models / "kokoro").mkdir()
    (world.models / "kokoro" / "kokoro.onnx").write_bytes(b"k")
    (world.tools / "translate").mkdir()
    (world.tools / "translate" / "llama.exe").write_bytes(b"t")
    (world.tools / "_downloads").mkdir(exist_ok=True)
    (world.tools / "_downloads" / "other.zip").write_bytes(b"z")
    (world.tools / "_downloads" / "pocket-pip").mkdir()
    (world.tools / "_downloads" / "pocket-pip" / "leftover").write_bytes(b"l")
    seen = []
    r = pi.uninstall(progress=seen.append, models=world.models, tools=world.tools)
    assert r == {"ok": True, "removed": True}
    assert not (world.models / "pocket-tts").exists() and not (world.tools / "pocket-tts").exists()
    assert not (world.tools / "_downloads" / "pocket-pip").exists()
    assert (world.models / "kokoro" / "kokoro.onnx").read_bytes() == b"k"
    assert (world.tools / "translate" / "llama.exe").read_bytes() == b"t"
    assert (world.tools / "_downloads" / "other.zip").read_bytes() == b"z"
    assert seen[-1]["stage"] == "done" and not pi.installed(world.models, world.tools)


def test_remove_when_nothing_is_installed_is_fine(world):
    assert pi.uninstall(models=world.models, tools=world.tools)["removed"] is True


def test_remove_says_plainly_when_a_file_is_in_use(world, monkeypatch):
    world.install()

    def locked(path):
        raise PermissionError("in use")
    monkeypatch.setattr(pi, "_rmtree", locked)
    monkeypatch.setattr(pi.time, "sleep", lambda s: None)
    with pytest.raises(pi.InstallError, match="Pocket's files are in use"):
        pi.uninstall(models=world.models, tools=world.tools)


def test_the_command_line_installs_and_removes_in_folders_it_is_given(tmp_path, monkeypatch, capsys):
    tiny_files(monkeypatch)
    monkeypatch.setattr(pi, "install", lambda force=False, progress=None, models=None, tools=None, **kw:
                        {"ok": True, "models": str(models), "tools": str(tools)})
    assert pi.main(["--models", str(tmp_path / "m"), "--tools", str(tmp_path / "t")]) == 0
    assert __import__("json").loads(capsys.readouterr().out)["models"] == str(tmp_path / "m")
    assert pi.main(["--remove", "--models", str(tmp_path / "m"), "--tools", str(tmp_path / "t")]) == 0
