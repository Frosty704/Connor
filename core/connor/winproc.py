"""Child processes Connor owns: hidden launch, a kill-on-close job object, Windows command
resolution without PowerShell.

* `Job` - a Windows job object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE. Every process assigned
  to it (and everything those processes start) dies when the job handle is closed - also when
  the core crashes or is killed, because Windows closes the handle then. No-op elsewhere.
* `spawn(argv, job=...)` - start a process with no console window (CREATE_NO_WINDOW), suspended
  until it is inside the job (so not even a grandchild started in its first instant escapes),
  then resumed.
* `resolve_command(command, args)` - turn "node" / "npx" / "some-tool" into an argv that runs
  without PowerShell: .exe found on PATH as-is; npm's `.cmd` shims (npx, npm, globally installed
  tools) are unwrapped to `node.exe <script.js>`; `.ps1` is refused (script execution is often
  disabled, and a .ps1 shim is never needed).
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

log = logging.getLogger(__name__)

CREATE_NO_WINDOW = 0x08000000
CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
WIN = sys.platform == "win32"

EXE_EXTS = (".exe", ".com")
SHIM_EXTS = (".cmd", ".bat")
CMD_UNSAFE = re.compile(r'[&|<>^%"!\r\n]')       # cmd.exe metacharacters (args of a .cmd fallback)


# --------------------------------------------------------------------------- job object
class Job:
    """Windows job object with KILL_ON_JOB_CLOSE: every process assigned to it (and its
    children) dies when the job is closed or the core exits, even on a crash."""

    def __init__(self):
        self.handle = None
        if not WIN:
            return
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            h = k32.CreateJobObjectW(None, None)
            if not h:
                return

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class IOC(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

            class EXT(ctypes.Structure):
                _fields_ = [("Basic", BASIC), ("Io", IOC), ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]
            info = EXT()
            info.Basic.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(wintypes.HANDLE(h), 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(wintypes.HANDLE(h))
                return
            self.handle, self._k32, self._wt = h, k32, wintypes
        except Exception:
            log.debug("job object unavailable", exc_info=True)

    def assign(self, proc: subprocess.Popen) -> bool:
        if self.handle is None:
            return False
        try:
            return bool(self._k32.AssignProcessToJobObject(self._wt.HANDLE(self.handle),
                                                           self._wt.HANDLE(int(proc._handle))))
        except Exception:
            return False

    def kill_all(self) -> None:
        if self.handle is not None:
            try:
                self._k32.TerminateJobObject(self._wt.HANDLE(self.handle), 1)
            except Exception:
                pass

    def close(self) -> None:
        """Close the handle: with KILL_ON_JOB_CLOSE, whatever still runs in the job dies now."""
        h, self.handle = self.handle, None
        if h is not None:
            try:
                self._k32.CloseHandle(self._wt.HANDLE(h))
            except Exception:
                pass


def _resume(proc: subprocess.Popen) -> None:
    import ctypes
    from ctypes import wintypes
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    ntdll.NtResumeProcess(wintypes.HANDLE(int(proc._handle)))


# --------------------------------------------------------------------------- launching
def spawn(argv: list[str], *, env: dict[str, str] | None = None, cwd: str | Path | None = None,
          job: Job | None = None, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
          stderr=subprocess.PIPE) -> subprocess.Popen:
    """Start argv hidden (no console window), inside `job` when given. Raises OSError."""
    if not WIN:
        return subprocess.Popen(argv, env=env, cwd=cwd, stdin=stdin, stdout=stdout, stderr=stderr,
                                start_new_session=True)
    flags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    suspended = job is not None and job.handle is not None
    if suspended:
        flags |= CREATE_SUSPENDED
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0                                   # SW_HIDE (for children that make windows)
    proc = subprocess.Popen(argv, env=env, cwd=cwd, stdin=stdin, stdout=stdout, stderr=stderr,
                            creationflags=flags, startupinfo=si)
    if suspended:
        try:
            if not job.assign(proc):
                log.warning("could not put pid %s into its job object", proc.pid)
        finally:
            try:
                _resume(proc)
            except Exception:
                proc.kill()
                raise
    return proc


# --------------------------------------------------------------------------- command resolution
def _which(name: str) -> Path | None:
    """PATH lookup that only accepts programs Windows can start directly (.exe/.com) or a
    .cmd/.bat shim - never a .ps1 or an extension-less sh script."""
    p = Path(name)
    if p.suffix.lower() in EXE_EXTS + SHIM_EXTS:
        found = shutil.which(name)
        return Path(found) if found else None
    for ext in EXE_EXTS + SHIM_EXTS:
        found = shutil.which(name + ext)
        if found:
            return Path(found)
    return None


def node_exe(near: Path | None = None) -> Path | None:
    if near is not None and (near / "node.exe").exists():
        return near / "node.exe"
    return _which("node")


_SHIM_TARGET = re.compile(r'"%(?:~?dp0)%\\?([^"%]+?\.(?:js|cjs|mjs|exe))"', re.I)


def shim_target(cmd: Path) -> list[str] | None:
    """The real program behind an npm `.cmd` shim -> argv prefix, or None if unknown."""
    name = cmd.stem.lower()
    if name in ("npm", "npx"):
        cli = cmd.parent / "node_modules" / "npm" / "bin" / f"{name}-cli.js"
        node = node_exe(cmd.parent)
        if cli.exists() and node is not None:
            return [str(node), str(cli)]
    try:
        text = cmd.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _SHIM_TARGET.search(text)
    if not m:
        return None
    target = (cmd.parent / m.group(1).replace("/", "\\")).resolve()
    if not target.exists():
        return None
    if target.suffix.lower() == ".exe":
        return [str(target)]
    node = node_exe(cmd.parent)
    return [str(node), str(target)] if node is not None else None


def resolve_command(command: str, args: list[str] | None = None) -> list[str]:
    """argv for `command args...` that runs without PowerShell. Raises ValueError /
    FileNotFoundError with a user-facing message."""
    args = [str(a) for a in (args or [])]
    c = str(command or "").strip().strip('"')
    if not c:
        raise ValueError("no command set")
    if c.lower().endswith(".ps1"):
        raise ValueError("PowerShell scripts can't be launched; use the program itself (node, python, an .exe)")
    p = Path(c)
    if p.is_absolute() or "\\" in c or "/" in c:
        found = p if p.is_file() else next((p.with_name(p.name + e) for e in EXE_EXTS + SHIM_EXTS
                                            if p.with_name(p.name + e).is_file()), None)
    else:
        found = _which(c)
    if found is None:
        raise FileNotFoundError(f"'{c}' was not found (not on PATH and no such file)")
    ext = found.suffix.lower()
    if ext == ".ps1":
        raise ValueError("PowerShell scripts can't be launched")
    if WIN and ext in SHIM_EXTS:
        real = shim_target(found)
        if real:
            return real + args
        bad = [a for a in args if CMD_UNSAFE.search(a)]
        if bad:
            raise ValueError(f"{found.name} is a batch file and an argument contains characters cmd.exe "
                             "would interpret; run the program it wraps instead")
    if WIN and not ext and found.exists():
        raise ValueError(f"{found} has no extension Windows can start (an sh script?)")
    return [str(found)] + args


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a third-party child: Connor's own variables and anything that looks
    like a credential are left out; `extra` (already resolved) is added on top."""
    drop = re.compile(r"(?i)(^CONNOR_|API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD)")
    env = {k: v for k, v in os.environ.items() if not drop.search(k)}
    env.update(extra or {})
    return env
