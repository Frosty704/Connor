"""Write app/renderer/demo_schema.js from the settings models. Run after changing a field marked
advanced: core\\.venv\\Scripts\\python scripts\\make_demo_schema.py"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from connor.demo_schema import render  # noqa: E402

out = ROOT / "app" / "renderer" / "demo_schema.js"
out.write_bytes(render().encode("utf-8"))
print(f"wrote {out}")
