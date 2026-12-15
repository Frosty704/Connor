"""Well-known filesystem locations. Everything Connor writes lives under the Connor/ root."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]          # Connor/
CORE = ROOT / "core"
APP = ROOT / "app"
VR_DIR = ROOT / "vr"
MODELS = ROOT / "models"
TOOLS = ROOT / "tools"
DATA = ROOT / "data"
CAPTURES = DATA / "captures"
LOGS = DATA / "logs"
CACHE = DATA / "cache"
DB_PATH = DATA / "connor.sqlite3"
SETTINGS_PATH = DATA / "settings.json"
RUNTIME_PATH = DATA / "runtime.json"   # port/token of the running core (for dev tools)
USER_MODULES = ROOT / "modules"        # installed user modules (hot-swappable): modules/<id>/
MODULES_DEV = ROOT / "modules-dev"     # workspace for writing modules (AGENTS.md, template/)
MODULES_TRASH = DATA / "modules_trash" # removed user modules: <id>-<timestamp>/


def ensure_dirs() -> None:
    for p in (MODELS, DATA, CAPTURES, LOGS, CACHE):
        p.mkdir(parents=True, exist_ok=True)
