"""conftest's download guard: nothing in a test run may fetch a model."""
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import huggingface_hub
import pytest
from huggingface_hub import constants

CORE = Path(__file__).resolve().parents[1]
MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
OFFLINE_AT_COLLECTION = constants.is_offline_mode()      # read while collecting, before any test hook has run


@pytest.fixture
def expected(download_guard):
    """This test provokes refusals: they're taken off the list, so they don't fail it."""
    before = len(download_guard.refused)

    def take() -> list[str]:
        got = download_guard.refused[before:]
        del download_guard.refused[before:]
        return got

    yield take
    take()


def test_the_hub_is_offline():
    assert OFFLINE_AT_COLLECTION and constants.is_offline_mode() and os.environ["HF_HUB_OFFLINE"] == "1"


def test_a_whisper_model_that_may_download_is_refused_by_name(tmp_path, download_guard, expected):
    from faster_whisper import WhisperModel

    with pytest.raises(download_guard.Refused, match="without local_files_only=True"):
        WhisperModel("large-v3-turbo", device="cpu", download_root=str(tmp_path))
    got = expected()
    assert len(got) == 1 and MODEL in got[0]
    assert got[0].startswith("tests/test_no_downloads.py::test_a_whisper_model_that_may_download_is_refused_by_name")
    assert list(tmp_path.iterdir()) == []


def test_local_files_only_is_let_through(tmp_path, expected):
    with pytest.raises(Exception) as e:           # nothing there: the Hub's own "not cached" error, not the guard's
        huggingface_hub.snapshot_download(MODEL, cache_dir=tmp_path, local_files_only=True)
    assert "LocalEntryNotFound" in type(e.value).__name__ and expected() == []


def test_the_other_ways_in_are_refused(download_guard, expected):
    with pytest.raises(download_guard.Refused):
        huggingface_hub.hf_hub_download(MODEL, "config.json")
    for host in ("huggingface.co", "cdn-lfs.hf.co", "github.com", "objects.githubusercontent.com"):
        with pytest.raises(socket.gaierror):
            socket.getaddrinfo(host, 443)
    assert len(expected()) == 5
    assert not download_guard.is_model_host("example.com") and not download_guard.is_model_host("nothf.co")


def child_pytest(cwd, *args, **env):
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "-p", "no:cacheprovider", *args],
                          cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True, timeout=240,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def test_a_swallowed_refusal_still_fails_its_test_and_live_keeps_the_network(tmp_path):
    shutil.copy(CORE / "tests" / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = live: network\n", encoding="utf-8")
    (tmp_path / "test_child.py").write_text(f"""import contextlib
import huggingface_hub, pytest
from huggingface_hub import constants

def test_swallows():                       # what VoiceService does with a failed load
    with contextlib.suppress(Exception):
        huggingface_hub.snapshot_download({MODEL!r})

@pytest.mark.live
def test_live(download_guard):             # asks only; downloads nothing
    assert download_guard.live and not constants.is_offline_mode()

def test_offline_again_after_a_live_one():
    assert constants.is_offline_mode()
""", encoding="utf-8")
    r = child_pytest(tmp_path, "--basetemp", str(tmp_path / "bt"), PYTHONPATH=str(CORE))
    assert r.returncode == 1, r.stdout[-2000:] + r.stderr[-2000:]
    assert "3 passed, 1 error" in r.stdout and "test_child.py::test_swallows: snapshot_download(" in r.stdout


def test_collecting_the_whole_suite_never_reaches_for_the_hub():
    r = child_pytest(CORE, "--collect-only", "-m", "not live", HF_HUB_OFFLINE="0")    # conftest puts it offline itself
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    assert "download guard: 0 refused" in r.stdout
