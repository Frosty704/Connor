"""Dev check: generate the directory summary for one configured stdio MCP server with the fast model
(one short LLM call; lists the server's tools, calls none of them).

    python scripts/mcp_summary_check.py <server name>
"""
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "scripts"))

from connor import llm  # noqa: E402
from connor.modules.mcp_servers import directory as D  # noqa: E402
from mcp_hint_check import tools_of  # noqa: E402

name = sys.argv[1]
s = json.loads((ROOT / "data" / "settings.json").read_text(encoding="utf-8"))
sv = next(x for x in s["modules"]["mcp_servers"]["servers"] if x["name"] == name)
env = {k: v for k, v in (sv.get("env") or {}).items() if not str(v).startswith("secret:")}
tools, instr = tools_of([sv["command"], *sv.get("args", [])], env)
model = s["llm"]["fast_model"]
print("model:", model, "| tools:", len(tools))
print("summary:", asyncio.run(D.llm_summary(llm.get_client(model), model, name, instr, tools)))
