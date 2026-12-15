import os
import sys
from pathlib import Path

os.environ.setdefault("CONNOR_NO_BG_INDEX", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
