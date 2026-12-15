import numpy as np

from connor.voice.audio import StatefulResampler, resample
from connor.voice.earcons import KINDS, earcon
from connor.voice.service import parse_yes_no
from connor.voice.stt_whisper import is_hallucination


def test_resample_length_and_tone():
    sr = 48000
    x = np.sin(2 * np.pi * 440 * np.arange(sr) / sr).astype(np.float32)
    y = resample(x, sr, 16000)
    assert len(y) == 16000
    # tone preserved: dominant frequency bin ~440 Hz
    f = np.abs(np.fft.rfft(y))
    assert abs(np.argmax(f) - 440) <= 2


def test_chunked_equals_whole():
    rng = np.random.default_rng(0)
    x = rng.standard_normal(24000).astype(np.float32) * 0.1
    whole = StatefulResampler(24000, 48000).process(x)
    r = StatefulResampler(24000, 48000)
    parts = np.concatenate([r.process(x[i:i + 777]) for i in range(0, len(x), 777)])
    n = min(len(whole), len(parts))
    assert abs(len(whole) - len(parts)) <= 2
    assert np.allclose(whole[:n], parts[:n], atol=1e-5)


def test_earcons_short_and_quiet():
    for k in KINDS:
        e = earcon(k)
        assert 0 < len(e) / 24000 < (1.5 if k == "alarm" else 0.5)
        assert np.abs(e).max() <= 0.2


def test_the_thinking_blip_stays_softer_than_the_others_but_can_be_heard():
    rms = lambda k: float(np.sqrt(np.mean(np.square(earcon(k)))))      # noqa: E731
    gap_db = 20 * np.log10(rms("listen_stop") / rms("thinking"))
    assert 3 < gap_db < 10                                 # it was 17 dB, and nobody could hear it


def test_hallucination_filter():
    assert is_hallucination("Thank you.", rms=0.001, speech_s=1.0)
    assert is_hallucination("Thanks for watching!", rms=0.001, speech_s=2.0)
    assert not is_hallucination("Thank you.", rms=0.05, speech_s=1.0)
    assert not is_hallucination("Set a timer for ten minutes", rms=0.001, speech_s=2.0)


def test_yes_no():
    assert parse_yes_no("Yes.") is True
    assert parse_yes_no("yeah do it") is True
    assert parse_yes_no("No, cancel that") is False
    assert parse_yes_no("what's the weather tomorrow in Seattle") is None
