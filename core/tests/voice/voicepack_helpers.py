"""Builders for voice package tests: a Pocket state header, a tiny WAV, torch-like zips holding a pickle, and a whole
`<id>.connorvoice` folder. Stand-ins only; nothing here loads a pickle. Shared by test_voicepack.py and the tests
that need an imported voice in a folder of their own."""
import hashlib
import io
import json
import pickle
import struct
import wave
import zipfile
from collections import OrderedDict


def state_bytes(frames=4, layers=6, cache_dtype="F32", extra=None, offset_dtype="I64", heads=16, lead=2):
    """A Pocket voice state: per layer a cache [2, 1, T, 16, 64] float32 and offset and pad int64 [1]."""
    header, off, parts = {}, 0, []

    def add(name, dtype, shape, size):
        nonlocal off
        header[name] = {"dtype": dtype, "shape": shape, "data_offsets": [off, off + size]}
        parts.append(size)
        off += size

    for n in range(layers):
        add(f"transformer.layers.{n}.self_attn/offset", offset_dtype, [1], 8)
        add(f"transformer.layers.{n}.self_attn/pad", "I64", [1], 8)
        item = {"F32": 4, "I64": 8}[cache_dtype]
        add(f"transformer.layers.{n}.self_attn/cache", cache_dtype, [lead, 1, frames, heads, 64], lead * frames * heads * 64 * item)
    for name, dtype, shape, size in (extra or []):
        add(name, dtype, shape, size)
    raw = json.dumps(header).encode()
    return struct.pack("<Q", len(raw)) + raw + bytes(off)


def wav_bytes(seconds=5.0, rate=8000, width=2):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(bytes(int(seconds * rate) * width))
    return buf.getvalue()


def torch_like_zip(pkl: bytes, tag: bytes = b"PK", compress=False) -> bytes:
    """What torch.save writes around a pickle (one data.pkl and a storage); `tag` replaces the first two bytes the
    way GPT-SoVITS does for its SoVITS weights."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED) as z:
        z.writestr("archive/data.pkl", pkl)
        z.writestr("archive/data/0", bytes(64))
    raw = buf.getvalue()
    return tag + raw[2:]


GOOD_PKL = pickle.dumps(OrderedDict([("weight", 1), ("name", "x")]), protocol=2)       # collections.OrderedDict only
EVIL_GLOBAL = b"cos\nsystem\n(S'echo hi'\ntR."                                             # os.system, never loaded here
EVIL_BYTES = b"\x80\x04\x8c\x02os\x94\x8c\x06system\x94h\x00h\x01\x93."                   # STACK_GLOBAL from the memo


class _Reduces:
    def __reduce__(self):
        return (print, ("hi",))


EVIL_P4 = pickle.dumps(_Reduces(), protocol=4)                                           # builtins.print, by STACK_GLOBAL


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def manifest_for(vid, engine, files: dict[str, bytes], block: dict, **over):
    m = {"format": "connorvoice", "format_version": 1, "id": vid, "name": "Example voice", "engine": engine,
         "created": "2026-12-06T12:00:00Z", "made_with": {"app": "trainer", "version": "0.1.0"}, "language": "en",
         "files": {n: {"bytes": len(b), "sha256": sha(b)} for n, b in files.items()}, engine: block}
    m.update(over)
    return m


def write_pack(root, vid="example-voice", engine="pocket", files=None, block=None, manifest=None, folder=None, **over):
    """Writes `<root>/<vid>.connorvoice` and returns its path. `files` {name: bytes}, `block` the engine block."""
    if engine == "pocket":
        files = files if files is not None else {"voice.safetensors": state_bytes()}
        block = block if block is not None else {"model": "english_2026-10", "state": "voice.safetensors", "prompt_frames": 4}
    else:
        files = files if files is not None else {"gpt.ckpt": torch_like_zip(GOOD_PKL), "sovits.pth": torch_like_zip(GOOD_PKL, b"05"),
                                                 "ref.wav": wav_bytes(5.0)}
        block = block if block is not None else {
            "package": "GPT-SoVITS-v2pro-20250604", "version": "v2Pro", "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
            "reference": {"audio": "ref.wav", "text": "The exact words spoken in the clip.", "lang": "en", "seconds": 5.0},
            "text_lang": "en"}
    m = manifest if manifest is not None else manifest_for(vid, engine, files, block, **over)
    d = root / (folder or f"{vid}.connorvoice")
    d.mkdir(parents=True)
    for n, b in files.items():
        (d / n).write_bytes(b)
    (d / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    return d


def edit_manifest(d, fn):
    m = json.loads((d / "manifest.json").read_text("utf-8"))
    fn(m)
    (d / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
