"""Tests of scripts/dev/persona_bench (the offline persona benchmark). Synthetic data only: invented names and chat,
and every model client is a stand-in, so nothing here can reach a model or the network."""
import os
import sys
from pathlib import Path

os.environ.setdefault("CONNOR_NO_BG_INDEX", "1")
ROOT = Path(__file__).resolve().parents[3]
for p in (ROOT / "scripts" / "dev", Path(__file__).parent):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
