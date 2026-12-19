"""Publish: a clean one-commit-per-release snapshot of HEAD to the private GitHub repo, plus the release zip.

    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\publish.py                       prepare only, print what --push would do
    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\publish.py --push --notes FILE   push `public` as main, make the release

Why a snapshot: local `main` keeps the full history, and old commits hold other people's names and the owner's
personal email, so `main` is NEVER pushed. The local branch `public` holds snapshots only: each one is
`git commit-tree HEAD^{tree}` (the same files as HEAD, no history) with the GitHub noreply identity as author and
committer, parented on the previous snapshot. It goes to the remote as `public:main`. The remote is `github`
(https://github.com/Frosty704/Connor). Identity comes from environment variables for that one command; no git config
is ever written. No --force, ever: a rejected push stops the run.

Order of checks (the first failure stops the run, nothing is changed before the last one passes):
  1. version from core\\connor\\__init__.py; HEAD is not on `public`; the work tree is clean (tools/obs untracked is ok)
  2. HEAD's commit message isn't mid-work (wip, fixup!, squash!, tmp, checkpoint ...)
  3. `public`'s tree equals HEAD^{tree}: say so and stop (if that snapshot isn't on the remote yet, --push pushes it)
  4. privacy gate: `git grep` of HEAD's tree for data\\private_terms.txt (fixed strings), any Gmail address and the owner's own email (read at
     run time from `git config user.email` and HEAD's author email: the full address and the part before the @; the
     GitHub noreply address is skipped; none of it is stored in this file) must find nothing
     (prints counts only; a missing private_terms.txt refuses, the scan didn't run). It runs only when something would
     be made or sent. AGENTS.md is tracked, so a term in it blocks the next release until it is edited out.
  5. dist\\Connor-<version>.zip exists and is newer than HEAD's commit (else run scripts\\dev\\release.py first)
  6. --push needs --notes FILE (the release notes); the tag v<version> must not exist on the remote
Then: commit-tree, move `public` to it (update-ref, checked against the old tip). With --push: `git push github
public:main`, then `gh release create v<version> <zip> --target main --title 'Connor <version>' --notes-file FILE`.
Without --push the new `public` commit exists locally and nothing leaves this PC.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import PRIVATE, ROOT  # noqa: E402

REMOTE = "github"
BRANCH = "public"
TARGET = "main"                       # the remote branch `public` is pushed to; the local main is never pushed
NOREPLY_NAME = "Frosty704"
NOREPLY_EMAIL = "36753686+Frosty704@users.noreply.github.com"
BUILTIN_TERMS = (r"gmail\.com",)      # the owner's own address is added at run time by email_terms(), never written here
MID_WORK = re.compile(r"^\s*((fixup|squash)!|(wip|tmp|temp|checkpoint|mid-work|todo|do not (merge|ship|publish))\b)", re.I)
GH_DEFAULT = r"C:\Program Files\GitHub CLI\gh.exe"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class Refuse(Exception):
    """A check failed: the message is what to fix."""


def run(args: list[str], cwd: Path, env: dict | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    return subprocess.run(args, cwd=cwd, env=full_env, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, creationflags=NO_WINDOW)


def git(root: Path, *args: str, env: dict | None = None, ok=(0,)) -> str:
    r = run(["git", *args], root, env)
    if r.returncode not in ok:
        raise Refuse(f"git {args[0]} failed ({r.returncode}): {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def read_version(root: Path) -> str:
    m = re.search(r'__version__ = "([^"]+)"', (root / "core/connor/__init__.py").read_text(encoding="utf-8"))
    if not m:
        raise Refuse("no __version__ in core/connor/__init__.py")
    return m.group(1)


def grep_count(root: Path, terms: list[str], fixed: bool = False) -> int:
    """How many files in HEAD's tree match any of the terms (case-insensitive). Never returns what matched."""
    if not terms:
        return 0
    args = ["grep", "-I", "-i", "-l", "-F" if fixed else "-E"]
    for t in terms:
        args += ["-e", t]
    r = run(["git", *args, "HEAD", "--"], root)
    if r.returncode == 1:
        return 0
    if r.returncode != 0:
        raise Refuse(f"the privacy scan could not run (git grep exit {r.returncode}): {r.stderr.strip()[:200]}")
    return len([ln for ln in r.stdout.splitlines() if ln.strip()])


def _escape(s: str) -> str:
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", s)


def email_terms(root: Path) -> list[str]:
    """The owner's email as git grep -E terms: the full address and the part before the @ (3+ chars, and again without
    trailing digits), from the repo's effective `git config user.email` and every author address in the local history
    (an address once used stays a term after the identity changes). The GitHub noreply address is skipped."""
    found: list[str] = []
    addrs: list[str] = []
    for cmd in (["config", "user.email"], ["log", "--all", "--format=%ae"]):
        r = run(["git", *cmd], root)
        for a in (r.stdout.splitlines() if r.returncode == 0 else []):
            if a.strip() and a.strip() not in addrs:
                addrs.append(a.strip())
    for addr in addrs:
        if "@" not in addr or addr.lower().endswith("@users.noreply.github.com") or addr.lower() == NOREPLY_EMAIL.lower():
            continue
        local = addr.split("@", 1)[0]
        for t in (addr, local, local.rstrip("0123456789")):
            if (t == addr or len(t) >= 3) and _escape(t) not in found:
                found.append(_escape(t))
    return found


def privacy_gate(root: Path, terms_file: Path) -> None:
    if not terms_file.exists():
        raise Refuse(f"the privacy scan did not run: {terms_file} is missing")
    terms = [t.strip() for t in terms_file.read_text(encoding="utf-8").splitlines()
             if t.strip() and not t.startswith("#")]
    mine = email_terms(root)
    own = grep_count(root, terms, fixed=True)          # the file's lines are words, not patterns: -F, so 'a.c' never matches 'abc'
    builtin, email = grep_count(root, list(BUILTIN_TERMS)), grep_count(root, mine)
    print(f"privacy gate: {len(terms)} terms from {terms_file.name}: {own} files; Gmail addresses: {builtin} files; "
          f"your email ({len(mine)} terms): {email} files")
    if own or builtin or email:
        raise Refuse("HEAD's tree has private terms (the files are not listed on purpose): find them with the terms "
                     "yourself, remove them, commit, and run release.py again")


def check_clean(root: Path) -> None:
    out = run(["git", "status", "--porcelain", "--untracked-files=all"], root).stdout   # every file, so tools/obs/ is
    dirty = [ln for ln in out.splitlines() if ln.strip() and not ln.startswith("?? tools/obs/")]  # never collapsed away
    if dirty:
        raise Refuse(f"the work tree isn't clean ({len(dirty)} paths changed or untracked): commit or stash first")


def remote_slug(root: Path) -> str | None:
    """owner/repo from the remote's URL, or None (a local path, as in the tests): gh then uses the folder's remote."""
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", git(root, "remote", "get-url", REMOTE))
    return m.group(1) if m else None


def gh_command(gh: list[str] | None) -> list[str]:
    if gh:
        return gh
    return [shutil.which("gh") or GH_DEFAULT]


def publish(argv: list[str], root: Path = ROOT, terms_file: Path = PRIVATE, gh: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="publish.py", description="Publish a clean snapshot and release (see the header).")
    ap.add_argument("--push", action="store_true", help="push public:main and create the GitHub release")
    ap.add_argument("--notes", metavar="FILE", help="release notes file (required with --push)")
    a = ap.parse_args(argv)
    try:
        return _publish(a, root, terms_file, gh)
    except Refuse as e:
        print("REFUSED:", e)
        return 1
    except subprocess.TimeoutExpired as e:
        print("REFUSED: a command timed out:", " ".join(map(str, e.cmd))[:80])
        return 1


def _publish(a, root: Path, terms_file: Path, gh: list[str] | None) -> int:
    ver = read_version(root)
    tag, zip_path = f"v{ver}", root / "dist" / f"Connor-{ver}.zip"
    print(f"Connor {ver}: HEAD {git(root, 'rev-parse', '--short', 'HEAD')} -> {REMOTE} {TARGET} (never the local main)")
    if git(root, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH:
        raise Refuse(f"HEAD is on `{BRANCH}`: switch back to main")
    check_clean(root)
    msg = git(root, "log", "-1", "--format=%s")
    if MID_WORK.search(msg):
        raise Refuse(f"HEAD's commit message looks mid-work ({msg[:60]!r}): finish and recommit first")

    head_tree = git(root, "rev-parse", "HEAD^{tree}")
    have_public = run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}"], root).returncode == 0
    old_tip = git(root, "rev-parse", f"refs/heads/{BRANCH}") if have_public else None
    if old_tip and git(root, "rev-parse", f"{old_tip}^{{tree}}") == head_tree:
        pushed = run(["git", "rev-parse", "--verify", "-q", f"refs/remotes/{REMOTE}/{TARGET}"], root).stdout.strip()
        if pushed == old_tip or not a.push:
            print(f"`{BRANCH}` ({old_tip[:7]}) already has HEAD's tree"
                  + ("" if pushed == old_tip else " but isn't pushed yet: run again with --push") + ". Nothing to do.")
            return 0
        print(f"`{BRANCH}` ({old_tip[:7]}) already has HEAD's tree but isn't on {REMOTE} yet: pushing it.")
        new_tip = old_tip
    else:
        new_tip = None
    privacy_gate(root, terms_file)          # only when something is about to be made or sent

    if not zip_path.exists():
        raise Refuse(f"{zip_path} doesn't exist: run scripts\\dev\\release.py first")
    head_time = int(git(root, "log", "-1", "--format=%ct"))
    if zip_path.stat().st_mtime < head_time:
        raise Refuse(f"{zip_path.name} is older than HEAD's commit: run scripts\\dev\\release.py again")
    notes = Path(a.notes) if a.notes else None
    if a.push and not (notes and notes.is_file()):
        raise Refuse("--push needs --notes FILE (an existing release notes file)")
    r = run(["git", "ls-remote", "--tags", REMOTE, f"refs/tags/{tag}"], root, timeout=60)
    if r.returncode != 0:
        raise Refuse(f"couldn't read the tags on {REMOTE} (git exit {r.returncode}): {r.stderr.strip()[:200]}")
    if r.stdout.strip():
        raise Refuse(f"the tag {tag} already exists on {REMOTE}: bump the version (a release is never overwritten)")

    if new_tip is None:
        ident = {"GIT_AUTHOR_NAME": NOREPLY_NAME, "GIT_AUTHOR_EMAIL": NOREPLY_EMAIL,
                 "GIT_COMMITTER_NAME": NOREPLY_NAME, "GIT_COMMITTER_EMAIL": NOREPLY_EMAIL}
        parent = ["-p", old_tip] if old_tip else []
        new_tip = git(root, "commit-tree", head_tree, *parent, "-m", f"Connor {ver}", env=ident)
        update = ["update-ref", f"refs/heads/{BRANCH}", new_tip] + ([old_tip] if old_tip else [])
        git(root, *update)
        print(f"`{BRANCH}` moved {old_tip[:7] if old_tip else '(new)'} -> {new_tip[:7]} (author {NOREPLY_NAME}, "
              f"parent {'none' if not old_tip else old_tip[:7]}, same tree as HEAD)")

    slug = remote_slug(root)
    push_cmd = ["git", "push", REMOTE, f"{BRANCH}:{TARGET}"]
    rel_cmd = [*gh_command(gh), "release", "create", tag, str(zip_path), *(["--repo", slug] if slug else []),
               "--target", TARGET, "--title", f"Connor {ver}", "--notes-file", str(notes or "<--notes FILE>")]
    if not a.push:
        print("prepared only. With --push this would run:\n  " + " ".join(push_cmd) + "\n  " + " ".join(rel_cmd))
        return 0
    r = run(push_cmd, root, timeout=600)
    if r.returncode:
        raise Refuse(f"the push failed (nothing was released): {r.stderr.strip()[:300]}")
    print(f"pushed {BRANCH} {new_tip[:7]} -> {REMOTE}/{TARGET}")
    r = run(rel_cmd, root, timeout=900)
    if r.returncode:
        raise Refuse(f"pushed, but the release failed ({r.stderr.strip()[:300]}): run by hand:\n  " + " ".join(rel_cmd))
    print("release", tag, "created:", r.stdout.strip()[:200])
    return 0


if __name__ == "__main__":
    sys.exit(publish(sys.argv[1:]))
