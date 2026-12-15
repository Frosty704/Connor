"""A release zip of the committed tree (git archive: never data, models or anything untracked), then a check of
what's inside. Commit and bump the version first. Prints paths and counts, never what matched.

    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\release.py          dist\\Connor-<version>.zip
    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\release.py --out D  into folder D instead
    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\release.py --list     the same checks on what would ship, no zip written
    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\release.py --no-installer   the zip only
    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\release.py --installer-test --out D
        no zip; a stub installer, Connor-Setup-<version>-test.exe in D, for trying Setup without touching a real install
        (own AppId, name and folder, and core\\requirements.txt replaced by one small package)

After the zip it also builds dist\\Connor-Setup-<version>.exe (Inno Setup 6, installer\\connor.iss): the same files
as the zip plus the Electron runtime, uv.exe and installer\\install-core.cmd, and no Python packages (Setup
downloads those with uv). It needs Inno Setup's compiler: `winget install JRSoftware.InnoSetup -e --silent`. The same
checks run over the files it stages, and the stage folder is deleted afterwards.

Dev-only files stay out of the zip: core\\tests, core\\pytest.ini, installer\\ (the installer's own sources) and every
script in scripts\\ that isn't in SHIP_SCRIPTS (the launchers, the Parakeet / browser-speech installers and the two
scripts the app starts at run time). A new script is dev-only until it is added there; the MISSING check below
catches one that should ship.
"""
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ROOT, private_terms  # noqa: E402

# Scripts a friend's copy uses: setup / start, the installers the Voice tab runs, connor_mcp.py (Hermes starts it),
# check_module.py (the module install check), and the two the README's Developing section names.
SHIP_SCRIPTS = {"setup.cmd", "start-connor.cmd", "install-parakeet.ps1", "install-parakeet-gpu.ps1",
                "install-webspeech-browser.ps1", "connor_mcp.py", "check_module.py", "core-dev.cmd", "devclient.py"}
DEV_ONLY_PATHS = ("core/tests", "core/pytest.ini", "installer")
INSTALLER = ROOT / "installer"
# Under these the "paths that should never ship" check doesn't apply to the installer's staged files: the Electron
# runtime is what the installer adds (app\node_modules\electron\dist\ ...).
INSTALLER_ALLOWED = re.compile(r"^Connor-[^/]+/app/node_modules/electron/")
STUB_REQUIREMENTS = "six\n"                 # the stub installer's whole package list


def dev_only_scripts() -> list[str]:
    """Every tracked file directly in scripts/ that isn't shipped (scripts/dev is export-ignored already)."""
    r = subprocess.run(["git", "ls-files", "scripts"], cwd=ROOT, capture_output=True, text=True, check=True)
    files = [f for f in r.stdout.splitlines() if f.count("/") == 1]
    return sorted(f for f in files if f.split("/")[1] not in SHIP_SCRIPTS)


def archive_args(ver: str) -> list[str]:
    """git archive arguments (after the format and output) for the release tree: HEAD minus the dev-only paths."""
    excludes = [f":(exclude){p}" for p in (*DEV_ONLY_PATHS, *dev_only_scripts())]
    return [f"--prefix=Connor-{ver}/", "HEAD", "--", ".", *excludes]


def tar_files(ver: str) -> dict[str, bytes]:
    """What would ship, in memory: {path in the zip: bytes}."""
    r = subprocess.run(["git", "archive", "--format=tar", *archive_args(ver)], cwd=ROOT, capture_output=True)
    if r.returncode:
        sys.exit(r.stderr.decode("utf-8", "ignore"))
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
        return {m.name: t.extractfile(m).read() for m in t.getmembers() if m.isfile()}


def main() -> None:
    ver = re.search(r'__version__ = "([^"]+)"', (ROOT / "core/connor/__init__.py").read_text(encoding="utf-8")).group(1)
    if "--installer-test" in sys.argv:                  # the stub installer only, no zip
        dist = Path(sys.argv[sys.argv.index("--out") + 1]) if "--out" in sys.argv else ROOT / "dist" / "test"
        dist.mkdir(parents=True, exist_ok=True)
        build_installer(ver, dist, tar_files(ver), test=True)
        return
    if "--list" in sys.argv:                            # dry run: same checks, nothing written
        files = tar_files(ver)
        names, read, where = list(files), files.__getitem__, "(dry run, no zip written)"
    else:
        dist = Path(sys.argv[sys.argv.index("--out") + 1]) if "--out" in sys.argv else ROOT / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        out = dist / f"Connor-{ver}.zip"
        out.unlink(missing_ok=True)
        args = archive_args(ver)
        r = subprocess.run(["git", "archive", "--format=zip", args[0], "-o", str(out), *args[1:]], cwd=ROOT,
                           capture_output=True, text=True)
        if r.returncode:
            sys.exit(r.stderr)
        z = zipfile.ZipFile(out)
        names = [n for n in z.namelist() if not n.endswith("/")]
        read, where = z.read, f"{out.stat().st_size / 1048576:.2f} MB"
        print(out, where + ",", len(names), "files")
    if "--list" in sys.argv:
        print("Connor-" + ver, where + ",", len(names), "files")
    report(names, read, ver, "zip")
    if "--list" not in sys.argv and "--no-installer" not in sys.argv:
        build_installer(ver, dist, tar_files(ver))


def report(names: list[str], read, ver: str, what: str, allow: re.Pattern | None = None) -> None:
    """The checks on a file set (the zip's, or the installer's staged files): what is in it, and that nothing is in
    it that must never ship. `allow` exempts names from the never-ship path check (the installer's Electron runtime)."""
    print("top folders:", Counter(n.split("/")[1] for n in names).most_common())
    print("scripts that ship:", sorted(n.split("/")[-1] for n in names if re.match(r"[^/]+/scripts/[^/]+$", n)))
    print("paths that should never ship:", [n for n in names if not (allow and allow.match(n)) and re.search(
        r"/(data|models|\.venv|node_modules|\.git|dist|obs)/|/scripts/dev/|/core/tests/|/core/pytest\.ini$|/AGENTS\.md$|\.sqlite|settings\.json|runtime\.json|\.env$|\.log$", n)])
    keys = re.compile(r"sk-ant-api0\d-[A-Za-z0-9_-]{40,}|AIza[0-9A-Za-z_-]{35}|oc_sk_[A-Za-z0-9]{20,}|sk-or-[A-Za-z0-9-]{20,}")
    print("real-looking keys:", [n for n in names if keys.search(read(n).decode("utf-8", "ignore"))][:8])
    rx = private_terms()
    if rx is None:
        print(f"PRIVATE SCAN DID NOT RUN: no data/private_terms.txt. Don't send this {what} until it has.")
    else:
        print("private terms:", [n for n in names if rx.search(read(n).decode("utf-8", "ignore"))][:8])
    for must in ("README.md", "core/connor/__init__.py", "app/package.json",
                 *(f"scripts/{s}" for s in sorted(SHIP_SCRIPTS))):
        if f"Connor-{ver}/{must}" not in names:
            print("MISSING", must)


# ---- the installer (Connor-Setup-<version>.exe) ----

def find_iscc() -> str | None:
    """Inno Setup 6's command-line compiler: on PATH, or where its installer puts it (per user or for all users)."""
    found = shutil.which("ISCC")
    if found:
        return found
    for var, sub in (("LOCALAPPDATA", "Programs"), ("ProgramFiles(x86)", ""), ("ProgramFiles", "")):
        base = os.environ.get(var)
        if base:
            p = Path(base) / sub / "Inno Setup 6" / "ISCC.exe"
            if p.exists():
                return str(p)
    return None


def run_quiet(argv: list[str], cwd: Path, what: str, env: dict | None = None) -> None:
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode:
        sys.exit(f"{what} failed ({r.returncode}):\n{(r.stdout + r.stderr)[-1500:]}")


def stage_electron(files: dict[str, bytes], ver: str, dest: Path) -> None:
    """app\\node_modules\\electron with its dist\\ (what start-connor.cmd runs), from a clean `npm ci` of the committed
    package.json and package-lock.json in a scratch folder. Electron 45 fetches its binary in install.js, not in
    npm; that comes from Electron's download cache or the internet. Nothing from this machine's app\\node_modules."""
    npm, node = shutil.which("npm.cmd") or shutil.which("npm"), shutil.which("node")
    if not (npm and node):
        sys.exit("Building the installer needs Node.js on PATH (for a clean npm ci of Electron).")
    work = Path(tempfile.mkdtemp(prefix="connor-electron-"))
    try:
        for f in ("package.json", "package-lock.json"):
            (work / f).write_bytes(files[f"Connor-{ver}/app/{f}"])
        run_quiet([npm, "ci", "--no-audit", "--no-fund", "--ignore-scripts"], work, "npm ci")
        run_quiet([node, "node_modules/electron/install.js"], work, "electron install.js")
        src = work / "node_modules" / "electron"
        want = re.search(r'"version":\s*"([^"]+)"', (src / "package.json").read_text(encoding="utf-8")).group(1)
        have = (src / "dist" / "version").read_text(encoding="utf-8").strip()
        if not (src / "dist" / "electron.exe").exists() or have != want:
            sys.exit(f"Electron runtime is wrong: dist\\version {have!r}, package {want!r}")
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns("debug.log"))
        for lic in ("LICENSE", "dist/LICENSE", "dist/LICENSES.chromium.html"):
            if not (dest / lic).exists():
                sys.exit(f"Electron licence missing from the stage: {lic}")
        print(f"electron {want}: {sum(p.stat().st_size for p in dest.rglob('*') if p.is_file()) / 1048576:.0f} MB staged")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def stage_installer(ver: str, files: dict[str, bytes], stage: Path, test: bool) -> Path:
    """Writes the installer's file set into `stage`: the zip's files + Electron + runtime\\ (uv.exe and its licences,
    install-core.cmd, connor.ico). Returns the staged Connor folder."""
    shutil.rmtree(stage, ignore_errors=True)
    root = stage / f"Connor-{ver}"
    for name, data in files.items():
        p = stage / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(STUB_REQUIREMENTS.encode() if test and name.endswith("/core/requirements.txt") else data)
    stage_electron(files, ver, root / "app" / "node_modules" / "electron")
    rt = root / "runtime"
    rt.mkdir()
    venv = Path(sys.prefix) if (Path(sys.prefix) / "Scripts" / "uv.exe").exists() else ROOT / "core" / ".venv"
    uv = venv / "Scripts" / "uv.exe"
    if not uv.exists():
        sys.exit("Building the installer needs uv.exe in core\\.venv\\Scripts (it is in core\\requirements.txt).")
    shutil.copy2(uv, rt / "uv.exe")
    for lic in sorted(venv.glob("Lib/site-packages/uv-*.dist-info/licenses/LICENSE-*")):
        shutil.copy2(lic, rt / f"uv-{lic.name}.txt")
    # install-core.cmd with Windows line endings: cmd.exe can't be trusted with labels in an LF-only file.
    cmd = (INSTALLER / "install-core.cmd").read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    (rt / "install-core.cmd").write_bytes(cmd)
    from PIL import Image  # core\.venv has Pillow
    Image.open(io.BytesIO(files[f"Connor-{ver}/app/assets/icon-256.png"])).save(
        rt / "connor.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (256, 256)])
    return root


def build_installer(ver: str, dist: Path, files: dict[str, bytes], test: bool = False) -> None:
    """Stage, check and compile dist\\Connor-Setup-<ver>.exe (`test`: the stub build). Prints its path and size."""
    iscc = find_iscc()
    if not iscc:
        print("INSTALLER NOT BUILT: Inno Setup 6 isn't installed. Install its compiler once with\n"
              "    winget install JRSoftware.InnoSetup -e --silent\n"
              "and run this again (the zip above is complete without it).")
        return
    stage = dist / ".installer-stage"
    try:
        root = stage_installer(ver, files, stage, test)
        pre = f"Connor-{ver}/"
        names = sorted(pre + p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
        extra = [n for n in names if n not in files]
        gone = [n for n in files if n not in set(names)]
        electron_files = [n for n in extra if INSTALLER_ALLOWED.match(n)]
        print(f"installer stage: {len(names)} files = zip's {len(files)} + electron {len(electron_files)} + "
              f"runtime {len([n for n in extra if n.startswith(pre + 'runtime/')])}; "
              f"in the zip but not staged: {gone}; other additions: "
              f"{[n for n in extra if n not in electron_files and not n.startswith(pre + 'runtime/')]}")
        print("installer checks (over the staged files):")
        report(names, lambda n: (stage / n).read_bytes(), ver, "installer", INSTALLER_ALLOWED)
        args = [iscc, "/Q", f"/DAppVer={ver}", f"/DStageDir={root}", f"/DOutDir={dist}"]
        if test:
            args += ["/DTestBuild", "/DExtraDiskMB=0"]
        run_quiet([*args, str(INSTALLER / "connor.iss")], INSTALLER, "ISCC")
        out = dist / (f"Connor-Setup-{ver}-test.exe" if test else f"Connor-Setup-{ver}.exe")
        print(out, f"{out.stat().st_size / 1048576:.1f} MB" + (" (stub: one package, test AppId)" if test else ""))
    finally:
        shutil.rmtree(stage, ignore_errors=True)


if __name__ == "__main__":
    main()
