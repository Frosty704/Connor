"""The retrieval code moved to connor/personas/retrieve.py, because profiles outside this module use
it too. These names stay so the module's own code doesn't have to care."""
from __future__ import annotations

from ....personas.retrieve import (CTX_WINDOW_S, REPLY_GAP_S, TOKEN_RX, ExampleIndex, Pair,  # noqa: F401
                                   build_pairs, format_examples, pairs_from_examples, tokenize)
