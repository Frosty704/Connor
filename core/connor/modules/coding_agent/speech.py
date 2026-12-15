"""What Connor may say out loud about a coding task. Spoken text never contains file paths, file
names, commands, URLs, code or IDs (they are unreadable as speech and may be private); those stay
in the card and the confirm dialog's detail."""
from __future__ import annotations

from ...speakable import first_sentence, looks_like_question, speakable  # noqa: F401  (shared text rules)

_ACTION = {"edit": ("edit", "file"), "delete": ("delete", "file"), "move": ("move", "file"),
           "read": ("read", "file")}
TITLES = {"edit": "Allow edit?", "delete": "Allow delete?", "move": "Allow move?", "execute": "Allow command?",
          "fetch": "Allow web access?", "read": "Allow reading files?", "search": "Allow search?",
          "switch_mode": "Allow mode switch?"}


def permission_title(kind: str) -> str:
    return TITLES.get(kind, "Allow coding agent action?")


def permission_spoken(kind: str, n_files: int, project: str) -> str:
    """"The coding agent wants to edit 3 files in <project>. Allow?" - no paths, no commands."""
    if kind in _ACTION:
        verb, noun = _ACTION[kind]
        what = f"{verb} a {noun}" if n_files <= 1 else f"{verb} {n_files} {noun}s"
    else:
        what = {"execute": "run a command", "fetch": "fetch something from the web", "search": "search the project",
                "switch_mode": "switch its mode", "think": "think it through"}.get(kind, "use a tool")
    where = speakable(project, 60)
    return f"The coding agent wants to {what}{f' in {where}' if where else ''}. Allow?"
