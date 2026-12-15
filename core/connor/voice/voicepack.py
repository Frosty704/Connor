"""Voice packages: the `<id>.connorvoice` folders a character voice arrives in (made by the trainer app).

Connor never makes a voice. It finds them in `data/voices/*.connorvoice/`, checks them, and hands the files to
the Pocket or GPT-SoVITS engine. Standard library only (the trainer app may carry a copy of this file), and no
import from the rest of Connor except `paths`, so core and tests can use it anywhere.

The contract (design doc section 5, as amended by section 0: there is no consent field, and a manifest that
still has one is accepted and the field ignored):

    <id>.connorvoice/            id: ^[a-z0-9][a-z0-9_-]{0,47}$ ; flat: no subfolders, no links
        manifest.json            UTF-8 JSON object, at most 64 KB
        <files listed in manifest["files"]>      names ^[a-z0-9][a-z0-9._-]{0,63}$

    {"format": "connorvoice", "format_version": 1, "id": ..., "name": ..., "engine": "pocket" | "gptsovits",
     "files": {"<name>": {"bytes": N, "sha256": "<64 hex>"}},
     "pocket": {"model": "english" | "english_2026-10", "state": "<name>", ...},
     "gptsovits": {"version": "v2Pro", "gpt_weights": "<name>", "sovits_weights": "<name>",
                   "reference": {"audio": "<name>", "text": "...", "lang": "en"}, "text_lang": "en", ...}}

What other modules use (stable):

    get(voice_id) -> VoicePack | None        None: no such folder. A voice that fails a cheap check is returned
                                             with `problem` set (plain sentence): treat it as unavailable.
    scan() -> list[VoicePack]                every `data/voices/*.connorvoice`, sorted by name
    unusable_reason(voice_id, engine) -> str "" when that engine can speak that voice, else why not (plain words)
    VoicePack.pocket_state() -> Path | None  the Pocket state file
    VoicePack.gsv() -> dict | None           {gpt, sovits, ref_audio, ref_text, ref_lang, text_lang}
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import pickletools
import re
import shutil
import stat
import struct
import threading
import time
import wave
import zipfile
import zlib
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from .. import paths

log = logging.getLogger(__name__)

FORMAT = "connorvoice"
FORMAT_VERSION = 1                          # the highest manifest version this Connor reads
ENGINES = ("pocket", "gptsovits")
SUFFIX = ".connorvoice"
MANIFEST = "manifest.json"
MANIFEST_MAX = 64 * 1024
NAME_MAX = 60

MB = 1024 * 1024
STATE_MAX = 40 * MB                         # a Pocket voice state
WEIGHT_MAX = 400 * MB                       # each GPT-SoVITS weight file
REF_MAX = 5 * MB                            # the reference clip
OTHER_MAX = 5 * MB                          # anything else a manifest lists
MAX_FILES = 8
PICKLE_MAX = 4 * MB                         # the pickle stream inside a weight file (real ones: under 100 KB)
SPARE_MB = 100                              # free space kept beyond a copy

# Pocket: a state only works with the weights it was made with. These two names are the same weights.
POCKET_MODELS = ("english", "english_2026-10")
POCKET_LAYERS = 6
POCKET_MAX_FRAMES = 450                     # 36 s of voice; run 3 of the benchmark broke past about 35 s
BUILTIN_POCKET = {"builtin:alba": "Alba"}   # the one voice that comes with the ungated Pocket files
DEFAULT_POCKET_VOICE = "builtin:alba"

REF_SECONDS = (3.0, 10.0)
REF_TEXT_MAX = 300

_ID_RX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_FILE_RX = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SHA_RX = re.compile(r"^[0-9a-f]{64}$")
_STATE_KEY_RX = re.compile(r"^transformer\.layers\.(\d{1,3})\.self_attn/(cache|offset|pad|current_end)$")
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$")

# GPT-SoVITS weight files are Python pickles and the package loads them with weights_only=False, so a crafted
# file runs code. These are the only globals the real files use (the benchmark's fine-tuned voice: three GPT .ckpt
# and two SoVITS .pth, checked by scripts/dev/check_voice_pickles.py). Anything else is refused without loading
# the file.
PICKLE_ALLOWED = frozenset({
    ("collections", "OrderedDict"),
    ("torch._utils", "_rebuild_tensor_v2"),
    ("torch", "HalfStorage"),
    ("utils", "HParams"),
})
# torch.save writes the zip's very first bytes as "PK"; GPT-SoVITS rewrites them as a version tag ("05" for v2Pro).
_ZIP_MAGICS = (b"PK", b"05")
_ZIP_HEADS = (b"PK\x03\x04", b"05\x03\x04")      # torch._is_zipfile reads four bytes, not two
# torch.load opens "<prefix>/data.pkl" and compares entry names without regard to case, so any entry that ends in
# .pkl in any case is scanned, and the only name a pickle may have is exactly this one.
_PICKLE_ENTRY = re.compile(r"^[^/\\]+/data\.pkl$")

_DTYPE_SIZE = {"F32": 4, "I64": 8}
_STRING_OPS = {"SHORT_BINUNICODE", "BINUNICODE", "BINUNICODE8", "UNICODE", "SHORT_BINSTRING", "BINSTRING", "STRING"}

_lock = threading.Lock()


class VoicePackError(Exception):
    """A voice that can't be used, as one plain sentence for the person importing it."""


class VoicePackExists(VoicePackError):
    """Import found a voice with that id already; the caller asks before replacing it."""

    def __init__(self, pack: "VoicePack"):
        super().__init__(f"A voice called {pack.name} is already imported.")
        self.pack = pack


# --------------------------------------------------------------------------- locations
def voices_dir() -> Path:
    """data/voices, read at call time so tests can point paths.DATA (or this function) elsewhere."""
    return paths.DATA / "voices"


def __getattr__(name: str):             # VOICES_DIR as the design doc names it, without freezing the path at import
    if name == "VOICES_DIR":
        return voices_dir()
    raise AttributeError(name)


def valid_id(voice_id: Any) -> bool:
    return isinstance(voice_id, str) and bool(_ID_RX.match(voice_id))


def folder_of(voice_id: str) -> Path:
    if not valid_id(voice_id):
        raise VoicePackError("That isn't a voice id.")
    return voices_dir() / f"{voice_id}{SUFFIX}"


# --------------------------------------------------------------------------- the dataclass
@dataclass
class VoicePack:
    id: str
    name: str
    engine: str
    path: Path
    manifest: dict = field(default_factory=dict)
    problem: str = ""                  # "" = fine; else a plain sentence and the voice can't speak

    @property
    def ok(self) -> bool:
        return not self.problem

    def file(self, name: str) -> Path:
        return self.path / name

    def size_bytes(self) -> int:
        files = self.manifest.get("files")
        if not isinstance(files, dict):
            return 0
        return sum(int(v["bytes"]) for v in files.values() if isinstance(v, dict) and isinstance(v.get("bytes"), int))

    def pocket_state(self) -> Path | None:
        blk = self.manifest.get("pocket")
        if self.engine != "pocket" or not isinstance(blk, dict) or not isinstance(blk.get("state"), str):
            return None
        return self.file(blk["state"])

    def gsv(self) -> dict | None:
        blk = self.manifest.get("gptsovits")
        if self.engine != "gptsovits" or not isinstance(blk, dict):
            return None
        ref = blk.get("reference") if isinstance(blk.get("reference"), dict) else {}
        try:
            return {"gpt": self.file(blk["gpt_weights"]), "sovits": self.file(blk["sovits_weights"]),
                    "ref_audio": self.file(ref["audio"]), "ref_text": str(ref["text"]),
                    "ref_lang": str(ref.get("lang") or "en"), "text_lang": str(blk.get("text_lang") or "en")}
        except (KeyError, TypeError):
            return None

    def to_row(self) -> dict:
        """What the Voice and Voices tabs show: no paths."""
        made = self.manifest.get("made_with") if isinstance(self.manifest.get("made_with"), dict) else {}
        src = self.manifest.get("source") if isinstance(self.manifest.get("source"), dict) else {}
        return {"id": self.id, "name": self.name, "engine": self.engine, "problem": self.problem,
                "mb": round(self.size_bytes() / MB, 1), "created": str(self.manifest.get("created") or ""),
                "made_with": f"{made.get('app', '')} {made.get('version', '')}".strip(),
                "seconds": src.get("seconds") if isinstance(src.get("seconds"), (int, float)) else None}


# --------------------------------------------------------------------------- small checks
def _is_link(p: Path) -> bool:
    """A symlink, or a Windows junction / other reparse point."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _regular_file(p: Path) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not _is_link(p)


def _file_name_ok(name: Any) -> bool:
    return (isinstance(name, str) and bool(_FILE_RX.match(name)) and not name.endswith(".")
            and not _RESERVED.match(name) and name != MANIFEST)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_manifest(folder: Path) -> dict:
    mp = folder / MANIFEST
    if not _regular_file(mp):
        raise VoicePackError("The voice has no manifest.json.")
    try:
        with open(mp, "rb") as f:
            raw = f.read(MANIFEST_MAX + 1)
    except OSError:
        raise VoicePackError("The voice's manifest.json can't be read.") from None
    if len(raw) > MANIFEST_MAX:
        raise VoicePackError("The voice's manifest.json is too big to be a real one.")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        raise VoicePackError("The voice's manifest.json isn't valid JSON.") from None
    if not isinstance(data, dict):
        raise VoicePackError("The voice's manifest.json isn't a JSON object.")
    return data


# --------------------------------------------------------------------------- the manifest
def _cap_for(name: str, roles: dict[str, str]) -> int:
    return {"state": STATE_MAX, "weights": WEIGHT_MAX, "ref": REF_MAX}.get(roles.get(name, ""), OTHER_MAX)


def _check_manifest(m: dict, folder_id: str) -> tuple[str, dict[str, str]]:
    """The structural rules, no files touched. Returns (engine, {file name: role}) or raises."""
    if m.get("format") != FORMAT:
        raise VoicePackError("This isn't a Connor voice package.")
    v = m.get("format_version")
    if not _is_int(v) or v < 1:
        raise VoicePackError("The voice's format version isn't a whole number from 1 up.")
    if v > FORMAT_VERSION:
        raise VoicePackError("This voice was made by a newer trainer. Update Connor.")
    vid = m.get("id")
    if not valid_id(vid):
        raise VoicePackError("The voice's id isn't a short lower-case name.")
    if vid != folder_id:
        raise VoicePackError("The voice's folder name doesn't match the id inside it.")
    name = m.get("name")
    if not isinstance(name, str) or not name.strip():
        raise VoicePackError("The voice has no name.")
    if len(name) > NAME_MAX:
        raise VoicePackError(f"The voice's name is longer than {NAME_MAX} characters.")
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise VoicePackError("The voice's name has control characters in it.")
    engine = m.get("engine")
    if engine not in ENGINES:
        raise VoicePackError("This voice is for an engine this Connor doesn't have.")
    files = m.get("files")
    if not isinstance(files, dict) or not files:
        raise VoicePackError("The voice lists no files.")
    if len(files) > MAX_FILES:
        raise VoicePackError("The voice lists too many files.")
    for fname, meta in files.items():
        if not _file_name_ok(fname):
            raise VoicePackError("The voice lists a file with a name that isn't allowed.")
        if not isinstance(meta, dict) or not _is_int(meta.get("bytes")) or meta["bytes"] < 1:
            raise VoicePackError("The voice lists a file without a size.")
        if not isinstance(meta.get("sha256"), str) or not _SHA_RX.match(meta["sha256"]):
            raise VoicePackError("The voice lists a file without a proper checksum.")

    roles: dict[str, str] = {}

    def need(blk: dict, key: str, role: str) -> str:
        n = blk.get(key)
        if not isinstance(n, str) or n not in files:
            raise VoicePackError(f"The voice's {engine} settings name a file that isn't in its file list.")
        roles[n] = role
        return n

    if engine == "pocket":
        blk = m.get("pocket")
        if not isinstance(blk, dict):
            raise VoicePackError("The voice has no Pocket settings.")
        if blk.get("model") not in POCKET_MODELS:
            raise VoicePackError("This voice was made for a Pocket model this Connor doesn't use.")
        need(blk, "state", "state")
    else:
        blk = m.get("gptsovits")
        if not isinstance(blk, dict):
            raise VoicePackError("The voice has no GPT-SoVITS settings.")
        if blk.get("version") != "v2Pro":
            raise VoicePackError("This voice isn't a GPT-SoVITS v2Pro voice, the only kind Connor speaks.")
        a = need(blk, "gpt_weights", "weights")
        b = need(blk, "sovits_weights", "weights")
        ref = blk.get("reference")
        if not isinstance(ref, dict):
            raise VoicePackError("The voice has no reference clip.")
        c = need(ref, "audio", "ref")
        if len({a, b, c}) != 3:
            raise VoicePackError("The voice uses one file for two jobs.")
        text = ref.get("text")
        if not isinstance(text, str) or not (1 <= len(text.strip()) <= REF_TEXT_MAX):
            raise VoicePackError(f"The words spoken in the reference clip must be 1 to {REF_TEXT_MAX} characters.")
        if ref.get("lang") != "en" or blk.get("text_lang") != "en":
            raise VoicePackError("Connor speaks English with GPT-SoVITS voices, and this one isn't English.")
    return engine, roles


def _cheap_files(m: dict, folder: Path, roles: dict[str, str]) -> None:
    """Every listed file is there, a regular file, the stated size and under its cap."""
    for fname, meta in m["files"].items():
        p = folder / fname
        if not _regular_file(p):
            raise VoicePackError(f"The voice's file {fname} is missing.")
        size = os.lstat(p).st_size
        if size > _cap_for(fname, roles):
            raise VoicePackError(f"The voice's file {fname} is bigger than a real one can be.")
        if size != meta["bytes"]:
            raise VoicePackError(f"The voice's file {fname} is not the size its manifest says.")


# --------------------------------------------------------------------------- Pocket state
def safetensors_header(path: Path | str) -> dict:
    """The JSON header of a .safetensors file, read with the standard library (8-byte length, then JSON).
    Checks the header is consistent with the file: every tensor sits inside the data and nothing overlaps."""
    p = Path(path)
    try:
        size = os.lstat(p).st_size
        with open(p, "rb") as f:
            head = f.read(8)
            if len(head) < 8:
                raise VoicePackError("The voice's data file is too short to be real.")
            (n,) = struct.unpack("<Q", head)
            if n < 2 or n > 256 * 1024 or 8 + n > size:
                raise VoicePackError("The voice's data file doesn't start like a safetensors file.")
            raw = f.read(n)
    except OSError:
        raise VoicePackError("The voice's data file can't be read.") from None
    try:
        hdr = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise VoicePackError("The voice's data file has a damaged header.") from None
    if not isinstance(hdr, dict):
        raise VoicePackError("The voice's data file has a damaged header.")
    data_len = size - 8 - n
    spans = []
    for k, v in hdr.items():
        if k == "__metadata__":
            continue
        if (not isinstance(v, dict) or v.get("dtype") not in _DTYPE_SIZE or not isinstance(v.get("shape"), list)
                or not all(_is_int(x) and x >= 0 for x in v["shape"]) or not isinstance(v.get("data_offsets"), list)
                or len(v["data_offsets"]) != 2 or not all(_is_int(x) for x in v["data_offsets"])):
            raise VoicePackError("The voice's data file has a tensor this Connor doesn't know.")
        b, e = v["data_offsets"]
        count = 1
        for x in v["shape"]:
            count *= x
        if not 0 <= b <= e <= data_len or e - b != count * _DTYPE_SIZE[v["dtype"]]:
            raise VoicePackError("The voice's data file has a tensor that doesn't fit inside it.")
        spans.append((b, e))
    spans.sort()
    if any(spans[i][1] > spans[i + 1][0] for i in range(len(spans) - 1)):
        raise VoicePackError("The voice's data file has overlapping tensors.")
    return hdr


def _check_pocket_state(path: Path) -> None:
    hdr = safetensors_header(path)
    layers: dict[int, dict[str, dict]] = {}
    for k, v in hdr.items():
        if k == "__metadata__":
            continue
        m = _STATE_KEY_RX.match(k)
        if not m:
            raise VoicePackError("The voice's data file holds something that isn't a Pocket voice.")
        layers.setdefault(int(m.group(1)), {})[m.group(2)] = v
    if sorted(layers) != list(range(POCKET_LAYERS)):
        raise VoicePackError("The voice's data file doesn't have the layers of the Pocket model Connor uses.")
    frames = set()
    for parts in layers.values():
        if not {"cache", "offset", "pad"} <= parts.keys():
            raise VoicePackError("The voice's data file is missing part of a layer.")
        c = parts["cache"]
        s = c["shape"]
        if c["dtype"] != "F32" or len(s) != 5 or s[0] != 2 or s[1] != 1 or s[3] != 16 or s[4] != 64:
            raise VoicePackError("The voice's data file isn't shaped like a Pocket voice.")
        frames.add(s[2])
        for key in ("offset", "pad", "current_end"):
            t = parts.get(key)
            if t is not None and (t["dtype"] != "I64" or t["shape"] != [1]):
                raise VoicePackError("The voice's data file isn't shaped like a Pocket voice.")
    if len(frames) != 1:
        raise VoicePackError("The voice's layers don't agree on how long the voice is.")
    t = frames.pop()
    if not 1 <= t <= POCKET_MAX_FRAMES:
        raise VoicePackError("The voice is longer than Pocket can use without breaking up (about 36 seconds).")


# --------------------------------------------------------------------------- GPT-SoVITS files
def pickle_globals(path: Path | str | BinaryIO) -> list[tuple[str, str]]:
    """Every (module, name) the pickle streams inside a torch zip weight file would import, read with `zipfile`
    and `pickletools` and never loaded. Raises when the file isn't a torch zip, or a stream can't be read
    (an indirect global, a persistent id text or an extension code is read as unreadable, not as safe).
    `path` may also be an open binary file (the dev check builds a crafted one in memory)."""
    out: list[tuple[str, str]] = []
    try:
        with (nullcontext(path) if hasattr(path, "read") else open(Path(path), "rb")) as f:  # type: ignore[arg-type]
            f.seek(0)
            if f.read(4) not in _ZIP_HEADS:        # a tar whose first member is "PKpad" passes two bytes and is read as a tar
                raise VoicePackError("A model file isn't in the format GPT-SoVITS writes.")
            try:
                zf = zipfile.ZipFile(f)
                entries = zf.infolist()
            except zipfile.BadZipFile:
                raise VoicePackError("A model file isn't in the format GPT-SoVITS writes.") from None
            if not entries or min(i.header_offset for i in entries) != 0:      # bytes before the zip: torch tries tar first
                raise VoicePackError("A model file isn't in the format GPT-SoVITS writes.")
            names = [i.filename.lower() for i in entries]
            if len(set(names)) != len(names):        # two entries torch could not tell apart: which one it loads is a guess
                raise VoicePackError("A model file isn't in the format GPT-SoVITS writes.")
            infos = [i for i in entries if i.filename.lower().endswith(".pkl")]
            archive = entries[0].filename.split("/")[0]          # torch's archive name: the first entry's top folder
            if not infos or any(not _PICKLE_ENTRY.match(i.filename) or i.filename.split("/")[0] != archive for i in infos):
                raise VoicePackError("A model file isn't in the format GPT-SoVITS writes.")
            for i in infos:
                if i.file_size > PICKLE_MAX or i.compress_size > PICKLE_MAX:
                    raise VoicePackError("A model file holds more code-bearing data than a real one.")
                # zipfile's own reader checks the local header, which GPT-SoVITS damaged on purpose in the first
                # entry ("PK" -> "05"): read the stored bytes at the offset the central directory gives.
                f.seek(i.header_offset)
                lh = f.read(30)
                if len(lh) < 30 or lh[2:4] != b"\x03\x04" or lh[:2] not in _ZIP_MAGICS:
                    raise VoicePackError("A model file isn't in the format GPT-SoVITS writes.")
                nlen, elen = struct.unpack("<HH", lh[26:30])
                f.seek(i.header_offset + 30 + nlen + elen)
                raw = f.read(i.compress_size)
                if i.compress_type == 0:
                    data = raw
                elif i.compress_type == 8:
                    d = zlib.decompressobj(-15)
                    data = d.decompress(raw, PICKLE_MAX + 1)
                    if len(data) > PICKLE_MAX:
                        raise VoicePackError("A model file holds more code-bearing data than a real one.")
                else:
                    raise VoicePackError("A model file isn't in the format GPT-SoVITS writes.")
                if len(data) != i.file_size:
                    raise VoicePackError("A model file is damaged.")
                out.extend(_stream_globals(data))
    except OSError:
        raise VoicePackError("A model file can't be read.") from None
    except (zlib.error, ValueError, EOFError):
        raise VoicePackError("A model file is damaged.") from None
    return out


def _stream_globals(data: bytes) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    recent: list[tuple[str, Any]] = []          # the last two ops that aren't MEMOIZE
    for op, arg, _pos in pickletools.genops(data):
        n = op.name
        if n in ("GLOBAL", "INST"):
            mod, _, name = str(arg).partition(" ")
            found.append((mod, name))
        elif n == "STACK_GLOBAL":
            if len(recent) == 2 and all(r[0] in _STRING_OPS for r in recent):
                found.append((str(recent[0][1]), str(recent[1][1])))
            else:
                raise VoicePackError("A model file names code in a way Connor can't check.")
        elif n in ("EXT1", "EXT2", "EXT4", "PERSID"):
            raise VoicePackError("A model file names code in a way Connor can't check.")
        if n != "MEMOIZE":
            recent = (recent + [(n, arg)])[-2:]
    return found


def check_pickle(path: Path | str | BinaryIO) -> None:
    """Refuses a weight file whose pickle imports anything outside PICKLE_ALLOWED."""
    bad = sorted({f"{m}.{n}" for m, n in pickle_globals(path) if (m, n) not in PICKLE_ALLOWED})
    if bad:
        raise VoicePackError("A GPT-SoVITS model file in this voice contains code Connor won't run, so it was refused.")


def _check_reference(path: Path) -> None:
    try:
        with wave.open(str(path), "rb") as w:
            width, comp, rate, frames, ch = w.getsampwidth(), w.getcomptype(), w.getframerate(), w.getnframes(), w.getnchannels()
    except (wave.Error, EOFError, OSError):
        raise VoicePackError("The reference clip isn't a normal 16-bit WAV file.") from None
    if width != 2 or comp != "NONE" or ch not in (1, 2) or rate < 8000:
        raise VoicePackError("The reference clip isn't a normal 16-bit WAV file.")
    secs = frames / rate
    if secs < REF_SECONDS[0]:
        raise VoicePackError("The reference clip is shorter than 3 seconds.")
    if secs > REF_SECONDS[1]:
        raise VoicePackError("The reference clip is longer than 10 seconds.")


# --------------------------------------------------------------------------- validation
def validate(folder: Path | str, deep: bool = False) -> VoicePack:
    """Checks one `<id>.connorvoice` folder and returns it as a VoicePack, or raises VoicePackError.

    deep=False is the cheap check later scans make: the folder name, the manifest, that each listed file is there
    with the stated size. deep=True (import) also hashes every file, parses the Pocket state's header, reads the
    reference clip and scans the GPT-SoVITS pickles."""
    folder = Path(folder)
    fname = folder.name
    if not fname.endswith(SUFFIX) or not valid_id(fname[:-len(SUFFIX)]):
        raise VoicePackError(f"A voice folder must be called <name>{SUFFIX}, with a short lower-case name.")
    return _validate_as(folder, fname[:-len(SUFFIX)], deep)


def _validate_as(folder: Path, vid: str, deep: bool) -> VoicePack:
    """`validate` for a folder known by the id it is meant to have (an import checks its copy, `.incoming-<id>`)."""
    if not folder.is_dir() or _is_link(folder):
        raise VoicePackError("That voice isn't a folder.")
    m = _read_manifest(folder)
    engine, roles = _check_manifest(m, vid)
    _cheap_files(m, folder, roles)
    if deep:
        for name, meta in m["files"].items():
            if _sha256(folder / name) != meta["sha256"]:
                raise VoicePackError(f"The voice's file {name} is damaged: its checksum doesn't match.")
        if engine == "pocket":
            _check_pocket_state(folder / m["pocket"]["state"])
        else:
            blk = m["gptsovits"]
            _check_reference(folder / blk["reference"]["audio"])
            for key in ("gpt_weights", "sovits_weights"):
                check_pickle(folder / blk[key])
    return VoicePack(id=m["id"], name=m["name"].strip(), engine=engine, path=folder, manifest=m)


def _read_for_list(folder: Path) -> VoicePack:
    """One folder of data/voices as a row: a good voice, or a greyed one with its reason."""
    vid = folder.name[:-len(SUFFIX)]
    try:
        return validate(folder, deep=False)
    except VoicePackError as e:
        name, engine, m = vid, "", {}
        try:
            m = _read_manifest(folder)
            if isinstance(m.get("name"), str) and m["name"].strip():
                name = m["name"].strip()[:NAME_MAX]
            if m.get("engine") in ENGINES:
                engine = str(m["engine"])
        except VoicePackError:
            m = {}
        return VoicePack(id=vid, name=name, engine=engine, path=folder, manifest=m, problem=str(e))


# --------------------------------------------------------------------------- the interface other modules use
def scan() -> list[VoicePack]:
    """Every voice in data/voices, with the cheap checks; sorted by name. A voice that fails stays listed with
    `problem` set."""
    root = voices_dir()
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    out = []
    for p in entries:
        if p.name.endswith(SUFFIX) and valid_id(p.name[:-len(SUFFIX)]) and p.is_dir():
            out.append(_read_for_list(p))
    out.sort(key=lambda v: (v.name.casefold(), v.id))
    return out


def get(voice_id: str) -> VoicePack | None:
    """The imported voice with this id, or None when there is none (a built-in id such as `builtin:alba` is
    None too). A voice that fails a cheap check is returned with `problem` set: it counts as unavailable."""
    if not valid_id(voice_id):
        return None
    p = voices_dir() / f"{voice_id}{SUFFIX}"
    if not p.is_dir():
        return None
    return _read_for_list(p)


def unusable_reason(voice_id: str, engine: str) -> str:
    """\"\" when `engine` can speak `voice_id` as far as the voice itself goes (it exists, is for that engine and
    passes the cheap checks), else why not, in plain words. Whether the engine is installed is the engine's own
    business. An empty id means the engine's default: Pocket's built-in voice; GPT-SoVITS has none."""
    vid = voice_id or (DEFAULT_POCKET_VOICE if engine == "pocket" else "")
    if not vid:
        return "No GPT-SoVITS voice is chosen."
    if vid.startswith("builtin:"):
        if engine == "pocket" and vid in BUILTIN_POCKET:
            return ""
        return "That built-in voice doesn't exist." if engine == "pocket" else "GPT-SoVITS has no built-in voices."
    pack = get(vid)
    if pack is None:
        return "The chosen voice isn't imported (any more)."
    if pack.problem:
        return pack.problem
    if pack.engine != engine:
        return f"The chosen voice is a {'Pocket' if pack.engine == 'pocket' else 'GPT-SoVITS'} voice."
    return ""


def name_of(voice_id: str) -> str:
    """A voice's display name, for notices: the manifest's name, or the built-in's."""
    if voice_id in BUILTIN_POCKET:
        return BUILTIN_POCKET[voice_id]
    pack = get(voice_id)
    return pack.name if pack else ""


# --------------------------------------------------------------------------- import and remove
def inspect(src: Path | str) -> dict:
    """What the confirmation shows before anything is copied: the voice's name, engine and size, and whether one
    with that id is already imported. The structural checks only; the files are read by `import_folder`."""
    src = Path(src)
    if not src.name.endswith(SUFFIX) or not valid_id(src.name[:-len(SUFFIX)]):
        raise VoicePackError(f"Choose a voice folder: its name ends in {SUFFIX}.")
    if not src.is_dir() or _is_link(src):
        raise VoicePackError("That isn't a folder.")
    vid = src.name[:-len(SUFFIX)]
    m = _read_manifest(src)
    engine, roles = _check_manifest(m, vid)
    _cheap_files(m, src, roles)
    have = get(vid)
    pack = VoicePack(id=vid, name=m["name"].strip(), engine=engine, path=src, manifest=m)
    return {**pack.to_row(), "exists": have is not None, "exists_name": have.name if have else ""}


def _check_flat(src: Path) -> None:
    try:
        for e in os.scandir(src):
            if e.is_dir(follow_symlinks=False) or _is_link(Path(e.path)):
                raise VoicePackError("A voice folder can't have subfolders or links in it.")
    except OSError:
        raise VoicePackError("The voice folder can't be read.") from None


def _copy_capped(src: Path, dst: Path, cap: int) -> None:
    with open(src, "rb") as a, open(dst, "wb") as b:
        left = cap + 1
        while left > 0:
            chunk = a.read(min(1 << 20, left))
            if not chunk:
                break
            b.write(chunk)
            left -= len(chunk)
        else:
            raise VoicePackError("A file in the voice grew past the size it should have.")


def _rmtree(p: Path) -> None:
    """Delete a folder of ours; a link in its place is only unlinked, never followed."""
    if _is_link(p):
        try:
            os.unlink(p)
        except OSError:
            os.rmdir(p)
        return
    shutil.rmtree(p)


def import_folder(src: Path | str, replace: bool = False) -> VoicePack:
    """Copies a `<id>.connorvoice` folder the user picked into data/voices, checking it there, then renames it
    into place. Raises VoicePackExists when the id is already imported and `replace` is false. A failed import
    leaves nothing behind."""
    src = Path(src)
    info = inspect(src)                         # name, manifest and listed files, before anything is written
    vid = info["id"]
    _check_flat(src)
    m = _read_manifest(src)
    _, roles = _check_manifest(m, vid)
    root = voices_dir()
    dest = root / f"{vid}{SUFFIX}"
    with _lock:
        have = get(vid)
        if have is not None and not replace:
            raise VoicePackExists(have)
        root.mkdir(parents=True, exist_ok=True)
        need = sum(v["bytes"] for v in m["files"].values()) + SPARE_MB * MB
        free = shutil.disk_usage(root).free
        if free < need:
            raise VoicePackError(f"Not enough free disk space: this voice needs about {need // MB} MB free to import.")
        inc = root / f".incoming-{vid}"
        if inc.exists() or _is_link(inc):
            _rmtree(inc)
        old = root / f".old-{vid}"
        try:
            inc.mkdir()
            _copy_capped(src / MANIFEST, inc / MANIFEST, MANIFEST_MAX)
            for fname in m["files"]:
                s = src / fname
                if not _regular_file(s):
                    raise VoicePackError(f"The voice's file {fname} is missing.")
                _copy_capped(s, inc / fname, _cap_for(fname, roles))
            # the copy is what gets checked, so a file changed after the copy can't slip through
            pack = _validate_as(inc, vid, deep=True)
            if dest.exists() or _is_link(dest):
                if old.exists():
                    _rmtree(old)
                os.replace(dest, old)
            try:
                os.replace(inc, dest)
            except OSError:
                if old.exists() and not dest.exists():
                    os.replace(old, dest)
                raise
            if old.exists():
                _rmtree(old)
        except VoicePackError:
            _drop(inc)
            raise
        except OSError as e:
            _drop(inc)
            log.warning("voice import failed: %s", e)
            raise VoicePackError("The voice couldn't be copied into the Connor folder.") from None
    pack.path = dest
    log.info("voice imported: %s (%s)", vid, pack.engine)
    return pack


def _drop(p: Path) -> None:
    try:
        if p.exists() or _is_link(p):
            _rmtree(p)
    except OSError:
        log.warning("couldn't clean up %s", p)


def remove(voice_id: str) -> bool:
    """Deletes one imported voice's folder, and nothing else. True when there was one."""
    folder = folder_of(voice_id)
    with _lock:
        if not (folder.is_dir() or _is_link(folder)):
            return False
        try:
            _rmtree(folder)
        except OSError:
            raise VoicePackError("The voice couldn't be deleted. Another program may be using it.") from None
    log.info("voice removed: %s", voice_id)
    return True
