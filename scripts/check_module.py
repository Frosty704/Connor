"""Check a Connor user module folder: manifest, imports (public API only), a probe that imports,
starts and stops the module in a separate throwaway core, and the module's own tests.

    core\\.venv\\Scripts\\python scripts\\check_module.py modules-dev\\my_module
    core\\.venv\\Scripts\\python scripts\\check_module.py <folder> --json        (machine-readable)
    core\\.venv\\Scripts\\python scripts\\check_module.py <folder> --no-tests

Prints PASS or FAIL with the reasons; exit code 0 = PASS. A module is done when this passes.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))

from connor.modules.check import main  # noqa: E402

if __name__ == "__main__":
    from connor.modules.check import hard_exit  # noqa: E402
    hard_exit(main())
