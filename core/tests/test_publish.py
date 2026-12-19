"""scripts/dev/publish.py against a throwaway git repo and a local bare repo standing in for GitHub (gh is a stub that
only records its arguments). Nothing here touches the real repo, the real remote or the network."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NOREPLY = "36753686+Frosty704@users.noreply.github.com"
GMAIL = "gmail" + ".com"                         # built at run time: this file must not hold the literal, the gate scans it
OWNER = f"pat.example@{GMAIL}"                    # synthetic: what `git config user.email` returns in the tests
OLD = {"GIT_AUTHOR_NAME": "Some Friend", "GIT_AUTHOR_EMAIL": "friend@example.org",
       "GIT_COMMITTER_NAME": "Some Friend", "GIT_COMMITTER_EMAIL": "friend@example.org"}


def _load():
    spec = importlib.util.spec_from_file_location("publish_script", ROOT / "scripts" / "dev" / "publish.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


publish = _load()


def g(cwd: Path, *args: str, env: dict | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, text=True,
                       encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


class Rig:
    def __init__(self, base: Path):
        self.repo, self.bare = base / "repo", base / "remote.git"
        self.repo.mkdir()
        self.log = base / "gh_calls.json"
        self.stub = base / "gh_stub.py"
        self.stub.write_text("import json, sys\nfrom pathlib import Path\np = Path(sys.argv[1])\n"
                             "calls = json.loads(p.read_text()) if p.exists() else []\n"
                             "calls.append(sys.argv[2:])\np.write_text(json.dumps(calls))\nprint('https://example/release')\n")
        self.gh = [sys.executable, str(self.stub), str(self.log)]
        self.terms = self.repo / "data" / "private_terms.txt"
        self.notes = base / "notes.md"
        self.notes.write_text("Notes.\n")
        g(base, "init", "--bare", "-b", "main", str(self.bare))
        g(self.repo, "init", "-b", "main")
        g(self.repo, "remote", "add", "github", str(self.bare))
        (self.repo / ".gitignore").write_text("data/\ndist/\n")
        (self.repo / "data").mkdir()
        self.terms.write_text("# comment\nzorblax\n")
        self.version("0.1.0")
        self.commit("Version 0.1.0")
        self.zip("0.1.0")

    def write(self, rel: str, text: str) -> None:
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def version(self, v: str) -> None:
        self.write("core/connor/__init__.py", f'__version__ = "{v}"\n')

    def commit(self, msg: str) -> None:
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-m", msg, env=OLD)

    def zip(self, v: str) -> None:
        (self.repo / "dist").mkdir(exist_ok=True)
        z = self.repo / "dist" / f"Connor-{v}.zip"
        z.write_bytes(b"PK")
        t = time.time() + 5                      # newer than the commit just made
        os.utime(z, (t, t))

    def run(self, *argv: str) -> int:
        return publish.publish(list(argv), root=self.repo, terms_file=self.terms, gh=self.gh)

    def calls(self) -> list:
        return json.loads(self.log.read_text()) if self.log.exists() else []

    def bare_main(self) -> str | None:
        r = subprocess.run(["git", "rev-parse", "--verify", "-q", "refs/heads/main"], cwd=self.bare,
                           capture_output=True, text=True)
        return r.stdout.strip() or None


@pytest.fixture
def rig(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"                      # the owner's identity is a made-up one; the real global config is hidden
    cfg.write_text(f"[user]\n\tname = Pat Example\n\temail = {OWNER}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return Rig(tmp_path)


def test_a_clean_run_makes_a_noreply_snapshot_with_the_same_tree_and_no_parent(rig, capsys):
    assert rig.run() == 0
    tip = g(rig.repo, "rev-parse", "public")
    assert g(rig.repo, "rev-parse", f"{tip}^{{tree}}") == g(rig.repo, "rev-parse", "HEAD^{tree}")
    assert g(rig.repo, "log", "-1", "--format=%an|%ae|%cn|%ce|%s", "public") == \
        f"Frosty704|{NOREPLY}|Frosty704|{NOREPLY}|Connor 0.1.0"
    assert g(rig.repo, "rev-list", "--parents", "-n1", "public").split() == [tip]       # no parent
    out = capsys.readouterr().out
    assert "prepared only" in out and "release create v0.1.0" in out
    assert rig.bare_main() is None and rig.calls() == []                                  # nothing left this PC


def test_the_identity_is_never_written_to_git_config(rig):
    rig.run()
    r = subprocess.run(["git", "config", "--local", "--get-regexp", r"^user\."], cwd=rig.repo, capture_output=True, text=True)
    assert r.stdout.strip() == ""


def test_a_second_run_with_no_change_stops_and_makes_nothing(rig, capsys):
    rig.run()
    tip = g(rig.repo, "rev-parse", "public")
    capsys.readouterr()
    assert rig.run() == 0
    out = capsys.readouterr().out
    assert "already has HEAD's tree" in out and "privacy gate" not in out        # nothing to send: no scan needed
    assert g(rig.repo, "rev-parse", "public") == tip


def test_the_next_release_is_parented_on_publics_tip_and_the_old_main_history_stays_out(rig):
    rig.run()
    first = g(rig.repo, "rev-parse", "public")
    rig.version("0.2.0")
    rig.commit("Version 0.2.0")
    rig.zip("0.2.0")
    assert rig.run() == 0
    second = g(rig.repo, "rev-parse", "public")
    assert second != first
    assert g(rig.repo, "rev-parse", f"{second}^") == first
    assert g(rig.repo, "rev-list", "--count", "public") == "2"
    assert g(rig.repo, "rev-parse", f"{second}^{{tree}}") == g(rig.repo, "rev-parse", "HEAD^{tree}")


def test_push_sends_public_as_main_and_never_the_local_main(rig):
    assert rig.run("--push", "--notes", str(rig.notes)) == 0
    public, main = g(rig.repo, "rev-parse", "public"), g(rig.repo, "rev-parse", "main")
    assert public != main and rig.bare_main() == public
    cat = subprocess.run(["git", "cat-file", "-e", main], cwd=rig.bare)
    assert cat.returncode != 0                                    # the history commit is not in the remote at all
    assert g(rig.bare, "rev-list", "--count", "main") == "1"
    (call,) = rig.calls()
    assert call[:3] == ["release", "create", "v0.1.0"] and call[3].endswith("Connor-0.1.0.zip")
    assert call[call.index("--target") + 1] == "main" and call[call.index("--title") + 1] == "Connor 0.1.0"
    assert call[call.index("--notes-file") + 1] == str(rig.notes)


def test_nothing_is_ever_forced_or_pushed_from_main(rig, monkeypatch):
    seen = []
    real = publish.run

    def spy(args, cwd, env=None, timeout=120):
        if args[:2] == ["git", "push"]:
            seen.append(args)
        return real(args, cwd, env, timeout)
    monkeypatch.setattr(publish, "run", spy)
    rig.run("--push", "--notes", str(rig.notes))
    assert seen == [["git", "push", "github", "public:main"]]
    assert not any(a.startswith("--force") or a == "-f" or a.startswith("+") for a in seen[0])


def test_a_dirty_tree_is_refused(rig, capsys):
    rig.write("README.md", "edited\n")
    assert rig.run() == 1
    assert "isn't clean" in capsys.readouterr().out
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "public"], cwd=rig.repo).returncode != 0


def test_untracked_tools_obs_alone_is_fine(rig):
    rig.write("tools/obs/x.txt", "x\n")
    assert rig.run() == 0


def test_a_private_term_in_the_tree_is_refused_and_not_printed(rig, capsys):
    rig.write("docs/notes.md", "thanks to Zorblax for testing\n")
    rig.commit("Add notes")
    rig.zip("0.1.0")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "1 terms from private_terms.txt: 1 files" in out and "private terms" in out
    assert "docs/notes.md" not in out and "orblax" not in out
    assert rig.bare_main() is None and rig.calls() == []


def test_gmail_is_refused_without_a_terms_file_hit(rig, capsys):
    rig.write("a.txt", f"contact someone@{GMAIL}\n")
    rig.commit("Add contact")
    assert rig.run() == 1
    assert "Gmail addresses: 1 files" in capsys.readouterr().out


def test_a_private_term_is_a_fixed_string_not_a_pattern(rig, capsys):
    rig.terms.write_text("a.c\n")                                  # '.' must not match any character
    rig.write("a.txt", "abc and a+c\n")
    rig.commit("Add text")
    assert rig.run() == 0
    assert "1 terms from private_terms.txt: 0 files" in capsys.readouterr().out
    rig.write("b.txt", "see a.c here\n")
    rig.commit("Add the real thing")
    rig.zip("0.1.0")
    assert rig.run() == 1
    assert "1 terms from private_terms.txt: 1 files" in capsys.readouterr().out


def test_every_private_term_line_is_scanned_literally(rig, capsys):
    rig.terms.write_text("x|y\nzorblax\n(unclosed\n")              # a '|' or a lone '(' would be a regex (or a git error)
    rig.write("a.txt", "x and y but not the pair; zorblax is here\n")
    rig.commit("Add text")
    assert rig.run() == 1
    assert "3 terms from private_terms.txt: 1 files" in capsys.readouterr().out


@pytest.mark.parametrize("word", ["pat.example", "PAT.EXAMPLE", f"pat.example@{GMAIL}", "friend@example.org", "friend"])
def test_the_owners_email_from_git_is_refused_and_never_printed(rig, capsys, word):
    # pat.example = `git config user.email`; friend = the author email of HEAD (the rig commits as that)
    rig.write("a.txt", f"contact {word}\n")
    rig.commit("Add contact")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "your email (4 terms): 1 files" in out and "private terms" in out
    assert "pat.example" not in out.lower() and "friend" not in out.lower() and "a.txt" not in out
    assert rig.bare_main() is None and rig.calls() == []


def test_the_email_terms_skip_noreply_and_short_handles(rig, monkeypatch):
    assert publish.email_terms(rig.repo) == [r"pat\.example@gmail\.com", r"pat\.example", r"friend@example\.org", "friend"]
    g(rig.repo, "config", "user.email", NOREPLY)
    g(rig.repo, "commit", "--amend", "--reset-author", "--allow-empty", "-m", "Version 0.1.0", env={**OLD, "GIT_AUTHOR_EMAIL": "ab@x.org"})
    assert publish.email_terms(rig.repo) == ["ab@x\\.org"]                    # noreply skipped; 'ab' is under 3 chars


def test_a_clean_tree_passes_with_the_email_terms_in_place(rig, capsys):
    assert rig.run() == 0
    assert "your email (4 terms): 0 files" in capsys.readouterr().out


def test_a_missing_terms_file_refuses_because_the_scan_did_not_run(rig, capsys):
    rig.terms.unlink()
    assert rig.run() == 1
    assert "did not run" in capsys.readouterr().out


@pytest.mark.parametrize("msg", ["WIP: half a fix", "fixup! earlier", "checkpoint", "Tmp stuff"])
def test_a_mid_work_commit_message_is_refused(rig, capsys, msg):
    rig.write("a.txt", "x\n")
    rig.commit(msg)
    assert rig.run() == 1
    assert "mid-work" in capsys.readouterr().out


def test_a_missing_or_stale_zip_tells_you_to_run_release(rig, capsys):
    (rig.repo / "dist" / "Connor-0.1.0.zip").unlink()
    assert rig.run() == 1
    assert "release.py" in capsys.readouterr().out
    rig.zip("0.1.0")
    z = rig.repo / "dist" / "Connor-0.1.0.zip"
    os.utime(z, (1_000_000, 1_000_000))
    assert rig.run() == 1
    assert "older than HEAD" in capsys.readouterr().out


def test_an_existing_remote_tag_is_refused_and_push_needs_notes(rig, capsys):
    assert rig.run("--push") == 1
    assert "--notes" in capsys.readouterr().out
    g(rig.repo, "tag", "v0.1.0")
    g(rig.repo, "push", "github", "v0.1.0")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    assert "already exists" in capsys.readouterr().out
    assert rig.calls() == [] and rig.bare_main() is None


def test_a_failed_push_stops_before_any_release(rig, capsys):
    g(rig.repo, "remote", "set-url", "github", str(rig.bare))
    (rig.bare / "hooks").mkdir(exist_ok=True)
    hook = rig.bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    assert "push failed" in capsys.readouterr().out
    assert rig.calls() == []


def test_an_unpushed_snapshot_is_pushed_by_a_later_push_run(rig, capsys):
    rig.run()                                                     # prepared only
    tip = g(rig.repo, "rev-parse", "public")
    assert rig.run() == 0 and "isn't pushed yet" in capsys.readouterr().out      # still no push without --push
    assert rig.run("--push", "--notes", str(rig.notes)) == 0
    assert g(rig.repo, "rev-parse", "public") == tip and rig.bare_main() == tip and len(rig.calls()) == 1


def test_head_on_public_is_refused(rig, capsys):
    g(rig.repo, "checkout", "-b", "public")
    assert rig.run() == 1
    assert "switch back" in capsys.readouterr().out


def test_an_address_only_older_commits_carry_stays_a_term_with_and_without_its_digits(rig, capsys):
    # the identity changed: config and the newest commit are the noreply, an older commit was authored as old.name42@
    old = {**OLD, "GIT_AUTHOR_EMAIL": f"old.name42@{GMAIL}", "GIT_COMMITTER_EMAIL": f"old.name42@{GMAIL}"}
    rig.write("b.txt", "x\n")
    g(rig.repo, "add", "-A")
    g(rig.repo, "commit", "-q", "-m", "Older work", env=old)
    g(rig.repo, "config", "user.email", NOREPLY)
    rig.write("a.txt", "handle old.name here\n")
    g(rig.repo, "add", "-A")
    g(rig.repo, "commit", "-q", "-m", "Newer work", env={**OLD, "GIT_AUTHOR_EMAIL": NOREPLY, "GIT_COMMITTER_EMAIL": NOREPLY})
    terms = publish.email_terms(rig.repo)
    assert r"old\.name42" in terms and r"old\.name" in terms
    assert rig.run() == 1
    assert "your email" in capsys.readouterr().out
