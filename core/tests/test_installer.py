"""The Windows installer (installer\\connor.iss, installer\\install-core.cmd) and the release script's side of it.
Nothing here builds or runs Setup (that needs Inno Setup and the network): the facts that must not drift are checked
against the real files, and install-core.cmd is run for real against a stand-in for uv.exe."""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import time

import pytest

from connor import paths

ROOT = paths.ROOT
ISS = (ROOT / "installer" / "connor.iss").read_text(encoding="utf-8")
CMD = ROOT / "installer" / "install-core.cmd"


def _release():
    spec = importlib.util.spec_from_file_location("release_script", ROOT / "scripts" / "dev" / "release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_installer_sources_never_ship_in_the_zip():
    release = _release()
    assert "installer" in release.DEV_ONLY_PATHS
    assert ":(exclude)installer" in release.archive_args("0.0.0")


def test_the_checks_over_the_installers_files_flag_what_never_ships_except_electron(capsys):
    release = _release()
    pre = "Connor-1.0.0/"
    names = [pre + "README.md", pre + "app/node_modules/electron/dist/electron.exe", pre + "data/settings.json",
             pre + "core/.venv/pyvenv.cfg", pre + "app/node_modules/other/index.js"]
    release.report(names, lambda n: b"", "1.0.0", "installer", release.INSTALLER_ALLOWED)
    out = capsys.readouterr().out
    flagged = re.search(r"paths that should never ship: (\[.*\])", out).group(1)
    assert "data/settings.json" in flagged and ".venv" in flagged and "other/index.js" in flagged
    assert "electron.exe" not in flagged


def test_the_checks_over_the_installers_files_find_a_key(capsys):
    release = _release()
    key = "sk-ant-api03-" + "A" * 50
    release.report(["Connor-1.0.0/runtime/x.txt"], lambda n: key.encode(), "1.0.0", "installer", release.INSTALLER_ALLOWED)
    assert "Connor-1.0.0/runtime/x.txt" in re.search(r"real-looking keys: (\[.*\])", capsys.readouterr().out).group(1)


def test_setup_is_per_user_keeps_one_app_id_and_the_test_build_has_its_own():
    real = re.search(r'#else\s+#define AppGuid "(\{\{[0-9A-F-]+\})"', ISS).group(1)
    test = re.search(r'#ifdef TestBuild\s+#define AppGuid "(\{\{[0-9A-F-]+\})"', ISS).group(1)
    assert real != test and re.fullmatch(r"\{\{[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}\}", real)
    assert "AppId={#AppGuid}" in ISS
    assert re.search(r"^PrivilegesRequired=lowest$", ISS, re.M)
    assert re.search(r"^DefaultDirName=\{localappdata\}\\Programs\\", ISS, re.M)
    # the test build must not share the real shortcut, folder or file name
    assert '#define AppTitle "Connor installer test"' in ISS and '#define AppDirName "Connor-installer-test"' in ISS
    assert '#define OutName "Connor-Setup-" + AppVer + "-test"' in ISS


def test_setup_turns_redirection_guard_off_because_uv_makes_a_junction():
    """With it on, a child of Setup can't follow the junction uv makes for Python (os error 448, seen for real)."""
    assert re.search(r"^RedirectionGuard=no$", ISS, re.M)


def test_an_upgrade_keeps_your_things_and_the_uninstall_asks_before_deleting_them():
    install_delete = re.findall(r"^Type: filesandordirs; Name: \"\{app\}\\([^\"]+)\"", ISS, re.M)
    assert install_delete and not [d for d in install_delete if re.match(r"(data|models|tools|modules|core\\\.venv|runtime)", d)]
    for kept in ("data", "models", "tools", "modules", "modules-dev"):
        assert f"CompareText(Name, '{kept}') = 0" in ISS
    assert "Also delete your settings, voices, memory and models?" in ISS
    assert re.search(r"MB_YESNO or MB_DEFBUTTON2", ISS)          # the default answer is No
    assert "Flags: uninsneveruninstall" in ISS and ISS.count("uninsneveruninstall") == 2


def _uninstall_code():
    return ISS[ISS.index("procedure CurUninstallStepChanged"):]


def test_uninstall_deletes_connors_own_entries_by_name_and_never_sweeps_the_folder():
    """Setup can be pointed at a folder that holds other things: the uninstaller must not wildcard over it."""
    assert "RemoveAllExceptKept" not in ISS
    code = _uninstall_code()
    assert "DelTree(AppDir" not in code and "FindFirst" not in code            # no whole-folder delete or sweep
    own = ISS[ISS.index("procedure RemoveProgram"):ISS.index("procedure CurUninstallStepChanged")]
    for name in ("core", "runtime", "app", "scripts", "docs", "vr"):
        assert f"DelOwn(AppDir, '{name}')" in own
    assert "install.log" in own
    everything = code[code.index("if Everything then"):]
    for name in ("data", "models", "tools", "modules", "modules-dev"):
        assert f"DelOwn(AppDir, '{name}')" in everything and f"DelOwn(AppDir, '{name}')" not in own
    assert "RemoveDir(AppDir)" in code and "RemoveProgram(AppDir)" in code


def test_setup_refuses_a_folder_that_holds_other_files_unless_it_is_a_connor_folder():
    assert re.search(r"function NextButtonClick.*?CurPageID = wpSelectDir.*?FolderProblem\(WizardDirValue\)", ISS, re.S)
    init = ISS[ISS.index("function InitializeSetup"):ISS.index("procedure InitializeWizard")]
    assert "if not WizardSilent then" in init and "FolderProblem(Dir)" in init and "{param:DIR|}" in init   # silent /DIR=
    assert "Result := False" in init and "refused.txt" in init
    check = ISS[ISS.index("function FolderProblem"):ISS.index("function NextButtonClick")]
    assert "unins000.exe" in check and "core\\connor\\__init__.py" in check and "not IsKept(R.Name)" in check
    # unins000.exe is every Inno-installed app's uninstaller: on its own it must never make a folder count as Connor's
    assert "FileExists(Dir + '\\unins000.exe') or" not in check
    assert "(FileExists(Dir + '\\unins000.exe') and FileExists(Dir + '\\runtime\\install-core.cmd'))" in check
    assert "that are not Connor" in check


def test_a_silent_setup_or_uninstall_can_never_show_a_box():
    """/VERYSILENT /SUPPRESSMSGBOXES still shows an error returned from PrepareToInstall (seen: a hung, visible box)."""
    for hook in ("PrepareToInstall", "CheckPassword", "CheckSerial", "NeedRestart"):    # events whose errors Inno boxes
        assert f"function {hook}" not in ISS
    init = ISS[ISS.index("function InitializeSetup"):ISS.index("procedure InitializeWizard")]
    assert "MsgBox" not in init                                         # the silent refusal is a log line and an exit code
    # the one MsgBox of Setup is the interactive folder page's
    setup_part = ISS[:ISS.index("{ ---- uninstall")]
    boxes = [m.start() for m in re.finditer(r"(?<!Suppressible)MsgBox\(", setup_part)]
    nb = ISS[ISS.index("function NextButtonClick"):ISS.index("{ A silent install")]
    assert len(boxes) == 1 and "MsgBox(Problem" in nb
    # the other box is skipped when silent
    assert re.search(r"if not WizardSilent then\s+SuppressibleMsgBox\(", setup_part)
    assert setup_part.count("SuppressibleMsgBox(") == 1
    # uninstall asks only when it is not silent
    un = _uninstall_code()
    assert re.search(r"if UninstallSilent then\s+Everything := HasSwitch\('/DELETEDATA'\)\s+else\s+Everything := MsgBox\(", un)


@pytest.mark.skipif(not os.environ.get("CONNOR_SETUP_TEST_EXE"), reason="needs the stub installer: "
                    "release.py --installer-test --out D, then CONNOR_SETUP_TEST_EXE=D\\Connor-Setup-<ver>-test.exe")
@pytest.mark.parametrize("answer", ["No", "Yes"])
def test_a_stray_file_beside_the_install_survives_uninstall_with_either_answer(tmp_path, answer):
    """Real Setup (the stub build, its own AppId and folder), silent: install, put files of yours beside it, uninstall."""
    exe, home = os.environ["CONNOR_SETUP_TEST_EXE"], tmp_path / "Connor"
    flags = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/NOICONS"]
    def run(argv, timeout=280):
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode
    stray_dir = tmp_path / "other"
    stray_dir.mkdir()
    (stray_dir / "mine.txt").write_text("mine")
    assert run([exe, *flags, f"/DIR={stray_dir}"]) != 0 and (stray_dir / "mine.txt").exists()   # refused
    assert not (stray_dir / "core").exists()
    assert run([exe, *flags, f"/DIR={home}"]) == 0
    (home / "stray.txt").write_text("mine")
    (home / "mystuff").mkdir()
    (home / "mystuff" / "notes.txt").write_text("mine")
    (home / "data" / "settings.json").write_text("{}")
    assert run([str(home / "unins000.exe"), *flags, *(["/DELETEDATA"] if answer == "Yes" else [])]) == 0
    gone = ("core", "runtime", "app", "install.log") + (("data",) if answer == "Yes" else ())
    for _ in range(60):                                  # unins000.exe hands over to a helper process that does the rest
        if not any((home / n).exists() for n in gone):
            break
        time.sleep(0.5)
    time.sleep(1)
    assert (home / "stray.txt").read_text() == "mine" and (home / "mystuff" / "notes.txt").exists()
    assert not (home / "core").exists() and not (home / "runtime").exists() and not (home / "app").exists()
    assert not (home / "install.log").exists()
    assert (home / "data" / "settings.json").exists() == (answer == "No")


def test_setup_says_what_failed_for_each_step_code_the_script_returns():
    script = CMD.read_text(encoding="utf-8")
    for code in (11, 12, 13):
        assert f'set "FAILED={code}"' in script
        assert re.search(rf"^\s+{code}: ", ISS, re.M)
    for step in ("python", "venv", "packages", "finish"):
        assert f":step_{step}" in script and f"RunCoreStep('{step}'" in ISS
    assert "install.log" in ISS and "run this Setup again" in ISS


def test_the_script_keeps_python_and_uv_inside_the_connor_folder():
    script = CMD.read_text(encoding="utf-8")
    for needle in ("UV_PYTHON_INSTALL_DIR=%ROOT%\\runtime\\python", "UV_CACHE_DIR=%ROOT%\\runtime\\uv-cache",
                   "UV_PYTHON_PREFERENCE=only-managed", "--no-bin --no-registry", "--seed", 'set "PYTHONPATH="'):
        assert needle in script, needle


@pytest.fixture
def fake_install(tmp_path):
    """An install folder with a stand-in uv.exe that always fails (whoami given arguments it rejects)."""
    if sys.platform != "win32":
        pytest.skip("Windows only")
    (tmp_path / "runtime").mkdir()
    shutil.copy(shutil.which("whoami"), tmp_path / "runtime" / "uv.exe")
    shutil.copy(CMD, tmp_path / "runtime" / "install-core.cmd")
    return tmp_path


def _run(root, step):
    r = subprocess.run(["cmd.exe", "/c", str(root / "runtime" / "install-core.cmd"), step], cwd=root, stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.returncode, (root / "install.log").read_text(encoding="utf-8", errors="replace")


@pytest.mark.parametrize("step,code", [("python", 11), ("venv", 12), ("packages", 13)])
def test_a_failed_step_returns_its_own_code_and_says_so_in_the_log(fake_install, step, code):
    rc, log = _run(fake_install, step)
    assert rc == code and "FAILED" in log and "run setup again" in log.lower()


def test_a_step_that_follows_a_failure_is_not_run_and_an_unknown_step_is_refused(fake_install):
    rc, log = _run(fake_install, "all")
    assert rc == 11 and "making core" not in log and "installing" not in log
    rc, log = _run(fake_install, "nonsense")
    assert rc == 4


def test_an_existing_venv_is_kept_and_finish_makes_data_and_models_and_drops_the_cache(fake_install):
    (fake_install / "core" / ".venv" / "Scripts").mkdir(parents=True)
    (fake_install / "core" / ".venv" / "Scripts" / "python.exe").write_bytes(b"x")
    (fake_install / "runtime" / "uv-cache").mkdir()
    (fake_install / "runtime" / "uv-cache" / "big.whl").write_bytes(b"x")
    assert _run(fake_install, "python")[0] == 0 and _run(fake_install, "venv")[0] == 0
    rc, log = _run(fake_install, "finish")
    assert rc == 0 and "keeping it" in log
    assert (fake_install / "data").is_dir() and (fake_install / "models").is_dir()
    assert not (fake_install / "runtime" / "uv-cache").exists()
    assert (fake_install / "core" / ".venv" / "Scripts" / "python.exe").exists()


def test_the_script_has_windows_line_endings_or_is_given_them_when_staged():
    """cmd.exe misreads labels in an LF-only file; the release script rewrites the staged copy to CRLF either way."""
    release = _release()
    import inspect
    assert 'replace(b"\\n", b"\\r\\n")' in inspect.getsource(release.stage_installer)
