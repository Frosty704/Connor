"""Dev check: install one Python MCP package with Connor's uv into a throwaway base folder
(data/scratch/uv-check), print what Connor would use as the server command, then delete it.

    python scripts/uv_install_check.py <package spec>
"""
import asyncio
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))
from connor.modules.mcp_servers import install as I  # noqa: E402

base = ROOT / "data" / "scratch" / "uv-check"
I.base_dir = lambda: base                       # throwaway location (still inside the Connor folder)


async def main(spec: str) -> None:
    lines = []
    try:
        r = await I.install(spec, progress=lines.append, kind="uv")
        print("ok:", {k: r[k] for k in ("package", "version", "command", "args", "name", "folder")})
        print("bins:", [b["name"] for b in r["bins"]])
        print("python used/downloaded:", [p.name for p in (base / ".uv-python").glob("*")] or "system Python")
    except I.InstallError as e:
        print("FAILED:", e)
        print("\n".join(lines[-8:]))


asyncio.run(main(sys.argv[1]))
