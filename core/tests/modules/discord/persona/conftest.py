"""Persona test fixtures live in persona_helpers.py (importable by tests by name)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from persona_helpers import core, isolated, settings  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _laughs_allowed(request, monkeypatch):
    """Most persona tests feed canned replies like "lmao not again" and check the exact text
    sent; the random laughter limiter is tested on its own in test_laughter.py."""
    if request.module.__name__.endswith("test_laughter"):
        return
    from connor.modules.discord.persona.service import PersonaService
    monkeypatch.setattr(PersonaService, "_laugh_allowed", lambda self, recent, rate: True)
