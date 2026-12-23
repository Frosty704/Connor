# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# Changed for Connor: cut down from NeMo-Speech.cpp 0.3.0's convert_model.py to one checkpoint, without PyTorch.
# License and notice: licenses/NeMo-Speech.cpp-LICENSE.txt and -NOTICE.txt.
"""parakeet-unified-en-0.6b.nemo -> the GGUF that nemo-speech serve loads, with numpy and nothing else.

NVIDIA publishes this model as a .nemo only. Its converter (NeMo-Speech.cpp 0.3.0, convert_model.py) needs
PyTorch, which Connor doesn't carry, so this file is that converter cut down to the one checkpoint the
installer pins: same tensors, same types, same order. It isn't a general converter, and the metadata below is
what that one checkpoint gives. parakeet_gpu_install.py checks the result against a pinned hash, taken from
what NVIDIA's own converter wrote for this checkpoint.

A .nemo is a tar holding a PyTorch checkpoint, which is a zip of raw tensors and a pickle that says what they
are. The pickle is read by an unpickler that can build nothing but those tensors.
"""
from __future__ import annotations

import base64
import collections
import math
import pickle
import re
import struct
import tarfile
import zipfile
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

import numpy as np

NAME = "parakeet-unified-en-0.6b.q8_0"
ALIGN = 32
D_MODEL, PE_MAX_LEN, N_MELS, N_FFT, RATE = 1024, 5000, 128, 512, 16000
F32, F16, Q8_0 = 0, 1, 8               # ggml types
BLOCK = 32


class I32(int):
    """A signed metadata value."""


# in the file's order; the tokenizer's two keys follow
META: tuple[tuple[str, object], ...] = (
    ("general.architecture", "asr"), ("general.name", NAME), ("asr.head_type", "rnnt"), ("general.file_type", 7),
    ("asr.encoder.d_model", D_MODEL), ("asr.encoder.n_layers", 24), ("asr.encoder.n_heads", 8),
    ("asr.encoder.d_ff", 4096), ("asr.encoder.conv_kernel_size", 9), ("asr.encoder.subsampling_factor", 8),
    ("asr.encoder.subsampling_conv_channels", 256), ("asr.encoder.feat_in", N_MELS), ("asr.encoder.xscaling", True),
    ("asr.encoder.use_bias", True), ("asr.encoder.q8_layout", "block_q8_0"), ("asr.encoder.qkv_q8_layout", "block_q8_0"),
    ("asr.encoder.pos_emb_max_len", PE_MAX_LEN), ("asr.encoder.cache_supported", False),
    ("asr.encoder.train_left_ctx", 0), ("asr.encoder.train_right_ctx", 0), ("asr.encoder.offline_left_ctx", I32(-1)),
    ("asr.encoder.offline_right_ctx", I32(-1)), ("asr.encoder.conv_norm", "batch_norm"),
    ("asr.encoder.conv_context", "None"), ("asr.encoder.att_context_style", "chunked_limited_with_rc"),
    ("asr.preprocessor.sample_rate", RATE), ("asr.preprocessor.window_size", 0.025),
    ("asr.preprocessor.window_stride", 0.01), ("asr.preprocessor.n_fft", N_FFT), ("asr.preprocessor.features", N_MELS),
    ("asr.preprocessor.normalize", "per_feature"), ("asr.preprocessor.preemph", 0.97), ("asr.preprocessor.dither", 1e-5),
    ("asr.preprocessor.stft_center_window", True), ("asr.preprocessor.hann_periodic", False),
    ("asr.preprocessor.mask_invalid_frames", True), ("asr.rnnt.vocab_size", 1025), ("asr.rnnt.blank_id", 1024),
    ("asr.rnnt.pred_embed_dim", 640), ("asr.rnnt.pred_hidden", 640), ("asr.rnnt.pred_num_layers", 2),
    ("asr.rnnt.joint_dim", 640), ("asr.rnnt.max_symbols_per_step", 10), ("asr.rnnt.num_prompts", 0),
    ("asr.tokenizer.type", "sentencepiece_bpe"),
)

_SKIP = ("preprocessor.", "spec_augmentation.", "ctc_loss.", "wer.", "loss.", "_target_", "transcriber.")
_LSTM = re.compile(r"(.*\.lstm)\.(weight|bias)_(ih|hh)_l(\d+)$")
_POINTWISE = re.compile(r"^encoder\.layers\.\d+\.conv\.pointwise_conv[12]\.weight$")
_LINEAR = re.compile(r"^(encoder\.layers\.\d+\.self_attn\.linear_(q|k|v|pos|out)\.weight"
                     r"|encoder\.layers\.\d+\.feed_forward[12]\.linear[12]\.weight"
                     r"|encoder\.pre_encode\.out\.weight"
                     r"|decoder\.prediction\.dec_rnn\.lstm\.(ih|hh)_l\d+\.weight"
                     r"|joint\.enc\.weight|joint\.pred\.weight|joint\.joint_net\.2\.weight"
                     r"|encoder\.layers\.\d+\.conv\.pointwise_conv[12]\.weight)$")
_FP16 = re.compile(r"^(encoder\.layers\.\d+\.conv\.depthwise_conv|encoder\.pre_encode\.conv\.\d+)\.weight$"
                   r"|^decoder\.prediction\.embed\.weight$")


class ConvertError(RuntimeError):
    pass


# ------------------------------------------------------------------ reading the checkpoint
class _Ref(NamedTuple):
    dtype: str
    key: str
    shape: tuple[int, ...]


def _rebuild(storage, offset, shape, stride, requires_grad, hooks):
    want, step = [], 1
    for n in reversed(shape):
        want.insert(0, step)
        step *= n
    if offset != 0 or tuple(stride) != tuple(want):
        raise ConvertError("The checkpoint isn't laid out as expected.")
    return _Ref(storage[0], storage[1], tuple(shape))


class _Pickle(pickle.Unpickler):
    """Tensors and an ordered dict: the four names a state dict uses, and nothing else can be built."""
    NAMES = {("collections", "OrderedDict"): collections.OrderedDict, ("torch._utils", "_rebuild_tensor_v2"): _rebuild,
             ("torch", "FloatStorage"): "<f4", ("torch", "LongStorage"): "<i8"}

    def find_class(self, module, name):
        try:
            return self.NAMES[(module, name)]
        except KeyError:
            raise ConvertError("The checkpoint holds something other than tensors.") from None

    def persistent_load(self, pid):
        return pid[1], pid[2]              # ('storage', <type>, key, location, size)


def spm_pieces(proto: bytes) -> list[str]:
    """The tokens of a SentencePiece model, without the library: field 1 of a protobuf message, repeated,
    each with its text in field 1."""
    def fields(b: bytes) -> Iterator[tuple[int, int, object]]:
        i = 0
        while i < len(b):
            key, i = _varint(b, i)
            num, wire = key >> 3, key & 7
            if wire == 0:
                v, i = _varint(b, i)
            elif wire == 2:
                n, i = _varint(b, i)
                v, i = b[i:i + n], i + n
            elif wire == 5:
                v, i = b[i:i + 4], i + 4
            elif wire == 1:
                v, i = b[i:i + 8], i + 8
            else:
                raise ConvertError("The tokenizer file isn't what was expected.")
            yield num, wire, v

    out: list[str] = []
    for num, wire, v in fields(proto):
        if num == 1 and wire == 2:
            out.append(next(t for n, w, t in fields(v) if n == 1 and w == 2).decode("utf-8"))
    return out


def _varint(b: bytes, i: int) -> tuple[int, int]:
    v, shift = 0, 0
    while True:
        c = b[i]
        i += 1
        v |= (c & 0x7f) << shift
        if c < 0x80:
            return v, i
        shift += 7


# ------------------------------------------------------------------ what the runtime wants
def remap(name: str) -> str | None:
    """The checkpoint's tensor name -> the file's, None for what the runtime doesn't use."""
    if name.startswith(_SKIP) or name.endswith((".num_batches_tracked", ".inv_freq")) or name == "encoder.pos_enc.pe":
        return None
    m = _LSTM.match(name)
    return f"{m[1]}.{m[3]}_l{m[4]}.{m[2]}" if m else name


def type_of(name: str) -> int:
    return Q8_0 if _LINEAR.match(name) else F16 if _FP16.match(name) else F32


def quantize_q8(x: np.ndarray) -> bytes:
    """ggml's Q8_0: blocks of 32, each a float16 scale and 32 int8. Rows must divide by 32."""
    if x.shape[-1] % BLOCK:
        raise ConvertError("A tensor's size doesn't fit the model format.")
    blocks = np.ascontiguousarray(x, dtype=np.float32).reshape(-1, BLOCK)
    d = np.abs(blocks).max(axis=1, keepdims=True) / 127
    with np.errstate(divide="ignore"):
        inv = np.where(d == 0, 0, 1 / d)
    n = blocks * inv
    a = np.abs(n)
    low = np.floor(a)
    q = np.sign(n) * (low + np.floor(2 * (a - low)))         # roundf: halves go away from zero
    out = np.concatenate([d.astype(np.float16).view(np.uint8), q.astype(np.int8).view(np.uint8)], axis=1)
    return out.tobytes()


def positions() -> np.ndarray:
    """The relative position table, as NeMo builds it: float32 products, so the same rounding, with sin and
    exp taken in double. In float32 they vary with the SIMD code numpy picks for the CPU."""
    pos = np.arange(PE_MAX_LEN - 1, -PE_MAX_LEN, -1, dtype=np.float32)[:, None]
    scaled = np.arange(0, D_MODEL, 2, dtype=np.float32) * np.float32(-(math.log(10000.0) / D_MODEL))
    angle = pos * np.exp(scaled.astype(np.float64)).astype(np.float32)
    pe = np.zeros((pos.shape[0], D_MODEL), np.float32)
    pe[:, 0::2] = np.sin(angle.astype(np.float64))
    pe[:, 1::2] = np.cos(angle.astype(np.float64))
    return pe


def mel_filters() -> np.ndarray:
    """Slaney mel filters as librosa.filters.mel(16000, 512, 128) makes them."""
    sp, knee, knee_mel = 200.0 / 3, 1000.0, 15.0
    log_step = math.log(6.4) / 27.0
    top = knee_mel + math.log((RATE / 2) / knee) / log_step
    mels = np.linspace(0.0, top, N_MELS + 2)
    hz = sp * mels
    bent = mels >= knee_mel
    hz[bent] = knee * np.exp(log_step * (mels[bent] - knee_mel))
    fft = np.fft.rfftfreq(n=N_FFT, d=1.0 / RATE)
    diff = np.diff(hz)
    ramps = np.subtract.outer(hz, fft)
    w = np.zeros((N_MELS, 1 + N_FFT // 2), np.float32)
    for i in range(N_MELS):
        w[i] = np.maximum(0, np.minimum(-ramps[i] / diff[i], ramps[i + 2] / diff[i + 1]))
    w *= (2.0 / (hz[2:N_MELS + 2] - hz[:N_MELS]))[:, None]
    return w


# ------------------------------------------------------------------ writing the file
def _text(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("<Q", len(b)) + b


def _kv(key: str, value) -> bytes:
    head = _text(key)
    if isinstance(value, (list, tuple)):
        return head + struct.pack("<IIQ", 9, 8, len(value)) + b"".join(_text(v) for v in value)
    if isinstance(value, str):
        return head + struct.pack("<I", 8) + _text(value)
    if isinstance(value, bool):
        return head + struct.pack("<IB", 7, value)
    if isinstance(value, I32):
        return head + struct.pack("<Ii", 5, value)
    if isinstance(value, float):
        return head + struct.pack("<If", 6, value)
    return head + struct.pack("<II", 4, value)


def _padded(n: int) -> int:
    return (n + ALIGN - 1) // ALIGN * ALIGN


class _Tensor(NamedTuple):
    name: str
    kind: int
    shape: tuple[int, ...]             # numpy's order; the file holds it reversed
    read: Callable[[], bytes]

    @property
    def size(self) -> int:
        n = int(np.prod(self.shape))
        return {F32: n * 4, F16: n * 2}.get(self.kind, n // BLOCK * (BLOCK + 2))


def _plan(refs: dict[str, _Ref], blob: Callable[[str], bytes]) -> list[_Tensor]:
    pe, fb = positions(), mel_filters()
    out = [_Tensor("encoder.pos_enc.pe", F32, pe.shape, lambda: pe.tobytes()),
           _Tensor("preprocessor.fb", F32, fb.shape, lambda: fb.tobytes())]

    def maker(ref: _Ref, kind: int, shape: tuple[int, ...]):
        def read() -> bytes:
            x = np.frombuffer(blob(ref.key), dtype=ref.dtype).reshape(ref.shape).reshape(shape)
            if kind == Q8_0:
                return quantize_q8(x)
            return x.astype(np.float16 if kind == F16 else np.float32).tobytes()
        return read

    for src, ref in refs.items():
        name = remap(src)
        if name is None:
            continue
        shape = ref.shape[:-1] if _POINTWISE.match(name) and len(ref.shape) == 3 and ref.shape[-1] == 1 else ref.shape
        kind = type_of(name)
        out.append(_Tensor(name, kind, shape, maker(ref, kind, shape)))
    return out


def convert(nemo: Path, out: Path, progress: Callable[[float], None] | None = None) -> None:
    """Writes `out`. Blocking, about half a minute. Raises ConvertError."""
    progress = progress or (lambda f: None)
    try:
        with tarfile.open(nemo, "r:") as tar:
            members = tar.getmembers()
            spm = next(m for m in members if m.name.endswith("_tokenizer.model"))
            ckpt = next(m for m in members if m.name.endswith("model_weights.ckpt"))
            proto = tar.extractfile(spm).read()
            with zipfile.ZipFile(tar.extractfile(ckpt)) as z:
                refs = _Pickle(z.open("model_weights/data.pkl")).load()
                _write(out, proto, refs, lambda key: z.read(f"model_weights/data/{key}"), progress)
    except (StopIteration, KeyError, OSError, EOFError, pickle.UnpicklingError, tarfile.TarError,
            zipfile.BadZipFile, ValueError) as e:
        raise ConvertError(f"The model couldn't be converted ({type(e).__name__}).") from e


def _write(out: Path, proto: bytes, refs: dict, blob, progress) -> None:
    tensors = _plan(refs, blob)
    kv = [*META, ("asr.tokenizer.vocab", spm_pieces(proto)),
          ("asr.tokenizer.spm_model", base64.b64encode(proto).decode("ascii"))]
    head = bytearray(b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(kv)))
    for k, v in kv:
        head += _kv(k, v)
    offset = 0
    for t in tensors:
        head += _text(t.name) + struct.pack("<I", len(t.shape))
        head += b"".join(struct.pack("<Q", d) for d in reversed(t.shape))
        head += struct.pack("<IQ", t.kind, offset)
        offset += _padded(t.size)
    head += bytes(_padded(len(head)) - len(head))
    with open(out, "wb") as fp:
        fp.write(head)
        for i, t in enumerate(tensors):
            data = t.read()
            if len(data) != t.size:
                raise ConvertError("A tensor came out the wrong size.")
            fp.write(data)
            fp.write(bytes(_padded(len(data)) - len(data)))
            if i % 32 == 0:
                progress(i / len(tensors))
