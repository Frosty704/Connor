"""A release zip of the committed tree (git archive: never data, models or anything untracked), then a check of
what's inside. Commit and bump the version first. Prints paths and counts, never what matched.

    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\release.py          dist\\Connor-<version>.zip
    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\release.py --out D  into folder D instead
    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\release.py --list     the same checks on what would ship, no zip written

Dev-only files stay out of the zip: core\\tests, core\\pytest.ini, and every script in scripts\\ that isn't in
SHIP_SCRIPTS (the launchers, the Parakeet / browser-speech installers and the two scripts the app starts at run
time). A new script is dev-only until it is added there; the MISSING check below catches one that should ship.
"""
import io
import os
import re
import subprocess
import sys
import tarfile
import zipfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ROOT, private_terms  # noqa: E402

# Scripts a friend's copy uses: setup / start, the installers the Voice tab runs, connor_mcp.py (Hermes starts it),
# check_module.py (the module install check), and the two the README's Developing section names.
SHIP_SCRIPTS = {"setup.cmd", "start-connor.cmd", "install-parakeet.ps1", "install-parakeet-gpu.ps1",
                "install-webspeech-browser.ps1", "connor_mcp.py", "check_module.py", "core-dev.cmd", "devclient.py"}
DEV_ONLY_PATHS = ("core/tests", "core/pytest.ini")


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
    print("top folders:", Counter(n.split("/")[1] for n in names).most_common())
    print("scripts that ship:", sorted(n.split("/")[-1] for n in names if re.match(r"[^/]+/scripts/[^/]+$", n)))
    print("paths that should never ship:", [n for n in names if re.search(
        r"/(data|models|\.venv|node_modules|\.git|dist|obs)/|/scripts/dev/|/core/tests/|/core/pytest\.ini$|/AGENTS\.md$|\.sqlite|settings\.json|runtime\.json|\.env$|\.log$", n)])
    keys = re.compile(r"sk-ant-api0\d-[A-Za-z0-9_-]{40,}|AIza[0-9A-Za-z_-]{35}|oc_sk_[A-Za-z0-9]{20,}|sk-or-[A-Za-z0-9-]{20,}")
    print("real-looking keys:", [n for n in names if keys.search(read(n).decode("utf-8", "ignore"))][:8])
    rx = private_terms()
    if rx is None:
        print("PRIVATE SCAN DID NOT RUN: no data/private_terms.txt. Don't send this zip until it has.")
    else:
        print("private terms:", [n for n in names if rx.search(read(n).decode("utf-8", "ignore"))][:8])
    for must in ("README.md", "core/connor/__init__.py", "app/package.json",
                 *(f"scripts/{s}" for s in sorted(SHIP_SCRIPTS))):
        if f"Connor-{ver}/{must}" not in names:
            print("MISSING", must)


if __name__ == "__main__":
    main()
