"""Kokoro's install: refuses while its hashes aren't pinned, checks free space first, downloads with resume,
verifies every file by SHA-256, installs only pinned packages into the venv, and removes only what it added.
Everything is a stand-in: no network, no pip, no model."""
import hashlib
import io
import json
import os
import sys
import types
from pathlib import Path

import pytest

from connor.voice import kokoro_install as kk

MODEL_BYTES = b"M" * 50 + b"odel-bytes" * 30          # 350
VOICES_BYTES = b"voices-file-" * 20                     # 240


def pin(monkeypatch, model=MODEL_BYTES, voices=VOICES_BYTES, hashes=True):
    monkeypatch.setattr(kk, "SIZES", {kk.MODEL: len(model), kk.VOICES: len(voices)})
    monkeypatch.setattr(kk, "SHA256", {kk.MODEL: hashlib.sha256(model).hexdigest() if hashes else "",
                                       kk.VOICES: hashlib.sha256(voices).hexdigest() if hashes else ""})
    monkeypatch.setattr(kk, "NEED_FREE_MB", 1)


class Resp(io.BytesIO):
    def __init__(self, data, status=200, headers=None, fail_after=None):
        super().__init__(data)
        self.status, self.headers, self.fail_after, self.reads = status, headers or {}, fail_after, 0

    def read(self, n=-1):
        if self.fail_after is not None and self.reads >= self.fail_after:
            raise ConnectionResetError("the connection dropped")
        self.reads += 1
        return super().read(n)


class Server:
    """Stands in for github.com: serves the two files, honouring Range unless told not to."""

    def __init__(self, monkeypatch, blobs=None, honor_range=True, fail_after=None, content_range_start=None):
        self.blobs = blobs or {kk.MODEL: MODEL_BYTES, kk.VOICES: VOICES_BYTES}
        self.honor_range, self.fail_after, self.crs = honor_range, fail_after, content_range_start
        self.requests: list[tuple[str, int]] = []
        monkeypatch.setattr(kk, "_open", self.open)

    def open(self, url, start=0, timeout=60):
        assert url.startswith(kk.BASE_URL), url
        name = url.rsplit("/", 1)[-1]
        data = self.blobs[name]
        self.requests.append((name, start))
        fail = self.fail_after if name == kk.MODEL else None
        if start and self.honor_range:
            first = start if self.crs is None else self.crs
            return Resp(data[start:], 206, {"Content-Range": f"bytes {first}-{len(data) - 1}/{len(data)}"}, fail)
        return Resp(data, 200, {}, fail)


class FakeDist:
    """What importlib.metadata.distributions() yields: a name, a version and the requirements."""

    def __init__(self, name, version="1.0", requires=()):
        self.metadata, self.version, self.requires = {"Name": name}, version, list(requires) or None


class Env:
    """A fake venv: pip 'installs' by flipping a flag, and the new distributions show up (through the real
    importlib.metadata.distributions() reading code, with fake distributions)."""

    def __init__(self, monkeypatch, pip_code=0, uninstall_code=0, says=()):
        self.have = False
        self.calls: list[tuple[list[str], dict]] = []
        self.pip_code, self.uninstall_code, self.says = pip_code, uninstall_code, list(says)
        self.pins: str | None = None                       # constraints.txt as it was while pip ran
        self.gone: set[str] = set()                        # distributions pip removed
        self.fails_after_removing: tuple[str, ...] = ()
        self.others = [FakeDist("numpy", "2.4.6"), FakeDist("onnxruntime", "1.31.1")]   # there before Kokoro
        self.added = [FakeDist("kokoro-onnx", "0.6.1"), FakeDist("espeakng-loader", "0.2.4"),
                      FakeDist("phonemizer", "3.6.0", ["dlinfo>=2", "numpy"]), FakeDist("dlinfo", "2.0.0")]
        monkeypatch.setattr(kk, "package_installed", lambda: self.have)
        monkeypatch.setattr(kk.importlib.metadata, "distributions", self.distributions)

    def distributions(self):
        return [d for d in self.others + (self.added if self.have else []) if d.metadata["Name"] not in self.gone]

    def run(self, argv, on_line, env):
        self.calls.append((argv, env))
        if "-c" in argv:
            self.pins = Path(argv[argv.index("-c") + 1]).read_text(encoding="utf-8")
        on_line("Collecting kokoro-onnx==0.6.1")
        on_line("Downloading phonemizer-3.6.0-py3-none-any.whl (50 kB)")
        for line in self.says:
            on_line(line)
        if argv[3] == "uninstall":
            if self.uninstall_code == 0:
                self.have = False
            else:
                self.gone |= set(self.fails_after_removing)
            return self.uninstall_code
        if self.pip_code == 0:
            self.have = True
        return self.pip_code


def where(tmp_path, env):
    return dict(models=tmp_path / "models", tools=tmp_path / "tools", run=env.run, python="C:/venv/python.exe")


# ------------------------------------------------------------------ never unverified
def test_refuses_while_the_hashes_are_not_pinned_and_touches_nothing(monkeypatch, tmp_path):
    pin(monkeypatch, hashes=False)
    env, server = Env(monkeypatch), Server(monkeypatch)
    assert not kk.pinned()
    with pytest.raises(kk.InstallError, match="can't check"):
        kk.install(**where(tmp_path, env))
    assert env.calls == [] and server.requests == []                 # no pip, no download
    assert not (tmp_path / "models").exists() and not (tmp_path / "tools").exists()


def test_one_empty_or_malformed_hash_is_enough_to_refuse(monkeypatch, tmp_path):
    for bad in ("", "abc", "g" * 64, "A" * 63):
        pin(monkeypatch)
        monkeypatch.setitem(kk.SHA256, kk.VOICES, bad)
        assert not kk.pinned()
        with pytest.raises(kk.InstallError, match="can't check"):
            kk.install(**where(tmp_path, Env(monkeypatch)))
    pin(monkeypatch)
    assert kk.pinned()


def test_the_constants_that_ship_either_refuse_or_are_real_hashes():
    """Until the owner of the build fills SHA256, installing is refused; once filled, it must look right."""
    if kk.pinned():
        assert all(len(kk.SHA256[n]) == 64 and kk.SIZES[n] > 0 for n in kk.FILES)
    else:
        with pytest.raises(kk.InstallError):
            kk.check_pinned()
    assert kk.PIP_SPECS[0] == "kokoro-onnx==0.6.1" and kk.BASE_URL.startswith("https://github.com/")


# ------------------------------------------------------------------ space first
def test_no_room_means_no_pip_and_no_download(monkeypatch, tmp_path):
    pin(monkeypatch)
    monkeypatch.setattr(kk, "NEED_FREE_MB", 800)
    monkeypatch.setattr(kk.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=300 * 2**20))
    env, server = Env(monkeypatch), Server(monkeypatch)
    with pytest.raises(kk.InstallError, match=r"Not enough disk space: 800 MB needed, 300 MB free"):
        kk.install(**where(tmp_path, env))
    assert env.calls == [] and server.requests == [] and not kk.installed(tmp_path / "models")


# ------------------------------------------------------------------ the happy path
def test_install_runs_pinned_pip_then_downloads_and_verifies(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, server = Env(monkeypatch), Server(monkeypatch)
    stages = []
    r = kk.install(progress=lambda d: stages.append((d["stage"], d["percent"])), **where(tmp_path, env))
    models = tmp_path / "models"
    assert r["ok"] and not r["skipped"] and kk.installed(models) and kk.files_installed(models)
    d = kk.model_dir(models)
    assert (d / kk.MODEL).read_bytes() == MODEL_BYTES and (d / kk.VOICES).read_bytes() == VOICES_BYTES
    assert sorted(p.name for p in d.iterdir()) == sorted([kk.MODEL, kk.VOICES, ".installed"])      # no .part left
    # pip: the venv's python, the pinned specs, PyPI only, wheels only, isolated, no cache, temp inside Connor
    (argv, penv), = env.calls
    assert argv[:5] == ["C:/venv/python.exe", "-m", "pip", "install", "--isolated"]
    for want in ("kokoro-onnx==0.6.1", "espeakng-loader==0.2.4", "--only-binary=:all:", "--no-cache-dir",
                 "--index-url", kk.PIP_INDEX):
        assert want in argv, want
    assert all(str(tmp_path / "tools") in penv[k] for k in ("TEMP", "TMP"))
    assert penv["PIP_CONFIG_FILE"] == os.devnull                    # no pip.ini of the machine or the venv either
    assert not (tmp_path / "tools" / "_downloads" / "kokoro-pip").exists()                 # tidied
    assert [r for r in server.requests] == [(kk.MODEL, 0), (kk.VOICES, 0)]
    pcts = [p for _, p in stages]
    assert stages[0][0] == "check" and stages[-1] == ("done", 100) and pcts == sorted(pcts)
    marker = json.loads((d / ".installed").read_text(encoding="utf-8"))
    assert marker["packages"] == ["dlinfo", "espeakng-loader", "kokoro-onnx", "phonemizer"]   # only what it added
    again = kk.install(**where(tmp_path, env))                      # idempotent: nothing runs twice
    assert again["skipped"] and len(env.calls) == 1 and len(server.requests) == 2


def test_the_package_already_there_means_no_pip(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, server = Env(monkeypatch), Server(monkeypatch)
    env.have = True
    kk.install(**where(tmp_path, env))
    assert env.calls == [] and kk.installed(tmp_path / "models")


# ------------------------------------------------------------------ verification
def test_a_wrong_download_is_refused_deleted_and_never_marked_installed(monkeypatch, tmp_path):
    pin(monkeypatch)
    env = Env(monkeypatch)
    Server(monkeypatch, blobs={kk.MODEL: MODEL_BYTES[:-1] + b"X", kk.VOICES: VOICES_BYTES})   # same size, one byte off
    with pytest.raises(kk.InstallError, match="checksum"):
        kk.install(**where(tmp_path, env))
    d = kk.model_dir(tmp_path / "models")
    assert not kk.installed(tmp_path / "models") and not (d / ".installed").exists()
    assert not list(d.glob("*.onnx*")) and not list(d.glob("*.part"))                # nothing corrupt is kept


def test_a_changed_pin_is_refused_even_when_the_file_arrives_whole(monkeypatch, tmp_path):
    pin(monkeypatch)
    monkeypatch.setitem(kk.SHA256, kk.VOICES, hashlib.sha256(b"something else").hexdigest())
    Server(monkeypatch)
    with pytest.raises(kk.InstallError, match="checksum"):
        kk.install(**where(tmp_path, Env(monkeypatch)))
    assert not (kk.model_dir(tmp_path / "models") / kk.VOICES).exists()
    assert not kk.installed(tmp_path / "models")


def test_a_file_that_was_kept_is_checked_again_before_it_is_trusted(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, server = Env(monkeypatch), Server(monkeypatch)
    d = kk.model_dir(tmp_path / "models")
    d.mkdir(parents=True)
    (d / kk.MODEL).write_bytes(MODEL_BYTES)                          # good: kept, not fetched again
    (d / kk.VOICES).write_bytes(b"x" * len(VOICES_BYTES))            # right size, wrong content: replaced
    kk.install(**where(tmp_path, env))
    assert server.requests == [(kk.VOICES, 0)]
    assert (d / kk.VOICES).read_bytes() == VOICES_BYTES


def test_installed_needs_the_marker_the_sizes_and_the_package(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    models = tmp_path / "models"
    d = kk.model_dir(models)
    assert kk.installed(models)
    env.have = False
    assert not kk.installed(models) and kk.files_installed(models)   # the packages went missing
    env.have = True
    (d / kk.VOICES).write_bytes(b"short")
    assert not kk.installed(models)
    (d / kk.VOICES).write_bytes(VOICES_BYTES)
    (d / ".installed").unlink()
    assert not kk.installed(models)


# ------------------------------------------------------------------ resume
def test_a_stopped_download_carries_on_from_the_part_file(monkeypatch, tmp_path):
    pin(monkeypatch)
    env = Env(monkeypatch)
    monkeypatch.setattr(kk, "CHUNK", 64)
    server = Server(monkeypatch, fail_after=3)                       # the connection drops after 3 chunks (192 bytes)
    with pytest.raises(kk.InstallError, match="Try Install again"):
        kk.install(**where(tmp_path, env))
    d = kk.model_dir(tmp_path / "models")
    assert (d / (kk.MODEL + ".part")).stat().st_size == 192 and not (d / kk.MODEL).exists()
    assert not kk.installed(tmp_path / "models")
    server.fail_after = None
    r = kk.install(**where(tmp_path, env))
    assert r["ok"] and kk.installed(tmp_path / "models")
    assert server.requests == [(kk.MODEL, 0), (kk.MODEL, 192), (kk.VOICES, 0)]     # asked for the rest only
    assert len(env.calls) == 1                                                      # and pip didn't run twice
    assert (d / kk.MODEL).read_bytes() == MODEL_BYTES


def test_a_server_that_ignores_range_restarts_cleanly(monkeypatch, tmp_path):
    pin(monkeypatch)
    d = kk.model_dir(tmp_path / "models")
    d.mkdir(parents=True)
    (d / (kk.MODEL + ".part")).write_bytes(MODEL_BYTES[:100])
    server = Server(monkeypatch, honor_range=False)
    kk.install(**where(tmp_path, Env(monkeypatch)))
    assert server.requests[0] == (kk.MODEL, 100) and (d / kk.MODEL).read_bytes() == MODEL_BYTES


def test_a_range_answer_for_the_wrong_offset_is_not_spliced_in(monkeypatch, tmp_path):
    pin(monkeypatch)
    d = kk.model_dir(tmp_path / "models")
    d.mkdir(parents=True)
    (d / (kk.MODEL + ".part")).write_bytes(MODEL_BYTES[:100])
    Server(monkeypatch, content_range_start=7)                       # claims to start at 7, sends from 100
    with pytest.raises(kk.InstallError, match="checksum"):           # the splice would be wrong: caught by the hash
        kk.install(**where(tmp_path, Env(monkeypatch)))
    assert not (d / kk.MODEL).exists() and not (d / (kk.MODEL + ".part")).exists()


def test_a_part_file_that_is_too_big_is_discarded(monkeypatch, tmp_path):
    pin(monkeypatch)
    d = kk.model_dir(tmp_path / "models")
    d.mkdir(parents=True)
    (d / (kk.MODEL + ".part")).write_bytes(b"z" * 5000)
    server = Server(monkeypatch)
    kk.install(**where(tmp_path, Env(monkeypatch)))
    assert server.requests[0] == (kk.MODEL, 0)


# ------------------------------------------------------------------ pip trouble, the venv, hosts
def test_pip_failing_stops_before_any_download(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, server = Env(monkeypatch, pip_code=1), Server(monkeypatch)
    with pytest.raises(kk.InstallError, match="speech packages couldn't be installed"):
        kk.install(**where(tmp_path, env))
    assert server.requests == [] and not kk.installed(tmp_path / "models")


def test_pip_that_succeeds_but_leaves_nothing_importable_is_an_error(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, server = Env(monkeypatch), Server(monkeypatch)
    monkeypatch.setattr(kk, "package_installed", lambda: False)
    with pytest.raises(kk.InstallError, match="can't load them"):
        kk.install(**where(tmp_path, env))
    assert server.requests == []


def test_only_ever_installs_into_the_venv_inside_the_connor_folder(monkeypatch):
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)              # not a venv at all
    with pytest.raises(kk.InstallError, match="own Python folder"):
        kk.venv_python()
    monkeypatch.setattr(sys, "prefix", "C:\\Some\\Other\\Python")     # a venv, but not Connor's
    monkeypatch.setattr(sys, "base_prefix", "C:\\Base")
    with pytest.raises(kk.InstallError, match="inside the Connor folder"):
        kk.venv_python()
    monkeypatch.setattr(sys, "prefix", str(kk.paths.ROOT / "core" / ".venv"))
    assert kk.venv_python() == sys.executable


@pytest.mark.parametrize("url", ["http://github.com/x/y", "https://example.com/x", "https://github.com.evil.example/x",
                                 "ftp://github.com/x"])
def test_only_https_from_github(url):
    with pytest.raises(kk.InstallError):
        kk._check_url(url)


def test_redirects_may_only_go_to_githubs_asset_host_over_https():
    kk._check_url("https://github.com/thewh1teagle/x")
    kk._check_url("https://release-assets.githubusercontent.com/abc", redirect=True)
    for bad in ("http://release-assets.githubusercontent.com/abc", "https://evil.example/abc",
                "https://githubusercontent.com.evil.example/abc"):
        with pytest.raises(kk.InstallError):
            kk._check_url(bad, redirect=True)
    with pytest.raises(kk.InstallError):                              # an asset host is no way to start
        kk._check_url("https://release-assets.githubusercontent.com/abc")
    h = kk._Redirects()
    req = types.SimpleNamespace(full_url="https://github.com/a", headers={}, data=None, origin_req_host="github.com",
                                unverifiable=False, get_method=lambda: "GET")
    with pytest.raises(kk.InstallError):
        h.redirect_request(req, None, 302, "Found", {}, "https://evil.example/file")


# ------------------------------------------------------------------ remove
def test_remove_deletes_the_files_and_only_the_packages_it_added(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    env.calls.clear()
    r = kk.uninstall(**where(tmp_path, env))
    assert r == {"ok": True, "removed": True, "packages_left": False}
    assert not kk.model_dir(tmp_path / "models").exists() and not kk.installed(tmp_path / "models")
    (argv, _), = env.calls
    assert argv[3:5] == ["uninstall", "--isolated"] and "-y" in argv
    assert sorted(a for a in argv if a in ("kokoro-onnx", "espeakng-loader", "phonemizer", "dlinfo")) == \
        ["dlinfo", "espeakng-loader", "kokoro-onnx", "phonemizer"]
    assert "numpy" not in argv and "onnxruntime" not in argv           # it was there before: stays


def test_remove_never_uninstalls_what_the_marker_does_not_list(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch), Server(monkeypatch)
    env.have = True                                                     # installed by hand, not by this installer
    kk.install(**where(tmp_path, env))
    marker = kk.model_dir(tmp_path / "models") / ".installed"
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["packages"] == []
    data["packages"] = ["numpy; rm -rf", "Bad Name", "../x"]            # a damaged marker can't name arbitrary things
    marker.write_text(json.dumps(data), encoding="utf-8")
    env.calls.clear()
    kk.uninstall(**where(tmp_path, env))
    assert env.calls == []                                              # nothing valid to uninstall


def test_remove_when_pip_cannot_still_removes_the_files_and_says_so(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch, uninstall_code=1), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    stages = []
    r = kk.uninstall(progress=stages.append, **where(tmp_path, env))
    d = kk.model_dir(tmp_path / "models")
    assert r["packages_left"] is True and not kk.installed(tmp_path / "models")
    assert [p.name for p in d.iterdir()] == [".installed"]               # the files are gone; only the list of packages stays
    assert "couldn't be removed" in stages[-1]["message"] and "installing again uses them" in stages[-1]["message"]
    assert "packages Kokoro added" in stages[-1]["message"] and "small speech" not in stages[-1]["message"]


def test_remove_with_a_file_in_use_says_so_in_plain_words(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    monkeypatch.setattr(kk.shutil, "rmtree", lambda p: (_ for _ in ()).throw(PermissionError("in use")))
    with pytest.raises(kk.InstallError, match="in use"):
        kk.uninstall(**where(tmp_path, env))


def test_user_facing_messages_name_no_files_and_no_codes(monkeypatch, tmp_path):
    pin(monkeypatch)
    msgs = []
    env = Env(monkeypatch, pip_code=1)
    with pytest.raises(kk.InstallError) as e:                           # pip fails
        kk.install(progress=lambda d: msgs.append(d["message"]), **where(tmp_path, env))
    msgs.append(str(e.value))
    Server(monkeypatch, blobs={kk.MODEL: b"?" * len(MODEL_BYTES), kk.VOICES: VOICES_BYTES})
    env.pip_code = 0
    with pytest.raises(kk.InstallError) as e:
        kk.install(progress=lambda d: msgs.append(d["message"]), **where(tmp_path, env))
    msgs.append(str(e.value))
    for m in msgs:
        assert ".onnx" not in m and ".bin" not in m and ".part" not in m and "exit code" not in m, m


def test_the_command_line_reports_failure_with_exit_code_1(monkeypatch, capsys):
    pin(monkeypatch, hashes=False)
    assert kk.main([]) == 1
    assert "can't check" in capsys.readouterr().err


# ------------------------------------------------------------------ no pip config, whatever the machine has
def test_pip_never_reads_a_pip_config_file_on_install_or_remove(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    kk.uninstall(**where(tmp_path, env))
    assert len(env.calls) == 2
    for argv, penv in env.calls:
        assert "--isolated" in argv and penv["PIP_CONFIG_FILE"] == os.devnull


def test_the_pip_config_variable_of_the_machine_is_overridden_not_inherited(monkeypatch):
    """What _run_pip hands to the child: the machine's PIP_CONFIG_FILE is replaced by the null device."""
    from connor import winproc
    monkeypatch.setenv("PIP_CONFIG_FILE", r"C:\ProgramData\pip\evil.ini")
    assert winproc.child_env({"PIP_CONFIG_FILE": os.devnull})["PIP_CONFIG_FILE"] == os.devnull


# ------------------------------------------------------------------ pip may add packages, never change one
def test_pip_gets_a_constraints_file_pinning_every_installed_package(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch), Server(monkeypatch)
    env.others.append(FakeDist("Some_Thing.X", "1.2.3+cpu"))
    env.others.append(FakeDist("legacy-version", "1.0-beta-final"))           # not a version pip would accept: left out
    kk.install(**where(tmp_path, env))
    (argv, _), = env.calls
    assert argv[argv.index("-c") + 1].endswith("constraints.txt") and "kokoro-pip" in argv[argv.index("-c") + 1]
    pins = env.pins.split()
    assert "numpy==2.4.6" in pins and "onnxruntime==1.31.1" in pins and "some-thing-x==1.2.3+cpu" in pins
    assert not any(p.startswith(("legacy", "kokoro", "espeakng")) for p in pins)   # new, or pinned by the install
    assert not (tmp_path / "tools" / "_downloads" / "kokoro-pip").exists()


def test_the_install_is_refused_when_pip_would_have_to_change_a_package_connor_uses(monkeypatch, tmp_path):
    pin(monkeypatch)
    env = Env(monkeypatch, pip_code=1, says=[
        "ERROR: Cannot install kokoro-onnx==0.6.1 and numpy==1.26.4 because these package versions have conflicting dependencies.",
        "The conflict is caused by:", "    The user requested numpy==1.26.4",
        "ERROR: ResolutionImpossible: for help visit https://pip.pypa.io/en/latest/topics/dependency-resolution/"])
    server = Server(monkeypatch)
    msgs = []
    with pytest.raises(kk.InstallError) as e:
        kk.install(progress=lambda d: msgs.append(d["message"]), **where(tmp_path, env))
    assert str(e.value) == ("Kokoro needs newer versions of packages Connor already uses. "
                            "Update Connor, then try again.")
    assert "internet" not in str(e.value)
    assert server.requests == [] and not kk.installed(tmp_path / "models")
    env.says, env.pip_code = ["ERROR: No matching distribution found for kokoro-onnx==0.6.1"], 1      # a plain failure
    with pytest.raises(kk.InstallError, match="internet connection"):
        kk.install(**where(tmp_path, env))


# ------------------------------------------------------------------ Python too new
def test_a_python_kokoro_cannot_run_on_is_refused_before_anything_is_touched(monkeypatch, tmp_path):
    pin(monkeypatch, hashes=False)                                      # not pinned either: the Python is said first
    env, server = Env(monkeypatch), Server(monkeypatch)
    monkeypatch.setattr(kk, "sys", types.SimpleNamespace(version_info=(3, 14, 0, "final", 0)))
    assert not kk.python_ok()
    with pytest.raises(kk.InstallError) as e:
        kk.install(**where(tmp_path, env))
    assert str(e.value) == "Kokoro doesn't run on this version of Python yet. Connor's other voices still work."
    pin(monkeypatch)
    with pytest.raises(kk.InstallError, match="version of Python"):
        kk.install(**where(tmp_path, env))
    assert env.calls == [] and server.requests == []                    # no pip, no download
    assert not (tmp_path / "models").exists() and not (tmp_path / "tools").exists()     # no disk check either
    monkeypatch.setattr(kk, "sys", types.SimpleNamespace(version_info=(3, 13, 9, "final", 0)))
    assert kk.python_ok()
    monkeypatch.setattr(kk, "sys", types.SimpleNamespace(version_info=(3, 15, 0, "final", 0)))
    assert not kk.python_ok()


# ------------------------------------------------------------------ remove keeps what something else needs
def test_remove_keeps_a_package_another_installed_one_still_needs(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch), Server(monkeypatch)
    env.added.append(FakeDist("regex", "2026.1.1"))
    env.added.append(FakeDist("joblib", "1.5.0"))
    kk.install(**where(tmp_path, env))
    marker = kk.model_dir(tmp_path / "models") / ".installed"
    assert "regex" in json.loads(marker.read_text(encoding="utf-8"))["packages"]
    # something else (not Kokoro's) needs regex; it asks for joblib only as an optional extra
    env.others.append(FakeDist("tokenizer-thing", requires=["Regex>=2020.1; python_version >= '3.8'", 'joblib; extra == "fast"']))
    env.calls.clear()
    r = kk.uninstall(**where(tmp_path, env))
    (argv, _), = env.calls
    assert r["packages_left"] is False
    assert "regex" not in argv                                          # kept, and the others go
    assert sorted(a for a in argv[argv.index("-y") + 1:]) == ["dlinfo", "espeakng-loader", "joblib", "kokoro-onnx", "phonemizer"]


def test_remove_keeps_what_a_kept_package_needs_in_turn(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    env.others.append(FakeDist("other-app", requires=["phonemizer"]))            # needs phonemizer, which needs dlinfo
    env.calls.clear()
    kk.uninstall(**where(tmp_path, env))
    (argv, _), = env.calls
    assert argv[argv.index("-y") + 1:] == ["espeakng-loader", "kokoro-onnx"]


def test_remove_with_everything_still_needed_runs_no_pip(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    env.others.append(FakeDist("other-app", requires=["kokoro-onnx", "espeakng-loader", "phonemizer"]))
    env.calls.clear()
    r = kk.uninstall(**where(tmp_path, env))
    assert env.calls == [] and r == {"ok": True, "removed": True, "packages_left": False}
    assert not kk.model_dir(tmp_path / "models").exists()


# ------------------------------------------------------------------ a failed remove keeps the list
def test_a_failed_remove_keeps_the_list_so_the_next_remove_can_try_again(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, server = Env(monkeypatch, uninstall_code=1), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    env.calls.clear()
    r = kk.uninstall(**where(tmp_path, env))
    assert r["packages_left"] is True
    d = kk.model_dir(tmp_path / "models")
    assert sorted(p.name for p in d.iterdir()) == [".installed"]                  # the files are gone, the list is not
    assert json.loads((d / ".installed").read_text(encoding="utf-8")) == {
        "packages": ["dlinfo", "espeakng-loader", "kokoro-onnx", "phonemizer"]}
    assert not kk.installed(tmp_path / "models") and not kk.files_installed(tmp_path / "models")
    env.uninstall_code = 0                                                        # the library is no longer loaded
    kk.install(**where(tmp_path, env))                                            # install again: the packages are there
    assert [a[0][3] for a in env.calls] == ["uninstall"]                          # ...so no pip for them
    assert kk.installed(tmp_path / "models")
    env.calls.clear()
    r = kk.uninstall(**where(tmp_path, env))
    (argv, _), = env.calls
    assert argv[argv.index("-y") + 1:] == ["dlinfo", "espeakng-loader", "kokoro-onnx", "phonemizer"]
    assert r["packages_left"] is False and not d.exists()


def test_a_failed_remove_lists_only_the_packages_still_there(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch, uninstall_code=1), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    env.fails_after_removing = ("dlinfo", "kokoro-onnx")                          # pip got this far before it failed
    kk.uninstall(**where(tmp_path, env))
    d = kk.model_dir(tmp_path / "models")
    assert json.loads((d / ".installed").read_text(encoding="utf-8"))["packages"] == ["espeakng-loader", "phonemizer"]


def test_a_failed_remove_with_nothing_left_leaves_no_folder_behind(monkeypatch, tmp_path):
    pin(monkeypatch)
    env, _ = Env(monkeypatch, uninstall_code=1), Server(monkeypatch)
    kk.install(**where(tmp_path, env))
    env.fails_after_removing = ("dlinfo", "kokoro-onnx", "espeakng-loader", "phonemizer")
    kk.uninstall(**where(tmp_path, env))
    assert not kk.model_dir(tmp_path / "models").exists()
