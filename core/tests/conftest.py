"""Suite-wide pytest hooks.

On Windows, native libraries used across the suite (comtypes/UI Automation,
keyboard hooks, CUDA/ctranslate2, PortAudio) can crash during interpreter
finalization (0xC000041D) *after* every test has passed. The core process avoids
this with os._exit (see connor/__main__.py); the test run does the same once
pytest has finished reporting, preserving the real exit status.

No test downloads a model (one Whisper download is 1.6 GB, per test, into its temp folder). Three layers, off only
for a `live` test: the Hub is put offline, a huggingface_hub download without local_files_only=True is refused
(which is what a WhisperModel built without it does), and so is looking up a host that models come from. A refusal
fails the test that was running, by name, even where the product code swallows the error.
"""
import functools
import os
import socket
import sys

# Set before anything imports huggingface_hub, which reads it once. Child processes (engine workers) inherit it.
os.environ["HF_HUB_OFFLINE"] = "1"

# (Discord: there is no code path that drives the user's own Discord window any more -
# sends only go through the background bridge, whose tests use a fake UI tree.)

import huggingface_hub  # noqa: E402
import pytest  # noqa: E402
from huggingface_hub import _snapshot_download, constants as hf_constants, file_download  # noqa: E402

_status = {"code": 0}


class DownloadInATest(RuntimeError):
    pass


class DownloadGuard:
    """What was refused, as "<test>: <what>"."""

    MODEL_HOSTS = ("huggingface.co", "hf.co", "github.com", "githubusercontent.com")     # where the installers fetch from
    Refused = DownloadInATest

    def __init__(self):
        self.refused: list[str] = []
        self.reported = 0                   # how many of them have failed something
        self.test = "collection"
        self.live = False

    def refuse(self, what: str) -> str:
        msg = f"{self.test}: {what}"
        self.refused.append(msg)
        return msg

    def unreported(self) -> list[str]:
        new, self.reported = self.refused[self.reported:], len(self.refused)
        return new

    def is_model_host(self, host) -> bool:
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        host = str(host or "").lower().rstrip(".")
        return any(host == h or host.endswith("." + h) for h in self.MODEL_HOSTS)


_guard = DownloadGuard()


def _local_files_only(real):
    @functools.wraps(real)
    def guarded(*args, **kwargs):
        if not (_guard.live or kwargs.get("local_files_only")):
            repo = args[0] if args else kwargs.get("repo_id")
            raise DownloadInATest(_guard.refuse(f"{real.__name__}({repo!r}) without local_files_only=True"))
        return real(*args, **kwargs)

    return guarded


for _name, _module in (("snapshot_download", _snapshot_download), ("hf_hub_download", file_download)):
    _guarded = _local_files_only(getattr(_module, _name))
    setattr(_module, _name, _guarded)
    setattr(huggingface_hub, _name, _guarded)

_getaddrinfo = socket.getaddrinfo


def _no_model_hosts(host, *args, **kwargs):
    if not _guard.live and _guard.is_model_host(host):
        raise socket.gaierror(socket.EAI_NONAME, _guard.refuse(f"looked up {host}"))
    return _getaddrinfo(host, *args, **kwargs)


socket.getaddrinfo = _no_model_hosts


@pytest.fixture
def download_guard():
    return _guard


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    """A `live` test gets the network back; every other test is named if it reaches for a download."""
    _guard.test, _guard.live = item.nodeid, item.get_closest_marker("live") is not None
    if _guard.live:
        hf_constants.HF_HUB_OFFLINE = False
        os.environ.pop("HF_HUB_OFFLINE", None)
    try:
        return (yield)
    finally:
        _guard.test, _guard.live = "between tests", False
        hf_constants.HF_HUB_OFFLINE = True
        os.environ["HF_HUB_OFFLINE"] = "1"


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item):
    """Checked after every fixture is gone, so a load still running in a thread is over too."""
    result = yield
    new = _guard.unreported()
    if new:
        pytest.fail("a test must not download anything:\n" + "\n".join(new), pytrace=False)
    return result


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_line(f"download guard: {len(_guard.refused)} refused")
    for msg in _guard.unreported():         # at collection, or from a thread that outlived its test
        terminalreporter.write_line(f"download guard: {msg}", red=True)
        _status["late"] = True


@pytest.fixture(autouse=True)
def _no_real_credential_listing(monkeypatch):
    """Tests never enumerate the user's Windows Credential Manager (tests that need stored
    secrets patch connor.secrets.stored_names themselves)."""
    from connor import secrets
    monkeypatch.setattr(secrets, "stored_names", lambda: [])


@pytest.fixture(autouse=True)
def _provider_state_stays_in_the_test(monkeypatch, tmp_path_factory):
    """Model lists and what a Core bound stay out of other tests, and the running app's cached lists
    in data\\llm_models.json stay out of every test: a model's own entry decides what it can do."""
    from connor import llm, provider_models
    monkeypatch.setattr(provider_models, "_cache_file", tmp_path_factory.getbasetemp() / "no_llm_models.json")
    monkeypatch.setattr(provider_models, "_cache", {"models": {}, "tests": {}})
    monkeypatch.setattr(llm, "_settings", None)


@pytest.fixture(autouse=True)
def _no_real_local_voices(monkeypatch, request):
    """The Windows voices are always there and Kokoro may be installed in this very folder, so a test that
    feeds a reply to a real VoiceService would speak through the speakers. Neither is available unless the
    test builds its own (SapiTTS tests mark themselves `real_sapi`; Kokoro tests pass their own `models`)."""
    from connor.voice import kokoro_install, tts_sapi
    if not request.node.get_closest_marker("real_sapi"):
        monkeypatch.setattr(tts_sapi.SapiTTS, "available", lambda self: False)
    for name in ("installed", "files_installed"):
        real = getattr(kokoro_install, name)
        monkeypatch.setattr(kokoro_install, name,
                            lambda models=None, real=real: real(models) if models is not None else False)


def _hiding_unless_asked_about(real):
    """`installed()` with nothing to look at says no; with a folder or a `models`/`tools` of the test's own it asks the real one."""
    def hidden(*a, **k):
        return hidden.real(*a, **k) if any(x is not None for x in (*a, *k.values())) else False

    hidden.real = real                          # tests/voice/test_character_voices.py swaps it to see which calls reach it
    return hidden


@pytest.fixture(autouse=True)
def _no_real_character_voices(monkeypatch, tmp_path_factory):
    """The character engines (Pocket, GPT-SoVITS) may be installed in this very folder, and the owner's imported
    voices sit in data/voices: a test that feeds a reply to a real VoiceService would start an engine, load a
    model or speak. Neither engine is installed unless the test passes its own folder, and the voice folder is an
    empty one of the test's own (voicepack tests, and tests that put a voice there, point it themselves)."""
    import importlib

    from connor.voice import voicepack
    monkeypatch.setattr(voicepack, "voices_dir", lambda d=tmp_path_factory.mktemp("no_voices"): d)
    for modname in ("pocket_install", "gptsovits_install"):       # built by their own chunks: skipped until they exist
        try:
            mod = importlib.import_module(f"connor.voice.{modname}")
        except ModuleNotFoundError:
            continue
        real = getattr(mod, "installed", None)
        if real is None:
            continue

        monkeypatch.setattr(mod, "installed", _hiding_unless_asked_about(real))


@pytest.fixture(autouse=True)
def _installs_are_not_this_pcs(monkeypatch, tmp_path_factory):
    """What is installed in this very folder (tools/pocket-tts, tools/gpt-sovits, models/kokoro, ...) and what
    the running app keeps in data/ must not change a test's result, and no test may write there: tools, models
    and data are empty folders of the test's own. A test that wants an install builds one under its own
    tmp_path and passes it (`models=`/`tools=`) or patches paths itself, which wins over this."""
    from connor import paths
    base = tmp_path_factory.mktemp("no_installs")
    monkeypatch.setattr(paths, "TOOLS", base / "tools")
    monkeypatch.setattr(paths, "MODELS", base / "models")
    monkeypatch.setattr(paths, "DATA", base / "data")


def pytest_sessionfinish(session, exitstatus):
    _status["code"] = int(exitstatus)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_status["code"] or int(_status.get("late", False)))
