"""Dev check: Connor-private MCP installs, configured servers, and other clients' configs untouched."""
import json
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

print("== tools/mcp")
d = ROOT / "tools" / "mcp"
for p in sorted(d.iterdir()) if d.exists() else []:
    print("  ", p.name)

print("== configured servers")
s = json.loads((ROOT / "data" / "settings.json").read_text(encoding="utf-8"))
m = s.get("modules", {})
print("   enabled:", m.get("enabled"))
for sv in (m.get("mcp_servers", {}) or {}).get("servers") or []:
    shown = {k: v for k, v in sv.items() if k not in ("env", "integration_settings")}
    print("  ", shown, "| env keys:", sorted((sv.get("env") or {}).keys()))

print("== other MCP clients' config files (last modified)")
home = Path(os.environ["USERPROFILE"])
cands = [home / ".config" / "opencode", Path(os.environ["APPDATA"]) / "opencode",
         Path(os.environ["LOCALAPPDATA"]) / "opencode", home / ".claude.json",
         Path(os.environ["APPDATA"]) / "Claude" / "claude_desktop_config.json"]
for c in cands:
    files = [c] if c.is_file() else [p for p in c.glob("*") if p.is_file()] if c.is_dir() else []
    for f in files:
        print(f"   {time.strftime('%Y-%m-%d %H:%M', time.localtime(f.stat().st_mtime))}  {f}")

print("== 'opencode' mentioned in changed/new repo files")
names = subprocess.run(["git", "diff", "--name-only"], cwd=ROOT, capture_output=True, text=True).stdout.split()
names += subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], cwd=ROOT,
                        capture_output=True, text=True).stdout.split()
for n in names:
    p = ROOT / n
    if p.is_file() and p.suffix in (".py", ".js", ".md", ".css", ".html", ".json", ".ps1"):
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if "opencode" in line.lower():
                print(f"   {n}:{i}: {line.strip()[:120]}")
