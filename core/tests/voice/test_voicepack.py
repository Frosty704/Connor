"""Voice packages (voice/voicepack.py): every rule of the `.connorvoice` contract has a test that fails without it.

All stand-ins: a hand-written safetensors header, a tiny WAV, a tiny harmless pickle zip made the way torch.save
and GPT-SoVITS write theirs. Nothing here loads a pickle, speaks, downloads or touches data/voices."""
import io
import json
import os
import shutil
import struct
import sys
import tarfile
import zipfile

import pytest

from connor.voice import voicepack
from connor.voice.voicepack import VoicePackError, VoicePackExists


# ------------------------------------------------------------------ builders: voicepack_helpers.py
sys.path.insert(0, os.path.dirname(__file__))
from voicepack_helpers import (EVIL_BYTES, EVIL_GLOBAL, EVIL_P4, GOOD_PKL, edit_manifest, state_bytes,  # noqa: E402
                               torch_like_zip, wav_bytes, write_pack)


@pytest.fixture
def voices(tmp_path, monkeypatch):
    """data/voices of this test: an empty folder voicepack reads and writes, and a separate one a voice comes from."""
    root = tmp_path / "voices"
    root.mkdir()
    monkeypatch.setattr(voicepack, "voices_dir", lambda: root)
    src = tmp_path / "from"
    src.mkdir()
    return root, src


def refused(fn, *a, **k) -> str:
    with pytest.raises(VoicePackError) as e:
        fn(*a, **k)
    return str(e.value)


# ------------------------------------------------------------------ good packages
def test_a_good_pocket_package_validates_deep(tmp_path):
    d = write_pack(tmp_path)
    p = voicepack.validate(d, deep=True)
    assert (p.id, p.name, p.engine, p.problem, p.ok) == ("example-voice", "Example voice", "pocket", "", True)
    assert p.pocket_state() == d / "voice.safetensors" and p.gsv() is None
    assert p.to_row()["made_with"] == "trainer 0.1.0" and "path" not in p.to_row()


def test_a_good_gptsovits_package_validates_deep_and_names_its_files(tmp_path):
    d = write_pack(tmp_path, engine="gptsovits")
    p = voicepack.validate(d, deep=True)
    g = p.gsv()
    assert p.engine == "gptsovits" and p.pocket_state() is None
    assert g and g["gpt"] == d / "gpt.ckpt" and g["sovits"] == d / "sovits.pth" and g["ref_audio"] == d / "ref.wav"
    assert (g["ref_text"], g["ref_lang"], g["text_lang"]) == ("The exact words spoken in the clip.", "en", "en")


def test_the_consent_field_is_not_asked_for_and_is_ignored_when_present(tmp_path):
    d = write_pack(tmp_path, consent={"confirmed": False, "note": "x"}, future_key={"a": 1})
    assert voicepack.validate(d, deep=True).ok                                  # false, present: ignored
    d2 = write_pack(tmp_path, vid="no-consent")
    assert "consent" not in json.loads((d2 / "manifest.json").read_text()) and voicepack.validate(d2, deep=True).ok


# ------------------------------------------------------------------ section 5, rule 1: folder, manifest
@pytest.mark.parametrize("folder", ["example-voice", "example-voice.voice", "Example.connorvoice", ".connorvoice",
                                    "-x.connorvoice", "a b.connorvoice", ("x" * 49) + ".connorvoice"])
def test_the_folder_name_must_be_a_good_id_and_the_suffix(tmp_path, folder):
    d = write_pack(tmp_path, folder=folder)
    assert "must be called" in refused(voicepack.validate, d)


def test_the_folder_name_must_match_the_id_inside(tmp_path):
    d = write_pack(tmp_path, vid="one", folder="two.connorvoice")
    assert "doesn't match" in refused(voicepack.validate, d)


def test_a_bad_id_inside_is_refused(tmp_path):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m.update(id="Bad Id"))
    assert "id" in refused(voicepack.validate, d)


def test_the_manifest_must_exist_be_small_json_and_an_object(tmp_path):
    d = write_pack(tmp_path)
    (d / "manifest.json").unlink()
    assert "no manifest" in refused(voicepack.validate, d)
    (d / "manifest.json").write_bytes(b" " * (64 * 1024) + b"{}")
    assert "too big" in refused(voicepack.validate, d)
    (d / "manifest.json").write_bytes(b"{nope")
    assert "valid JSON" in refused(voicepack.validate, d)
    (d / "manifest.json").write_bytes(b"[1, 2]")
    assert "JSON object" in refused(voicepack.validate, d)
    (d / "manifest.json").write_bytes(b"\xff\xfe")
    assert "valid JSON" in refused(voicepack.validate, d)


def test_a_manifest_of_exactly_64kb_is_not_too_big(tmp_path):
    d = write_pack(tmp_path)
    m = json.loads((d / "manifest.json").read_text())
    m["note"] = ""
    m["note"] = "x" * (64 * 1024 - len(json.dumps(m)))
    (d / "manifest.json").write_text(json.dumps(m))
    assert (d / "manifest.json").stat().st_size == 64 * 1024 and voicepack.validate(d).ok
    m["note"] += "x"
    (d / "manifest.json").write_text(json.dumps(m))
    assert "too big" in refused(voicepack.validate, d)


def test_the_format_must_say_connorvoice(tmp_path):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m.update(format="somethingelse"))
    assert "isn't a Connor voice package" in refused(voicepack.validate, d)


# ------------------------------------------------------------------ rule 2: format_version
def test_a_newer_format_version_says_to_update_connor(tmp_path):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m.update(format_version=2))
    assert refused(voicepack.validate, d) == "This voice was made by a newer trainer. Update Connor."


@pytest.mark.parametrize("bad", ["1", 0, -1, 1.5, True, None])
def test_the_format_version_must_be_a_whole_number_from_one(tmp_path, bad):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m.update(format_version=bad))
    assert "format version" in refused(voicepack.validate, d)


# ------------------------------------------------------------------ rule 3: engine and name
def test_an_unknown_engine_is_refused(tmp_path):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m.update(engine="xtts"))
    assert "engine" in refused(voicepack.validate, d)


@pytest.mark.parametrize("name,what", [("", "no name"), ("   ", "no name"), (7, "no name"), ("x" * 61, "longer than 60"),
                                       ("bad\x00name", "control characters")])
def test_a_name_is_required_at_most_60_characters_and_plain(tmp_path, name, what):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m.update(name=name))
    assert what in refused(voicepack.validate, d)


def test_a_name_of_exactly_60_characters_is_fine(tmp_path):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m.update(name="x" * 60))
    assert voicepack.validate(d).name == "x" * 60


# ------------------------------------------------------------------ rule 4: the files
def test_a_listed_file_that_is_missing_is_refused(tmp_path):
    d = write_pack(tmp_path)
    (d / "voice.safetensors").unlink()
    assert "missing" in refused(voicepack.validate, d)


def test_a_file_of_another_size_than_listed_is_refused_even_on_the_cheap_check(tmp_path):
    d = write_pack(tmp_path)
    with open(d / "voice.safetensors", "ab") as f:
        f.write(b"x")
    assert "not the size" in refused(voicepack.validate, d)


def test_a_wrong_hash_is_refused_on_import_only(tmp_path):
    d = write_pack(tmp_path)
    b = bytearray((d / "voice.safetensors").read_bytes())
    b[-1] ^= 1
    (d / "voice.safetensors").write_bytes(bytes(b))
    assert voicepack.validate(d, deep=False).ok                         # later scans only look at presence and size
    assert "damaged" in refused(voicepack.validate, d, deep=True)


def test_a_file_over_its_cap_is_refused(tmp_path, monkeypatch):
    d = write_pack(tmp_path)
    size = (d / "voice.safetensors").stat().st_size
    monkeypatch.setattr(voicepack, "STATE_MAX", size - 1)
    assert "bigger than a real one" in refused(voicepack.validate, d)
    monkeypatch.setattr(voicepack, "STATE_MAX", size)
    assert voicepack.validate(d).ok


def test_each_kind_of_file_has_its_own_cap(tmp_path, monkeypatch):
    d = write_pack(tmp_path, engine="gptsovits")
    sizes = {n: (d / n).stat().st_size for n in ("gpt.ckpt", "sovits.pth", "ref.wav")}
    monkeypatch.setattr(voicepack, "WEIGHT_MAX", sizes["gpt.ckpt"] - 1)
    assert "gpt.ckpt" in refused(voicepack.validate, d)
    monkeypatch.setattr(voicepack, "WEIGHT_MAX", 10**9)
    monkeypatch.setattr(voicepack, "REF_MAX", sizes["ref.wav"] - 1)
    assert "ref.wav" in refused(voicepack.validate, d)


@pytest.mark.parametrize("name", ["../x.bin", "A.bin", "con", "nul.txt", "a.", "-a", "a/b", "manifest.json", "x" * 65, ""])
def test_a_listed_name_must_be_a_flat_safe_file_name(tmp_path, name):
    d = write_pack(tmp_path)
    m = json.loads((d / "manifest.json").read_text())
    m["files"][name] = {"bytes": 1, "sha256": "0" * 64}
    (d / "manifest.json").write_text(json.dumps(m))
    assert "name that isn't allowed" in refused(voicepack.validate, d)


def test_a_file_entry_needs_a_size_and_a_checksum(tmp_path):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m["files"]["voice.safetensors"].update(sha256="xyz"))
    assert "checksum" in refused(voicepack.validate, d)
    edit_manifest(d, lambda m: m["files"]["voice.safetensors"].update(sha256="0" * 64, bytes=True))
    assert "size" in refused(voicepack.validate, d)


def test_too_many_listed_files_are_refused(tmp_path):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m["files"].update({f"f{i}.bin": {"bytes": 1, "sha256": "0" * 64} for i in range(10)}))
    assert "too many" in refused(voicepack.validate, d)


def test_the_engine_block_must_name_files_that_are_listed(tmp_path):
    d = write_pack(tmp_path)
    edit_manifest(d, lambda m: m["pocket"].update(state="other.safetensors"))
    assert "isn't in its file list" in refused(voicepack.validate, d)


def test_a_symlinked_or_linked_file_is_not_a_regular_file(tmp_path, monkeypatch):
    d = write_pack(tmp_path)
    monkeypatch.setattr(voicepack, "_is_link", lambda p: p.name == "voice.safetensors")
    assert "missing" in refused(voicepack.validate, d)


# ------------------------------------------------------------------ rule 5: the Pocket state
def test_pocket_frames_up_to_450_are_fine_and_451_is_not(tmp_path):
    ok = write_pack(tmp_path, vid="long", files={"voice.safetensors": state_bytes(frames=450)})
    assert voicepack.validate(ok, deep=True).ok
    bad = write_pack(tmp_path, vid="toolong", files={"voice.safetensors": state_bytes(frames=451)})
    assert "36 seconds" in refused(voicepack.validate, bad, deep=True)


def test_pocket_a_wrong_model_is_refused(tmp_path):
    d = write_pack(tmp_path, block={"model": "french_2026-10", "state": "voice.safetensors"})
    assert "Pocket model" in refused(voicepack.validate, d)
    for ok in ("english", "english_2026-10"):
        d = write_pack(tmp_path, vid=ok.replace("_", "-"), block={"model": ok, "state": "voice.safetensors"})
        assert voicepack.validate(d, deep=True).ok


def test_pocket_the_wrong_number_of_layers_is_refused(tmp_path):
    d = write_pack(tmp_path, files={"voice.safetensors": state_bytes(layers=5)})
    assert "layers" in refused(voicepack.validate, d, deep=True)


def test_pocket_a_cache_that_is_not_float32_is_refused(tmp_path):
    d = write_pack(tmp_path, files={"voice.safetensors": state_bytes(cache_dtype="I64")})          # a whole, consistent file: only the type is wrong
    assert voicepack.safetensors_header(d / "voice.safetensors")                                 # the header itself is fine
    assert "isn't shaped like a Pocket voice" in refused(voicepack.validate, d, deep=True)


@pytest.mark.parametrize("kw", [{"heads": 8}, {"lead": 1}])
def test_pocket_a_cache_of_another_shape_is_refused(tmp_path, kw):
    d = write_pack(tmp_path, files={"voice.safetensors": state_bytes(**kw)})
    assert "isn't shaped like a Pocket voice" in refused(voicepack.validate, d, deep=True)


def test_pocket_a_tensor_that_is_not_a_pocket_state_is_refused(tmp_path):
    d = write_pack(tmp_path, files={"voice.safetensors": state_bytes(extra=[("mimi.encoder.w", "F32", [2], 8)])})
    assert "isn't a Pocket voice" in refused(voicepack.validate, d, deep=True)


def test_pocket_a_layer_missing_its_pad_is_refused(tmp_path):
    raw = state_bytes()
    n = struct.unpack("<Q", raw[:8])[0]
    hdr = json.loads(raw[8:8 + n])
    del hdr["transformer.layers.2.self_attn/pad"]
    h = json.dumps(hdr).encode()
    d = write_pack(tmp_path, files={"voice.safetensors": struct.pack("<Q", len(h)) + h + raw[8 + n:]})
    assert "missing part of a layer" in refused(voicepack.validate, d, deep=True)


def test_pocket_layers_must_agree_on_length(tmp_path):
    raw = state_bytes(frames=4)
    n = struct.unpack("<Q", raw[:8])[0]
    hdr = json.loads(raw[8:8 + n])
    hdr["transformer.layers.0.self_attn/cache"]["shape"] = [2, 1, 3, 16, 64]
    h = json.dumps(hdr).encode()
    d = write_pack(tmp_path, files={"voice.safetensors": struct.pack("<Q", len(h)) + h + raw[8 + n:]})
    assert refused(voicepack.validate, d, deep=True)


def test_a_safetensors_header_must_fit_the_file(tmp_path):
    p = tmp_path / "s.safetensors"
    raw = state_bytes()
    p.write_bytes(raw[:-100])                                           # data cut short
    assert "doesn't fit" in refused(voicepack.safetensors_header, p)
    p.write_bytes(struct.pack("<Q", 10**9) + b"{}")
    assert "doesn't start like" in refused(voicepack.safetensors_header, p)
    p.write_bytes(b"abc")
    assert "too short" in refused(voicepack.safetensors_header, p)
    h = json.dumps({"a": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]},
                    "b": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
    p.write_bytes(struct.pack("<Q", len(h)) + h + bytes(4))
    assert "overlapping" in refused(voicepack.safetensors_header, p)
    p.write_bytes(struct.pack("<Q", 5) + b"[1,2]" + bytes(4))
    assert "damaged header" in refused(voicepack.safetensors_header, p)


def test_the_header_reader_reads_the_header_of_a_good_file(tmp_path):
    p = tmp_path / "s.safetensors"
    p.write_bytes(state_bytes(frames=3))
    hdr = voicepack.safetensors_header(p)
    assert hdr["transformer.layers.0.self_attn/cache"]["shape"] == [2, 1, 3, 16, 64] and len(hdr) == 18


# ------------------------------------------------------------------ rule 6: GPT-SoVITS
def test_gptsovits_only_v2pro_is_spoken(tmp_path):
    d = write_pack(tmp_path, engine="gptsovits")
    edit_manifest(d, lambda m: m["gptsovits"].update(version="v4"))
    assert "v2Pro" in refused(voicepack.validate, d)


@pytest.mark.parametrize("seconds,what", [(2.0, "shorter than 3"), (11.0, "longer than 10"), (2.98, "shorter than 3")])
def test_gptsovits_a_reference_of_the_wrong_length_is_refused(tmp_path, seconds, what):
    files = {"gpt.ckpt": torch_like_zip(GOOD_PKL), "sovits.pth": torch_like_zip(GOOD_PKL, b"05"), "ref.wav": wav_bytes(seconds)}
    d = write_pack(tmp_path, engine="gptsovits", files=files)
    assert what in refused(voicepack.validate, d, deep=True)


@pytest.mark.parametrize("seconds", [3.0, 10.0])
def test_gptsovits_a_reference_of_exactly_3_or_10_seconds_is_fine(tmp_path, seconds):
    files = {"gpt.ckpt": torch_like_zip(GOOD_PKL), "sovits.pth": torch_like_zip(GOOD_PKL, b"05"), "ref.wav": wav_bytes(seconds)}
    assert voicepack.validate(write_pack(tmp_path, engine="gptsovits", files=files), deep=True).ok


def test_gptsovits_the_reference_must_be_a_16_bit_pcm_wav(tmp_path):
    files = {"gpt.ckpt": torch_like_zip(GOOD_PKL), "sovits.pth": torch_like_zip(GOOD_PKL, b"05"), "ref.wav": wav_bytes(5, width=1)}
    assert "16-bit WAV" in refused(voicepack.validate, write_pack(tmp_path, engine="gptsovits", files=files), deep=True)
    files["ref.wav"] = b"RIFF not a wav at all"
    assert "16-bit WAV" in refused(voicepack.validate, write_pack(tmp_path, vid="b", engine="gptsovits", files=files), deep=True)


@pytest.mark.parametrize("text", ["", "   ", "x" * 301, 5, None])
def test_gptsovits_the_reference_text_is_1_to_300_characters(tmp_path, text):
    d = write_pack(tmp_path, engine="gptsovits")
    edit_manifest(d, lambda m: m["gptsovits"]["reference"].update(text=text))
    assert "1 to 300" in refused(voicepack.validate, d)


def test_gptsovits_the_reference_text_of_300_characters_is_fine(tmp_path):
    d = write_pack(tmp_path, engine="gptsovits")
    edit_manifest(d, lambda m: m["gptsovits"]["reference"].update(text="x" * 300))
    assert voicepack.validate(d).ok


def test_gptsovits_both_languages_must_be_english(tmp_path):
    d = write_pack(tmp_path, engine="gptsovits")
    edit_manifest(d, lambda m: m["gptsovits"]["reference"].update(lang="ja"))
    assert "English" in refused(voicepack.validate, d)
    edit_manifest(d, lambda m: (m["gptsovits"]["reference"].update(lang="en"), m["gptsovits"].update(text_lang="ja")))
    assert "English" in refused(voicepack.validate, d)


def test_gptsovits_one_file_cannot_do_two_jobs(tmp_path):
    d = write_pack(tmp_path, engine="gptsovits")
    edit_manifest(d, lambda m: m["gptsovits"].update(sovits_weights="gpt.ckpt"))
    assert "two jobs" in refused(voicepack.validate, d)


# ------------------------------------------------------------------ rule 7: the pickle scan
def test_the_pickle_scan_reads_the_globals_without_loading(tmp_path):
    p = tmp_path / "w.ckpt"
    p.write_bytes(torch_like_zip(GOOD_PKL))
    assert voicepack.pickle_globals(p) == [("collections", "OrderedDict")]
    p.write_bytes(torch_like_zip(EVIL_GLOBAL))
    assert voicepack.pickle_globals(p) == [("os", "system")]


def test_a_weight_file_whose_pickle_imports_something_else_is_refused(tmp_path):
    files = {"gpt.ckpt": torch_like_zip(EVIL_GLOBAL), "sovits.pth": torch_like_zip(GOOD_PKL, b"05"), "ref.wav": wav_bytes(5)}
    d = write_pack(tmp_path, engine="gptsovits", files=files)
    assert voicepack.validate(d, deep=False).ok                          # the cheap check can't see inside
    assert "contains code Connor won't run" in refused(voicepack.validate, d, deep=True)
    files = {"gpt.ckpt": torch_like_zip(GOOD_PKL), "sovits.pth": torch_like_zip(EVIL_GLOBAL, b"05"), "ref.wav": wav_bytes(5)}
    d = write_pack(tmp_path, vid="two", engine="gptsovits", files=files)
    assert "contains code" in refused(voicepack.validate, d, deep=True)


def test_a_protocol_4_global_is_found_and_refused(tmp_path):
    p = tmp_path / "w.ckpt"
    p.write_bytes(torch_like_zip(EVIL_P4))
    assert ("builtins", "print") in voicepack.pickle_globals(p)
    assert "contains code" in refused(voicepack.check_pickle, p)


def test_a_global_hidden_behind_the_memo_is_unreadable_not_safe(tmp_path):
    p = tmp_path / "w.ckpt"
    p.write_bytes(torch_like_zip(EVIL_BYTES))
    assert "can't check" in refused(voicepack.pickle_globals, p)


def test_the_allowed_globals_are_exactly_what_the_real_files_use(tmp_path):
    assert voicepack.PICKLE_ALLOWED == {("collections", "OrderedDict"), ("torch._utils", "_rebuild_tensor_v2"),
                                        ("torch", "HalfStorage"), ("utils", "HParams")}
    for mod, name in (("torch", "FloatStorage"), ("builtins", "eval"), ("os", "system"), ("subprocess", "Popen"),
                      ("utils", "anything_else"), ("numpy.core.multiarray", "_reconstruct")):
        assert (mod, name) not in voicepack.PICKLE_ALLOWED


def test_a_sovits_file_with_the_05_tag_and_a_deflated_stream_reads(tmp_path):
    p = tmp_path / "s.pth"
    p.write_bytes(torch_like_zip(GOOD_PKL, b"05", compress=True))
    assert voicepack.pickle_globals(p) == [("collections", "OrderedDict")]


def test_a_weight_file_that_is_not_a_torch_zip_is_refused(tmp_path):
    p = tmp_path / "w.ckpt"
    p.write_bytes(GOOD_PKL)                                              # a bare pickle: torch.load would run it
    assert "isn't in the format" in refused(voicepack.pickle_globals, p)
    p.write_bytes(b"XX" + torch_like_zip(GOOD_PKL)[2:])
    assert "isn't in the format" in refused(voicepack.pickle_globals, p)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("archive/readme.txt", b"no pickle")
    p.write_bytes(buf.getvalue())
    assert "isn't in the format" in refused(voicepack.pickle_globals, p)


def test_a_file_that_does_not_start_like_a_zip_is_refused_even_when_its_first_entry_is_not_the_pickle(tmp_path):
    """torch.load decides by the first bytes: anything else is read as one whole legacy pickle."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("archive/readme.txt", b"first")
        z.writestr("archive/data.pkl", GOOD_PKL)
    p = tmp_path / "w.ckpt"
    p.write_bytes(b"XX" + buf.getvalue()[2:])
    assert "isn't in the format" in refused(voicepack.pickle_globals, p)
    p.write_bytes(buf.getvalue())
    assert voicepack.pickle_globals(p) == [("collections", "OrderedDict")]


def test_a_pickle_stream_over_the_size_cap_is_refused(tmp_path, monkeypatch):
    p = tmp_path / "w.ckpt"
    p.write_bytes(torch_like_zip(GOOD_PKL))
    monkeypatch.setattr(voicepack, "PICKLE_MAX", 5)
    assert "more code-bearing data" in refused(voicepack.pickle_globals, p)


def test_a_second_pickle_in_another_folder_is_not_scanned_but_refused(tmp_path):
    """Only `<archive>/data.pkl` can be a pickle (archive = the first entry's folder), so a second one in another
    folder is outside the format; it never reaches the scan."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a/data.pkl", GOOD_PKL)
        z.writestr("b/data.pkl", EVIL_GLOBAL)
    p = tmp_path / "w.ckpt"
    p.write_bytes(buf.getvalue())
    assert "isn't in the format" in refused(voicepack.check_pickle, p)


# ------------------------------------------------------------------ scan, get, reasons
def test_scan_lists_good_and_broken_voices_and_get_finds_them(voices):
    root, _ = voices
    write_pack(root, vid="aaa")
    broken = write_pack(root, vid="bbb", engine="gptsovits")
    (broken / "ref.wav").unlink()
    (root / "notes.txt").write_text("not a voice")
    (root / ".incoming-ccc").mkdir()
    (root / "Bad Name.connorvoice").mkdir()
    rows = voicepack.scan()
    assert [(v.id, v.engine, v.ok) for v in rows] == [("aaa", "pocket", True), ("bbb", "gptsovits", False)]
    assert "ref.wav" in rows[1].problem and rows[1].name == "Example voice"
    assert voicepack.get("aaa").ok and voicepack.get("bbb").problem and voicepack.get("zzz") is None
    assert voicepack.get("builtin:alba") is None and voicepack.get("../x") is None and voicepack.get(None) is None


def test_a_voice_with_a_broken_manifest_is_still_listed_greyed_with_its_reason(voices):
    root, _ = voices
    d = write_pack(root, vid="oops")
    (d / "manifest.json").write_text("{nope")
    (v,) = voicepack.scan()
    assert (v.id, v.name, v.engine) == ("oops", "oops", "") and "valid JSON" in v.problem


def test_the_voices_folder_may_not_exist_yet(tmp_path, monkeypatch):
    monkeypatch.setattr(voicepack, "voices_dir", lambda: tmp_path / "nope")
    assert voicepack.scan() == [] and voicepack.get("x") is None


def test_voices_dir_follows_paths_data_and_VOICES_DIR_is_the_same(tmp_path, monkeypatch):
    from connor import paths
    monkeypatch.undo()                                   # the suite-wide fixture points voices_dir elsewhere
    monkeypatch.setattr(paths, "DATA", tmp_path)
    assert voicepack.voices_dir() == tmp_path / "voices" and voicepack.VOICES_DIR == tmp_path / "voices"


def test_unusable_reason_says_why_in_plain_words(voices):
    root, _ = voices
    write_pack(root, vid="poc")
    write_pack(root, vid="gsv", engine="gptsovits")
    bad = write_pack(root, vid="bad")
    (bad / "voice.safetensors").unlink()
    r = voicepack.unusable_reason
    assert r("poc", "pocket") == "" and r("gsv", "gptsovits") == ""
    assert r("", "pocket") == "" and r("builtin:alba", "pocket") == ""          # the built-in voice
    assert r("", "gptsovits") == "No GPT-SoVITS voice is chosen."
    assert "no built-in" in r("builtin:alba", "gptsovits").lower()
    assert "doesn't exist" in r("builtin:nope", "pocket")
    assert "isn't imported" in r("ghost", "pocket")
    assert "GPT-SoVITS voice" in r("gsv", "pocket") and "Pocket voice" in r("poc", "gptsovits")
    assert "voice.safetensors" in r("bad", "pocket")                             # a voice that fails its cheap check
    assert voicepack.name_of("poc") == "Example voice" and voicepack.name_of("builtin:alba") == "Alba" and voicepack.name_of("x") == ""


# ------------------------------------------------------------------ import and remove
def test_import_copies_validates_and_renames_into_place(voices):
    root, src = voices
    d = write_pack(src)
    (d / "notes.txt").write_text("unlisted")                              # a file the manifest doesn't list
    p = voicepack.import_folder(d)
    dest = root / "example-voice.connorvoice"
    assert p.path == dest and p.ok and sorted(x.name for x in dest.iterdir()) == ["manifest.json", "voice.safetensors"]
    assert (dest / "voice.safetensors").read_bytes() == (d / "voice.safetensors").read_bytes()
    assert d.exists() and not list(root.glob(".incoming-*")) and voicepack.get("example-voice").ok


def test_import_info_before_copying_says_what_it_is_and_whether_it_exists(voices):
    root, src = voices
    d = write_pack(src)
    info = voicepack.inspect(d)
    assert (info["id"], info["name"], info["engine"], info["exists"]) == ("example-voice", "Example voice", "pocket", False)
    assert info["mb"] >= 0 and not list(root.iterdir())                   # nothing was written
    voicepack.import_folder(d)
    assert voicepack.inspect(d)["exists"] is True


def _weights(*entries: tuple[str, bytes]) -> bytes:
    """A zip with these (name, bytes) entries, in this order."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries:
            z.writestr(name, data)
    return buf.getvalue()


def test_a_disallowed_global_in_an_upper_case_pickle_entry_is_refused(tmp_path):
    """torch.load opens entries without regard to case (reproduced with torch in the benchmark's Pocket venv), so
    archive/data.PKL is loaded; a scan that only read names ending in .pkl never saw it."""
    p = tmp_path / "w.ckpt"
    p.write_bytes(_weights(("archive/data.PKL", EVIL_GLOBAL), ("archive/zz.pkl", GOOD_PKL)))
    assert "isn't in the format" in refused(voicepack.check_pickle, p)


def test_a_pickle_entry_in_another_case_is_refused_even_when_a_proper_one_sits_beside_it(tmp_path):
    p = tmp_path / "w.ckpt"
    p.write_bytes(_weights(("other/data.pkl", GOOD_PKL),            # the only one a case-sensitive scan would read
                           ("archive/data.PKL", EVIL_GLOBAL)))      # the one torch.load can open
    assert "isn't in the format" in refused(voicepack.check_pickle, p)
    assert "isn't in the format" in refused(voicepack.pickle_globals, p)


def test_two_entries_with_the_same_name_are_refused(tmp_path):
    """Which of two entries a reader opens is its own choice, so neither is trusted."""
    p = tmp_path / "w.ckpt"
    with pytest.warns(UserWarning, match="Duplicate name"):
        p.write_bytes(_weights(("archive/data.pkl", GOOD_PKL), ("archive/data.pkl", EVIL_GLOBAL)))
    assert "isn't in the format" in refused(voicepack.check_pickle, p)
    p.write_bytes(_weights(("archive/data.pkl", GOOD_PKL), ("archive/DATA.pkl", EVIL_GLOBAL)))     # and in another case
    assert "isn't in the format" in refused(voicepack.check_pickle, p)


@pytest.mark.parametrize("name", ["data.pkl", "a/b/data.pkl", "archive/zz.pkl", "archive/data.pkl.pkl", "archive/Data.pkl"])
def test_the_pickle_entry_is_exactly_prefix_slash_data_pkl(tmp_path, name):
    p = tmp_path / "w.ckpt"
    p.write_bytes(_weights((name, GOOD_PKL)))
    assert "isn't in the format" in refused(voicepack.check_pickle, p)


def _tar_then_zip(tmp_path) -> bytes:
    """What the critic reproduced: a tar whose first member is "PKpad" and whose `storages` member is a pickle that
    would call builtins.print, followed by a harmless torch zip. Built here, never loaded."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, data in (("PKpad", b"x"), ("storages", EVIL_P4)):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue() + torch_like_zip(GOOD_PKL)


def test_a_tar_that_starts_with_pk_and_is_followed_by_a_torch_zip_is_refused(tmp_path):
    """torch.load checks four bytes for a zip and otherwise tries tarfile first, so this file would run the tar's pickle."""
    p = tmp_path / "w.ckpt"
    p.write_bytes(_tar_then_zip(tmp_path))
    assert p.read_bytes()[:2] == b"PK"                                    # the two-byte check was satisfied
    assert "isn't in the format" in refused(voicepack.check_pickle, p)
    assert "isn't in the format" in refused(voicepack.pickle_globals, p)


def test_import_of_a_voice_whose_weights_are_a_tar_then_a_zip_is_refused(voices, tmp_path):
    root, src = voices
    files = {"gpt.ckpt": _tar_then_zip(tmp_path), "sovits.pth": torch_like_zip(GOOD_PKL, b"05"), "ref.wav": wav_bytes(5)}
    d = write_pack(src, engine="gptsovits", files=files)
    assert "isn't in the format" in refused(voicepack.import_folder, d)
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("head", [b"PKab", b"05ab", b"PK\x03\x05"])
def test_the_first_four_bytes_must_be_a_zip_header_not_just_pk_or_05(tmp_path, head):
    """torch._is_zipfile reads four bytes. The pickle is the second entry here, so no other check sees the first."""
    raw = _weights(("archive/data/0", bytes(8)), ("archive/data.pkl", GOOD_PKL))
    p = tmp_path / "w.ckpt"
    p.write_bytes(head + raw[4:])
    assert "isn't in the format" in refused(voicepack.check_pickle, p)
    p.write_bytes(b"PK\x03\x04" + raw[4:])
    voicepack.check_pickle(p)                                              # the real header is accepted


def test_a_zip_with_bytes_in_front_of_it_is_refused_even_when_it_starts_with_the_four_zip_bytes(tmp_path):
    p = tmp_path / "w.ckpt"
    p.write_bytes(b"PK\x03\x04" + bytes(100) + torch_like_zip(GOOD_PKL))   # looks like a zip header, then data, then a zip
    assert "isn't in the format" in refused(voicepack.check_pickle, p)


def test_the_pickle_must_sit_in_the_archive_folder_torch_names_by_the_first_entry(tmp_path):
    """torch opens "<archive>/data.pkl" where the archive is the first entry's top folder; a pickle in another folder is not that file."""
    p = tmp_path / "w.ckpt"
    p.write_bytes(_weights(("archive/data/0", bytes(8)), ("other/data.pkl", GOOD_PKL)))
    assert "isn't in the format" in refused(voicepack.check_pickle, p)
    p.write_bytes(_weights(("archive/data/0", bytes(8)), ("archive/data.pkl", GOOD_PKL)))
    voicepack.check_pickle(p)                                              # the same entries under one folder are fine


def test_import_of_a_voice_whose_weights_hide_a_pickle_in_another_case_is_refused(voices):
    root, src = voices
    files = {"gpt.ckpt": _weights(("archive/data.PKL", EVIL_GLOBAL), ("archive/zz.pkl", GOOD_PKL)),
             "sovits.pth": torch_like_zip(GOOD_PKL, b"05"), "ref.wav": wav_bytes(5)}
    d = write_pack(src, engine="gptsovits", files=files)
    assert "isn't in the format" in refused(voicepack.import_folder, d)
    assert list(root.iterdir()) == []                                      # nothing left behind


def test_import_of_a_gptsovits_voice_scans_its_weights(voices):
    root, src = voices
    files = {"gpt.ckpt": torch_like_zip(EVIL_GLOBAL), "sovits.pth": torch_like_zip(GOOD_PKL, b"05"), "ref.wav": wav_bytes(5)}
    d = write_pack(src, engine="gptsovits", files=files)
    assert "contains code" in refused(voicepack.import_folder, d)
    assert list(root.iterdir()) == []                                      # nothing left behind, not even .incoming
    good = write_pack(src, vid="fine", engine="gptsovits")
    assert voicepack.import_folder(good).engine == "gptsovits"


def test_import_checks_the_copy_so_a_bad_hash_leaves_nothing(voices):
    root, src = voices
    d = write_pack(src)
    edit_manifest(d, lambda m: m["files"]["voice.safetensors"].update(sha256="0" * 64))
    assert "damaged" in refused(voicepack.import_folder, d)
    assert list(root.iterdir()) == []


def test_import_refuses_a_subfolder_or_a_link_in_the_voice_folder(voices, monkeypatch):
    root, src = voices
    d = write_pack(src)
    (d / "sub").mkdir()
    assert "subfolders or links" in refused(voicepack.import_folder, d)
    (d / "sub").rmdir()
    assert voicepack.import_folder(d).ok
    d2 = write_pack(src, vid="other")
    monkeypatch.setattr(voicepack, "_is_link", lambda p: p.name == "notes.txt")
    (d2 / "notes.txt").write_text("x")
    assert "subfolders or links" in refused(voicepack.import_folder, d2)


def test_import_refuses_a_picked_folder_that_is_not_a_voice_folder(voices):
    root, src = voices
    plain = src / "just-a-folder"
    plain.mkdir()
    assert "Choose a voice folder" in refused(voicepack.import_folder, plain)
    assert "That isn't a folder" in refused(voicepack.import_folder, src / "nope.connorvoice")


def test_an_id_already_imported_asks_and_replace_swaps_it(voices):
    root, src = voices
    d = write_pack(src)
    voicepack.import_folder(d)
    with pytest.raises(VoicePackExists) as e:
        voicepack.import_folder(d)
    assert e.value.pack.id == "example-voice" and "already imported" in str(e.value)
    edit_manifest(d, lambda m: m.update(name="Renamed"))
    p = voicepack.import_folder(d, replace=True)
    assert p.name == "Renamed" and voicepack.get("example-voice").name == "Renamed"
    assert sorted(x.name for x in root.iterdir()) == ["example-voice.connorvoice"]


def test_a_failed_replace_keeps_the_old_voice(voices):
    root, src = voices
    d = write_pack(src)
    voicepack.import_folder(d)
    bad = write_pack(src, vid="example-voice", folder="x/example-voice.connorvoice")
    edit_manifest(bad, lambda m: m["files"]["voice.safetensors"].update(sha256="0" * 64))
    assert "damaged" in refused(voicepack.import_folder, bad, replace=True)
    assert voicepack.get("example-voice").ok and [x.name for x in root.iterdir()] == ["example-voice.connorvoice"]


def test_import_refuses_when_the_disk_is_too_full(voices, monkeypatch):
    root, src = voices
    d = write_pack(src)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(100, 99, 1))
    assert "Not enough free disk space" in refused(voicepack.import_folder, d)
    assert list(root.iterdir()) == []


def test_a_file_that_grows_while_it_is_copied_is_stopped(tmp_path):
    big = tmp_path / "big.bin"
    big.write_bytes(bytes(100))
    voicepack._copy_capped(big, tmp_path / "ok.bin", 100)
    assert "grew past" in refused(voicepack._copy_capped, big, tmp_path / "no.bin", 99)


def test_remove_deletes_that_voice_only(voices):
    root, src = voices
    voicepack.import_folder(write_pack(src, vid="one"))
    voicepack.import_folder(write_pack(src, vid="two"))
    (root / "keep.txt").write_text("not a voice")
    assert voicepack.remove("one") is True
    assert sorted(x.name for x in root.iterdir()) == ["keep.txt", "two.connorvoice"]
    assert voicepack.remove("one") is False
    assert (src / "one.connorvoice").exists()                              # the folder it came from is the user's


def test_remove_refuses_anything_that_is_not_a_voice_id(voices):
    root, _ = voices
    (root.parent / "outside").mkdir()
    for bad in ("../outside", "..", "", "a/b", "A", "builtin:alba"):
        assert "isn't a voice id" in refused(voicepack.remove, bad)
    assert (root.parent / "outside").exists()


def test_remove_of_a_link_only_unlinks_it(voices, monkeypatch):
    root, _ = voices
    target = root.parent / "precious"
    target.mkdir()
    (target / "file.txt").write_text("keep me")
    d = root / "linked.connorvoice"
    d.mkdir()
    removed = []
    monkeypatch.setattr(voicepack, "_is_link", lambda p: p == d)
    monkeypatch.setattr(voicepack.os, "unlink", lambda p: removed.append(("unlink", p)))
    monkeypatch.setattr(voicepack.shutil, "rmtree", lambda p: removed.append(("rmtree", p)))
    assert voicepack.remove("linked") is True
    assert removed == [("unlink", d)]


def test_imported_voices_never_reach_a_release_zip():
    """git archive ships tracked files only: data/ and any *.connorvoice folder stay ignored."""
    from pathlib import Path
    ignore = (Path(__file__).resolve().parents[3] / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "data/" in ignore and "data/voices/" in ignore and "*.connorvoice/" in ignore
