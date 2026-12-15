"""Make the pip-installed NVIDIA runtime wheels (cuBLAS, cuDNN, NVRTC) loadable on Windows.

ctranslate2 loads cublas64_12.dll / cudnn64_9.dll lazily via LoadLibrary. The
nvidia-* wheels put them in site-packages/nvidia/<lib>/bin, which is on neither
the DLL search path nor PATH. Must run before the first CUDA op in ctranslate2.
"""
from __future__ import annotations

import logging
import os
import sys
import sysconfig
from pathlib import Path

log = logging.getLogger(__name__)

_done = False
_handles: list = []   # keep AddDllDirectory cookies alive


def _nvidia_roots() -> list[Path]:
    roots: list[Path] = []
    try:
        import nvidia  # namespace package from the nvidia-* wheels
        roots += [Path(p) for p in getattr(nvidia, "__path__", [])]
    except Exception:
        pass
    for key in ("purelib", "platlib"):
        p = Path(sysconfig.get_paths()[key]) / "nvidia"
        if p.is_dir() and p not in roots:
            roots.append(p)
    return roots


def setup() -> list[str]:
    """Idempotent. Returns the directories added."""
    global _done
    if _done or sys.platform != "win32":
        return []
    _done = True
    added: list[str] = []
    for root in _nvidia_roots():
        for lib in ("cublas", "cudnn", "cuda_nvrtc", "cuda_runtime"):
            d = root / lib / "bin"
            if d.is_dir():
                try:
                    _handles.append(os.add_dll_directory(str(d)))
                except OSError as e:  # pragma: no cover
                    log.warning("add_dll_directory(%s) failed: %s", d, e)
                added.append(str(d))
    if added:
        os.environ["PATH"] = os.pathsep.join(added + [os.environ.get("PATH", "")])
        log.info("CUDA DLL dirs added: %s", ", ".join(added))
    else:
        log.info("no nvidia pip DLL dirs found (system CUDA will be used if present)")
    return added
