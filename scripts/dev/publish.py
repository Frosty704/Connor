"""Publish: a clean one-commit-per-release snapshot of HEAD to the GitHub repo, plus the release zip and installer.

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
     What is already pushed is what `git ls-remote` says the remote's main is, never refs/remotes/github/main (when
     the two differ, it says so and goes by the remote). A remote main this repo doesn't have refuses: git fetch.
  3. `public`'s tree equals HEAD^{tree}: say so and stop (if that snapshot isn't on the remote yet, --push pushes it)
  4. privacy gate: data\\\\private_terms.txt (one regular expression a line, read by common.private_terms(), the same
     as release.py), any Gmail address and the owner's own email (read at run time from `git config user.email` and
     every author address in the local history: the full address and the part before the @; the GitHub noreply address
     is skipped; none of it is stored in this file) must find nothing in any file of HEAD's tree (binary ones and the
     ones that never ship too), any file's name, the snapshot's commit message or the --notes file. A file with NUL
     bytes is also searched with them taken out (UTF-16, UTF-32, a stray NUL, image metadata). The same goes for every
     snapshot on `public` that the remote doesn't have, since a push sends them all: tree, file names, message, author
     and committer; a hit there says how to move `public` back to the pushed tip. It prints counts, and on a refusal
     the names of the files that hit (not a name that itself carries a term), never the lines or the terms. A terms
     file that is missing, empty or doesn't compile refuses: the scan didn't run. It runs only when something would be
     made or sent.
  5. dist\\\\Connor-<version>.zip and dist\\\\Connor-Setup-<version>.exe exist and are newer than HEAD's commit (else run
     scripts\\\\dev\\\\release.py first)
  6. --push needs --notes FILE (the release notes); the tag v<version> must not exist on the remote
Then: commit-tree, move `public` to it (update-ref, checked against the old tip). With --push: `git push github
public:main`, then `gh release create v<version> <zip> <installer> --target main --title 'Connor <version>'
--notes-file FILE`.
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
import common  # noqa: E402
from common import ROOT  # noqa: E402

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


def git_bytes(root: Path, *args: str, data: bytes | None = None) -> bytes:
    r = subprocess.run(["git", *args], cwd=root, input=data, capture_output=True, timeout=120, creationflags=NO_WINDOW)
    if r.returncode:
        raise Refuse(f"the privacy scan could not run (git {args[0]} exit {r.returncode})")
    return r.stdout


def texts_of(data: bytes) -> list[str]:
    """Every way a file's bytes are searched. Nothing is skipped as binary: it is published too."""
    texts = [data.decode("utf-8", "replace")]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        texts.append(data.decode("utf-16", "replace"))
    if b"\0" in data:                     # a stray NUL, UTF-16 or UTF-32 with or without a BOM, image metadata
        texts.append(data.replace(b"\0", b"").decode("utf-8", "replace"))
    return texts


def tree_entries(root: Path, rev: str) -> list[tuple[str, bytes, bytes]]:
    """(path, kind, sha) of everything in a commit's tree."""
    entries = []
    for entry in git_bytes(root, "ls-tree", "-r", "-z", "--full-tree", rev).split(b"\0"):
        if entry:
            meta, path = entry.split(b"\t", 1)
            _mode, kind, sha = meta.split()
            entries.append((path.decode("utf-8", "replace"), kind, sha))
    return entries


def read_blobs(root: Path, shas: list[bytes]) -> dict[bytes, bytes]:
    """The content of each blob, read through one `git cat-file --batch`."""
    out = git_bytes(root, "cat-file", "--batch", data=b"".join(sha + b"\n" for sha in shas))
    blobs, at = {}, 0
    for sha in shas:
        end = out.find(b"\n", at)
        head = out[at:end].split()
        if end < 0 or len(head) != 3 or head[0] != sha:
            raise Refuse("the privacy scan could not run (git cat-file didn't return every file)")
        size = int(head[2])
        blobs[sha] = out[end + 1:end + 1 + size]
        at = end + 1 + size + 1
    return blobs


def email_terms(root: Path) -> list[str]:
    """The owner's email as regex terms: the full address and the part before the @ (3+ chars, and again without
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
            if (t == addr or len(t) >= 3) and re.escape(t) not in found:
                found.append(re.escape(t))
    return found


def privacy_gate(root: Path, message: str, notes: Path | None = None, unpushed: tuple[str, ...] = (),
                 pushed: str | None = None) -> None:
    """Everything that gets published: HEAD's tree, the snapshot's commit message, the release notes, and each
    snapshot in `unpushed` (on `public` but not on the remote, so a push sends it too). `pushed` is the remote's tip."""
    try:
        private = common.private_terms()
    except Exception:                        # re.error, bad encoding ...: never echoed, it can quote a term
        raise Refuse(f"the privacy scan did not run: {common.PRIVATE.name} can't be read as one regular expression a "
                     "line: fix it") from None
    if private is None:
        raise Refuse(f"the privacy scan did not run: {common.PRIVATE} is missing or has no terms")
    mine = email_terms(root)
    groups = [private, re.compile("|".join(BUILTIN_TERMS), re.I),
              re.compile("|".join(mine), re.I) if mine else None]

    def hits(texts: list[str]) -> list[bool]:
        return [any(rx is not None and rx.search(t) is not None for t in texts) for rx in groups]

    trees = {rev: tree_entries(root, rev) for rev in ("HEAD", *unpushed)}
    blobs = read_blobs(root, list(dict.fromkeys(s for t in trees.values() for _, kind, s in t if kind == b"blob")))
    in_blob = {sha: hits(texts_of(data)) for sha, data in blobs.items()}

    found = [(path, in_blob[sha]) for path, kind, sha in trees["HEAD"] if kind == b"blob"]
    files = len(found)
    found.append(("the snapshot's commit message", hits([message])))
    if notes:
        found.append((f"the notes file {notes.name}", hits(texts_of(notes.read_bytes()))))
    own, builtin, email = ([name for name, h in found if h[i]] for i in range(len(groups)))
    named = {path for path, _, _ in trees["HEAD"] if any(hits([path]))}                       # names are published too

    older = []
    for rev in unpushed:
        out = git_bytes(root, "log", "-1", "--format=%an%n%ae%n%cn%n%ce%x00%B", rev).decode("utf-8", "replace")
        who, _, body = out.partition("\0")
        names = sum(any(hits([path])) for path, _, _ in trees[rev])
        places = [path for path, kind, sha in trees[rev]
                  if kind == b"blob" and any(in_blob[sha]) and not any(hits([path]))]
        if names:
            places.append(f"{names} file name(s) that carry a term themselves")
        if any(hits([body])):
            places.append("the commit message")
        if any(hits(who.split("\n"))):
            places.append("the author or committer")
        older += [f"{rev[:7]}: {place}" for place in places]

    print(f"privacy gate: {files} files, the commit message{' and the notes' if notes else ''}"
          f"{f', {len(unpushed)} unpushed snapshot(s)' if unpushed else ''}; "
          f"{common.PRIVATE.name}: {len(own)} files; Gmail addresses: {len(builtin)} files; "
          f"your email ({len(mine)} terms): {len(email)} files; file names: {len(named)}"
          f"{f'; hits in unpushed snapshots: {len(older)}' if unpushed else ''}")
    problems = []
    if own or builtin or email or named:
        bad = sorted({*own, *builtin, *email} - named)          # a name that carries a term is never printed
        if named:
            bad.append(f"and {len(named)} file name(s) that carry a term themselves: rename them (see git ls-files)")
        problems.append("private terms in what would be published. Remove them from these, commit, and run release.py "
                        "again (the lines and terms aren't printed):\n  " + "\n  ".join(bad))
    if older:
        back = (f"git branch -f {BRANCH} {pushed[:12]}" if pushed
                else f"git branch -D {BRANCH}      (nothing was ever pushed)")
        problems.append(f"private terms in snapshots on `{BRANCH}` that were never pushed, and a push sends them too. "
                        f"`{BRANCH}` must go back to the pushed tip:\n  {back}\nthen run this again. Where they are:\n  "
                        + "\n  ".join(older))
    if problems:
        raise Refuse("\n".join(problems))


def check_clean(root: Path) -> None:
    out = run(["git", "status", "--porcelain", "--untracked-files=all"], root).stdout   # every file, so tools/obs/ is
    dirty = [ln for ln in out.splitlines() if ln.strip() and not ln.startswith("?? tools/obs/")]  # never collapsed away
    if dirty:
        raise Refuse(f"the work tree isn't clean ({len(dirty)} paths changed or untracked): commit or stash first")


def remote_slug(root: Path) -> str | None:
    """owner/repo from the remote's URL, or None (a local path, as in the tests): gh then uses the folder's remote."""
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", git(root, "remote", "get-url", REMOTE))
    return m.group(1) if m else None


def remote_refs(root: Path, *refs: str) -> dict[str, str]:
    """ref -> sha for those of `refs` the remote has now (git ls-remote: the tracking refs here can be stale)."""
    r = run(["git", "ls-remote", REMOTE, *refs], root, timeout=60)
    if r.returncode != 0:
        raise Refuse(f"couldn't read {REMOTE} (git exit {r.returncode}): {r.stderr.strip()[:200]}")
    return {name: sha for sha, name in (line.split("\t", 1) for line in r.stdout.splitlines() if "\t" in line)}


def gh_command(gh: list[str] | None) -> list[str]:
    if gh:
        return gh
    return [shutil.which("gh") or GH_DEFAULT]


def publish(argv: list[str], root: Path = ROOT, gh: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="publish.py", description="Publish a clean snapshot and release (see the header).")
    ap.add_argument("--push", action="store_true", help="push public:main and create the GitHub release")
    ap.add_argument("--notes", metavar="FILE", help="release notes file (required with --push)")
    a = ap.parse_args(argv)
    try:
        return _publish(a, root, gh)
    except Refuse as e:
        print("REFUSED:", e)
        return 1
    except subprocess.TimeoutExpired as e:
        print("REFUSED: a command timed out:", " ".join(map(str, e.cmd))[:80])
        return 1


def _publish(a, root: Path, gh: list[str] | None) -> int:
    ver = read_version(root)
    tag, title = f"v{ver}", f"Connor {ver}"
    assets = [root / "dist" / f"Connor-{ver}.zip", root / "dist" / f"Connor-Setup-{ver}.exe"]
    print(f"Connor {ver}: HEAD {git(root, 'rev-parse', '--short', 'HEAD')} -> {REMOTE} {TARGET} (never the local main)")
    if git(root, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH:
        raise Refuse(f"HEAD is on `{BRANCH}`: switch back to main")
    check_clean(root)
    if MID_WORK.search(git(root, "log", "-1", "--format=%s")):      # not quoted: the gate hasn't scanned it
        raise Refuse("HEAD's commit message looks mid-work (wip, fixup!, checkpoint ...): finish and recommit first")

    refs = remote_refs(root, f"refs/heads/{TARGET}", f"refs/tags/{tag}")
    pushed = refs.get(f"refs/heads/{TARGET}")
    tracked = run(["git", "rev-parse", "--verify", "-q", f"refs/remotes/{REMOTE}/{TARGET}"], root).stdout.strip()
    if tracked != (pushed or ""):
        print(f"refs/remotes/{REMOTE}/{TARGET} ({tracked[:7] or 'none'}) differs from what {REMOTE} reports "
              f"({pushed[:7] if pushed else 'none'}): going by {REMOTE}")
    if pushed and run(["git", "cat-file", "-e", f"{pushed}^{{commit}}"], root).returncode != 0:
        raise Refuse(f"{REMOTE}'s {TARGET} is a commit this repo doesn't have, so what a push would send can't be "
                     f"worked out: git fetch {REMOTE}, then look at it")

    head_tree = git(root, "rev-parse", "HEAD^{tree}")
    have_public = run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}"], root).returncode == 0
    old_tip = git(root, "rev-parse", f"refs/heads/{BRANCH}") if have_public else None
    if old_tip and git(root, "rev-parse", f"{old_tip}^{{tree}}") == head_tree:
        if pushed == old_tip or not a.push:
            print(f"`{BRANCH}` ({old_tip[:7]}) already has HEAD's tree"
                  + ("" if pushed == old_tip else " but isn't pushed yet: run again with --push") + ". Nothing to do.")
            return 0
        print(f"`{BRANCH}` ({old_tip[:7]}) already has HEAD's tree but isn't on {REMOTE} yet: pushing it.")
        new_tip = old_tip
    else:
        new_tip = None
    notes = Path(a.notes).resolve() if a.notes else None        # gh runs in `root`: it must get the file scanned here
    message = git(root, "log", "-1", "--format=%B", new_tip) if new_tip else title
    unpushed = git(root, "rev-list", old_tip, *([f"^{pushed}"] if pushed else [])).split() if old_tip else []
    privacy_gate(root, message, notes if notes and notes.is_file() else None,      # only when something is made or sent
                 tuple(unpushed), pushed)

    head_time = int(git(root, "log", "-1", "--format=%ct"))
    for asset in assets:
        if not asset.exists():
            raise Refuse(f"{asset} doesn't exist: run scripts\\dev\\release.py first")
        if asset.stat().st_mtime < head_time:
            raise Refuse(f"{asset.name} is older than HEAD's commit: run scripts\\dev\\release.py again")
    if a.push and not (notes and notes.is_file()):
        raise Refuse("--push needs --notes FILE (an existing release notes file)")
    if f"refs/tags/{tag}" in refs:
        raise Refuse(f"the tag {tag} already exists on {REMOTE}: bump the version (a release is never overwritten)")

    if new_tip is None:
        ident = {"GIT_AUTHOR_NAME": NOREPLY_NAME, "GIT_AUTHOR_EMAIL": NOREPLY_EMAIL,
                 "GIT_COMMITTER_NAME": NOREPLY_NAME, "GIT_COMMITTER_EMAIL": NOREPLY_EMAIL}
        parent = ["-p", old_tip] if old_tip else []
        new_tip = git(root, "commit-tree", head_tree, *parent, "-m", title, env=ident)
        update = ["update-ref", f"refs/heads/{BRANCH}", new_tip] + ([old_tip] if old_tip else [])
        git(root, *update)
        print(f"`{BRANCH}` moved {old_tip[:7] if old_tip else '(new)'} -> {new_tip[:7]} (author {NOREPLY_NAME}, "
              f"parent {'none' if not old_tip else old_tip[:7]}, same tree as HEAD)")

    slug = remote_slug(root)
    push_cmd = ["git", "push", REMOTE, f"{BRANCH}:{TARGET}"]
    rel_cmd = [*gh_command(gh), "release", "create", tag, *map(str, assets), *(["--repo", slug] if slug else []),
               "--target", TARGET, "--title", title, "--notes-file", str(notes or "<--notes FILE>")]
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
