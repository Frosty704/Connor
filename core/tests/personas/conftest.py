"""Profile test fixtures live in profile_helpers.py (importable by tests by name)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from profile_helpers import core, fake_llm, isolated, svc  # noqa: E402,F401
