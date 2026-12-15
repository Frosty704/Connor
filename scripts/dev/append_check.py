"""Native Element.append() prints a bare null, undefined or array as text ("[object HTMLDivElement]"). Lists
top-level arguments of `.append(` that can be one. The dom.js `h()` helper takes those, so a hit whose argument
starts with h( is fine.

    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\append_check.py
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ROOT  # noqa: E402

SUSPECT = re.compile(r"(:\s*null\s*$|^null$|\?\s*null\s*:|:\s*undefined\s*$|&&\s*h\()|\)\.map\(|^\w[\w.]*\.map\(")
call = re.compile(r"\.append\(")
for f in (ROOT / "app").rglob("*.js"):
    if "node_modules" in f.parts:
        continue
    src = f.read_text(encoding="utf-8", errors="ignore")
    for m in call.finditer(src):
        i, depth, args, cur, quote = m.end(), 1, [], "", None
        while i < len(src) and depth:
            c = src[i]
            if quote:
                if c == "\\":
                    cur += c + src[i + 1]
                    i += 2
                    continue
                if c == quote:
                    quote = None
            elif c in "'\"`":
                quote = c
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                depth -= 1
                if not depth:
                    break
            elif c == "," and depth == 1:
                args.append(cur)
                cur = ""
                i += 1
                continue
            cur += c
            i += 1
        args.append(cur)
        for a in (x.strip() for x in args):
            if not a.startswith(("...", "h(")) and SUSPECT.search(a):
                short = " ".join(a.split())[:110]
                print(f"{f.relative_to(ROOT)}:{src.count(chr(10), 0, m.start()) + 1}: {short}")
print("done")
