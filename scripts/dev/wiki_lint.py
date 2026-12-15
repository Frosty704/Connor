"""Check the wiki: format, links, orphans, citations, private terms. Reads only.

    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\wiki_lint.py <the vault's wiki folder>
"""
import collections
import os
import pathlib
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ROOT, private_terms  # noqa: E402

root = pathlib.Path(sys.argv[1])
pages = {p.stem: p for p in root.rglob("*.md")}
print("pages:", len(pages), collections.Counter(p.parent.name for p in pages.values()))
LINK = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")
inbound = collections.Counter()
broken = collections.defaultdict(set)
fmt, names = [], []
for stem, p in pages.items():
    t = p.read_text(encoding="utf-8")
    if stem in ("index", "log"):
        continue
    if not re.fullmatch(r"[a-z0-9-]+", stem):
        names.append(stem)
    miss = [m for m, rx in (("title", r"^# "), ("summary", r"^\*\*Summary\*\*:"), ("sources", r"^\*\*Sources\*\*:"),
                            ("updated", r"^\*\*Last updated\*\*:"), ("rule", r"^---\s*$"), ("related", r"^## Related pages"))
            if not re.search(rx, t, re.M)]
    if miss:
        fmt.append((stem, miss))
    if not re.search(r"\(source: ", t):
        fmt.append((stem, ["no citations"]))
for stem, p in pages.items():
    for target in set(LINK.findall(p.read_text(encoding="utf-8"))):
        target = target.strip()
        if target not in pages:
            broken[target].add(stem)
        elif target != stem:
            inbound[target] += 1
print("bad names:", names)
print("format problems:", fmt)
print("broken links:", {k: sorted(v)[:3] for k, v in broken.items()})
print("orphans:", [s for s in pages if s not in ("index", "log") and inbound[s] == 0])
rawdir = root.parent / "raw" / "connor"
bad = collections.Counter()
for stem, p in pages.items():
    for c in re.findall(r"\(source: ([^)]+)\)", p.read_text(encoding="utf-8")):
        for f in re.split(r"[,;]\s*", c):
            f = f.strip().strip("`").split(":")[0].split(" ")[0].replace("\\", "/")
            if f and not (rawdir / f).exists() and not (ROOT / f).exists():
                bad[f] += 1
print("citations not found:", bad.most_common(25))
rx = private_terms()
if rx is None:
    print("PRIVATE SCAN DID NOT RUN: no data/private_terms.txt")
else:
    print("private terms:", [s for s, p in pages.items() if rx.search(p.read_text(encoding="utf-8"))][:20])
print("placeholders:", [s for s, p in pages.items() if re.search(r"\bTODO\b|\bTBD\b|lorem ipsum", p.read_text(encoding="utf-8"))])
