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
        """What release.py leaves in dist: the zip and the installer."""
        (self.repo / "dist").mkdir(exist_ok=True)
        t = time.time() + 5                      # newer than the commit just made
        for name, head in ((f"Connor-{v}.zip", b"PK"), (f"Connor-Setup-{v}.exe", b"MZ")):
            (self.repo / "dist" / name).write_bytes(head)
            os.utime(self.repo / "dist" / name, (t, t))

    def run(self, *argv: str) -> int:
        return publish.publish(list(argv), root=self.repo, gh=self.gh)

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
    r = Rig(tmp_path)
    monkeypatch.setattr(publish.common, "PRIVATE", r.terms)      # the rig's made-up terms, never the real file
    return r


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
    assert call[4].endswith("Connor-Setup-0.1.0.exe") and call[5].startswith("--")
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
    assert "private_terms.txt: 1 files" in out and "docs/notes.md" in out
    assert "orblax" not in out and "thanks to" not in out                    # the file's name, never the term or line
    assert rig.bare_main() is None and rig.calls() == []


def test_gmail_is_refused_without_a_terms_file_hit(rig, capsys):
    rig.write("a.txt", f"contact someone@{GMAIL}\n")
    rig.commit("Add contact")
    assert rig.run() == 1
    assert "Gmail addresses: 1 files" in capsys.readouterr().out


def test_a_regex_line_in_the_terms_file_hits(rig, capsys):
    rig.terms.write_text("# comment\nnothing-like-this\nzor[bp]l+ax\\d{2}\n")
    rig.write("a.txt", "handle ZORPLLAX42 here\n")
    rig.commit("Add text")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "private_terms.txt: 1 files" in out and "a.txt" in out
    assert "zorpllax" not in out.lower() and "zor[bp]" not in out
    assert rig.bare_main() is None and rig.calls() == []


@pytest.mark.parametrize("rel", ["AGENTS.md", "scripts/dev/tool.py", "core/tests/test_x.py"])
def test_a_hit_in_a_file_that_never_ships_refuses(rig, capsys, rel):
    rig.terms.write_text("[a-z]:\\\\Stuff\\\\\n")                          # a folder path, as a regex
    rig.write(rel, "read C:\\Stuff\\notes first\n")
    rig.commit("Add file")
    assert rig.run() == 1
    out = capsys.readouterr().out
    assert "private_terms.txt: 1 files" in out and rel in out and "Stuff" not in out


@pytest.mark.parametrize("text, count", [("thanks Zorblax\n", "private_terms.txt: 1 files"),
                                         (f"mail someone@{GMAIL}\n", "Gmail addresses: 1 files"),
                                         ("mail friend@example.org\n", "your email (4 terms): 1 files")])
def test_a_hit_in_the_notes_file_refuses(rig, capsys, text, count):
    rig.notes.write_text(text, encoding="utf-8")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert count in out and "notes.md" in out and text.split()[-1] not in out
    assert rig.bare_main() is None and rig.calls() == []
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "public"], cwd=rig.repo).returncode != 0


def test_a_hit_in_the_snapshots_commit_message_refuses(rig, capsys):
    rig.terms.write_text("^connor \\d\n")                             # only the message "Connor 0.1.0" starts like that
    assert rig.run() == 1
    out = capsys.readouterr().out
    assert "private_terms.txt: 1 files" in out and "commit message" in out


@pytest.mark.parametrize("line", ["(zorb-unclosed", "zorb[", "*zorb"])
def test_a_broken_regex_refuses(rig, capsys, line):
    rig.terms.write_text(f"zorblax\n{line}\n")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "did not run" in out and "regular expression" in out and "zorb" not in out
    assert rig.bare_main() is None and rig.calls() == []


@pytest.mark.parametrize("body", ["nothing here\n", "zorblax inside too\n"])
def test_a_term_in_a_file_name_refuses_and_that_name_is_never_printed(rig, capsys, body):
    rig.write("docs/zorblax.md", body)
    rig.commit("Add doc")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "file names: 1" in out and "orblax" not in out
    assert rig.bare_main() is None and rig.calls() == []


def test_a_terms_file_with_no_terms_refuses(rig, capsys):
    rig.terms.write_text("# only a comment\n\n")
    assert rig.run() == 1
    assert "did not run" in capsys.readouterr().out


PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0eIHDR"
HIDDEN = {                                                  # a term in bytes that don't look like a text file
    "one-stray-nul.md": b"thanks Zorblax\n\x00\n",
    "utf16-with-bom.txt": "thanks Zorblax\n".encode("utf-16"),
    "utf16-le-no-bom.txt": "thanks Zorblax\n".encode("utf-16-le"),
    "utf16-be-no-bom.txt": "thanks Zorblax\n".encode("utf-16-be"),
    "utf32-with-bom.txt": "thanks Zorblax\n".encode("utf-32"),
    "utf32-le-no-bom.txt": "thanks Zorblax\n".encode("utf-32-le"),
    "metadata.png": PNG + b"\x00\x00\x00\x0etEXtAuthor\x00Zorblax\x00",
    "a.bin": b"\x00\x01zorblax",
}


@pytest.mark.parametrize("name", HIDDEN)
def test_a_term_in_any_file_of_the_tree_is_found_whatever_its_bytes(rig, capsys, name):
    (rig.repo / name).write_bytes(HIDDEN[name])
    rig.commit("Add file")
    rig.zip("0.1.0")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "private_terms.txt: 1 files" in out and name in out and "orblax" not in out.lower()
    assert rig.bare_main() is None and rig.calls() == []


@pytest.mark.parametrize("name", ["one-stray-nul.md", "utf16-le-no-bom.txt", "utf32-with-bom.txt"])
def test_a_term_in_a_notes_file_is_found_whatever_its_bytes(rig, capsys, name):
    rig.notes.write_bytes(HIDDEN[name])
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "private_terms.txt: 1 files" in out and "notes.md" in out
    assert rig.bare_main() is None and rig.calls() == []


def test_binary_files_are_scanned_and_counted_and_a_clean_one_passes(rig, capsys):
    (rig.repo / "a.bin").write_bytes(b"\x00\x01\xff\xfe nothing here")
    rig.commit("Add binary")
    rig.zip("0.1.0")
    assert rig.run() == 0
    n = len(g(rig.repo, "ls-files").splitlines())
    out = capsys.readouterr().out
    assert f"privacy gate: {n} files, " in out and "text files" not in out


def test_a_terms_file_saved_with_a_bom_still_matches_its_first_term(rig, capsys):
    rig.terms.write_text("zorblax\n", encoding="utf-8-sig")
    assert rig.terms.read_bytes().startswith(b"\xef\xbb\xbf")
    rig.write("a.txt", "thanks Zorblax\n")
    rig.commit("Add text")
    assert rig.run() == 1
    assert "private_terms.txt: 1 files" in capsys.readouterr().out


# ---- snapshots on `public` that were prepared but never pushed go out with the next push: they are scanned too

def leak_then_fix(rig, rel: str = "docs/who.md", text: str = "thanks Blorpton\n") -> str:
    """Prepare a snapshot holding what isn't a term yet, then add the term and remove it from the tree."""
    rig.write(rel, text)
    rig.commit("Add doc")
    rig.zip("0.1.0")
    assert rig.run() == 0
    leaked = g(rig.repo, "rev-parse", "public")
    rig.terms.write_text("zorblax\nblorpton\n")
    (rig.repo / rel).unlink()
    rig.commit("Remove doc")
    rig.zip("0.1.0")
    return leaked


def test_a_term_in_an_unpushed_snapshot_refuses_the_push_until_public_starts_over(rig, capsys):
    leaked = leak_then_fix(rig)
    capsys.readouterr()
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert leaked[:7] in out and "docs/who.md" in out and "lorpton" not in out.lower()
    assert "git branch -D public" in out                            # nothing was ever pushed
    assert rig.bare_main() is None and rig.calls() == [] and g(rig.repo, "rev-parse", "public") == leaked
    g(rig.repo, "branch", "-D", "public")                           # doing what it says is enough
    assert rig.run("--push", "--notes", str(rig.notes)) == 0
    assert g(rig.bare, "rev-list", "--count", "main") == "1"


def test_after_a_release_it_says_to_go_back_to_the_pushed_tip(rig, capsys):
    assert rig.run("--push", "--notes", str(rig.notes)) == 0
    pushed = g(rig.repo, "rev-parse", "public")
    rig.version("0.2.0")
    rig.commit("Version 0.2.0")
    rig.write("docs/who.md", "thanks Blorpton\n")
    rig.commit("Add doc")
    rig.zip("0.2.0")
    assert rig.run() == 0
    rig.terms.write_text("zorblax\nblorpton\n")
    (rig.repo / "docs" / "who.md").unlink()
    rig.commit("Remove doc")
    rig.zip("0.2.0")
    capsys.readouterr()
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert f"git branch -f public {pushed[:12]}" in out and "docs/who.md" in out
    assert rig.bare_main() == pushed and len(rig.calls()) == 1
    g(rig.repo, "branch", "-f", "public", pushed[:12])
    assert rig.run("--push", "--notes", str(rig.notes)) == 0
    assert rig.bare_main() == g(rig.repo, "rev-parse", "public") and g(rig.bare, "rev-list", "--count", "main") == "2"


def test_an_unpushed_snapshot_under_one_with_heads_tree_is_scanned(rig, capsys):
    leaked = leak_then_fix(rig)
    rig.terms.write_text("zorblax\n")
    assert rig.run() == 0                                           # a second snapshot, with HEAD's tree, on the first
    rig.terms.write_text("zorblax\nblorpton\n")
    capsys.readouterr()
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "already has HEAD's tree" in out and leaked[:7] in out and "docs/who.md" in out
    assert rig.bare_main() is None and rig.calls() == []


@pytest.mark.parametrize("message, env, place", [
    ("Connor blorpton", {}, "the commit message"),
    ("Connor 0.1.0", {"GIT_AUTHOR_NAME": "Blorpton"}, "the author or committer"),
    ("Connor 0.1.0", {"GIT_COMMITTER_NAME": "Blorpton"}, "the author or committer"),
    ("Connor 0.1.0", {"GIT_AUTHOR_EMAIL": "friend@example.org"}, "the author or committer"),
    ("Connor 0.1.0", {"GIT_COMMITTER_EMAIL": "blorpton@example.org"}, "the author or committer"),
])
def test_the_message_and_identity_of_an_unpushed_snapshot_are_scanned(rig, capsys, message, env, place):
    ident = {"GIT_AUTHOR_NAME": "Frosty704", "GIT_AUTHOR_EMAIL": NOREPLY,
             "GIT_COMMITTER_NAME": "Frosty704", "GIT_COMMITTER_EMAIL": NOREPLY, **env}
    tip = g(rig.repo, "commit-tree", "HEAD^{tree}", "-m", message, env=ident)
    g(rig.repo, "update-ref", "refs/heads/public", tip)
    rig.terms.write_text("blorpton\n")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert f"{tip[:7]}: {place}" in out
    assert "lorpton" not in out.lower() and "friend@" not in out
    assert rig.bare_main() is None and rig.calls() == []


def test_a_term_in_a_file_name_of_an_unpushed_snapshot_refuses_without_printing_it(rig, capsys):
    leaked = leak_then_fix(rig, "docs/blorpton.md", "nothing here\n")
    capsys.readouterr()
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert leaked[:7] in out and "file name" in out and "lorpton" not in out.lower()
    assert rig.bare_main() is None


def test_a_stale_tracking_ref_is_not_believed(rig, capsys):
    leak_then_fix(rig)
    rig.terms.write_text("zorblax\n")
    assert rig.run() == 0
    g(rig.repo, "update-ref", "refs/remotes/github/main", "public")    # says it's pushed; the remote has nothing
    rig.terms.write_text("zorblax\nblorpton\n")
    capsys.readouterr()
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "Nothing to do" not in out and "differs from" in out and "docs/who.md" in out
    assert rig.bare_main() is None and rig.calls() == []


def test_a_remote_main_this_repo_does_not_have_refuses(rig, capsys, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    g(other, "init", "-b", "main")
    g(other, "commit", "--allow-empty", "-m", "Elsewhere", env=OLD)
    g(other, "push", str(rig.bare), "main")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    assert "git fetch github" in capsys.readouterr().out and rig.calls() == []
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "public"], cwd=rig.repo).returncode != 0


def test_a_remote_that_cant_be_read_refuses(rig, capsys, tmp_path):
    g(rig.repo, "remote", "set-url", "github", str(tmp_path / "nowhere.git"))
    assert rig.run() == 1
    assert "couldn't read" in capsys.readouterr().out
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "public"], cwd=rig.repo).returncode != 0


@pytest.mark.parametrize("word", ["pat.example", "PAT.EXAMPLE", f"pat.example@{GMAIL}", "friend@example.org", "friend"])
def test_the_owners_email_from_git_is_refused_and_never_printed(rig, capsys, word):
    # pat.example = `git config user.email`; friend = the author email of HEAD (the rig commits as that)
    rig.write("a.txt", f"contact {word}\n")
    rig.commit("Add contact")
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "your email (4 terms): 1 files" in out and "private terms" in out
    assert "pat.example" not in out.lower() and "friend" not in out.lower() and "a.txt" in out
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
    rig.commit(f"{msg} qwxz")                         # the message is not scanned yet: it must not be printed
    assert rig.run() == 1
    out = capsys.readouterr().out
    assert "mid-work" in out and "qwxz" not in out


def test_a_missing_or_stale_zip_tells_you_to_run_release(rig, capsys):
    (rig.repo / "dist" / "Connor-0.1.0.zip").unlink()
    assert rig.run() == 1
    assert "release.py" in capsys.readouterr().out
    rig.zip("0.1.0")
    z = rig.repo / "dist" / "Connor-0.1.0.zip"
    os.utime(z, (1_000_000, 1_000_000))
    assert rig.run() == 1
    assert "older than HEAD" in capsys.readouterr().out


@pytest.mark.parametrize("state, said", [("missing", "doesn't exist"), ("stale", "older than HEAD")])
def test_a_missing_or_stale_installer_refuses_before_anything_is_pushed(rig, capsys, state, said):
    exe = rig.repo / "dist" / "Connor-Setup-0.1.0.exe"
    if state == "missing":
        exe.unlink()
    else:
        os.utime(exe, (1_000_000, 1_000_000))
    assert rig.run("--push", "--notes", str(rig.notes)) == 1
    out = capsys.readouterr().out
    assert "Connor-Setup-0.1.0.exe" in out and said in out and "release.py" in out
    assert rig.bare_main() is None and rig.calls() == []
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "public"], cwd=rig.repo).returncode != 0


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
