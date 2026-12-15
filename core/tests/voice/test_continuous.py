"""Continuous mode: VAD segmentation, barge-in / echo rejection, transcript echo filter."""
from types import SimpleNamespace

import numpy as np
import pytest

from connor import paths
from connor.config import Settings
from connor.voice.continuous import ContinuousListener, ListenerCallbacks
from connor.voice.vad import (WINDOW, WINDOW_MS, BargeInDetector, Segmenter, SegmenterConfig,
                              SileroStream, is_echo_text)

SR = 16000
WAV = paths.DATA / "cache" / "voice_test" / "sapi1.wav"


def stt(**kw):
    s = Settings().stt
    for k, v in kw.items():
        setattr(s, k, v)
    return s


class Recorder:
    def __init__(self):
        self.utts, self.discards, self.hearing, self.barges, self.starts = [], [], [], 0, []

    def callbacks(self):
        def barge():
            self.barges += 1
        return ListenerCallbacks(
            on_segment_start=lambda pre, ov: self.starts.append((len(pre), ov)),
            on_utterance=self.utts.append, on_discard=self.discards.append,
            on_hearing=self.hearing.append, on_barge_in=barge)


# ---------------------------------------------------------------- real Silero on real speech
def _speech():
    from connor.voice.stt_whisper import load_wav_16k
    return load_wav_16k(WAV)


@pytest.mark.skipif(not WAV.exists(), reason="needs the SAPI test WAV")
def test_silero_segments_one_utterance_with_endpoint_timing():
    speech = _speech()
    lead, trail = 0.8, 1.5
    audio = np.concatenate([np.zeros(int(lead * SR), np.float32), speech,
                            np.zeros(int(trail * SR), np.float32)])
    rec = Recorder()
    lst = ContinuousListener(stt(endpoint_silence_ms=700), rec.callbacks())
    lst.start(open_mic=False)
    for i in range(0, len(audio), 320):          # 20 ms chunks like the mic callback
        lst.feed(audio[i:i + 320])
    lst.drain()
    lst.stop()
    assert len(rec.utts) == 1, (rec.utts, rec.discards)
    seg = rec.utts[0].segment
    assert rec.hearing == [True, False]
    # endpoint fires ~endpoint_silence_ms after the last speech window
    gap_ms = (seg.closed_s - seg.end_s) * 1000
    assert 650 <= gap_ms <= 800, gap_ms
    # speech start found within ~0.35 s of where SAPI starts talking (it has a short lead-in)
    assert lead <= seg.start_s <= lead + 0.35
    # pre-roll included: the segment audio begins ~300 ms before the detected start
    pre_s = len(seg.audio) / SR - (seg.end_s - seg.start_s) - 0.2
    assert pre_s >= 0.25
    assert not rec.utts[0].overlapped and not rec.utts[0].barged


def test_silero_ignores_silence_and_low_noise():
    rng = np.random.default_rng(3)
    noise = (rng.standard_normal(SR * 3) * 0.003).astype(np.float32)
    rec = Recorder()
    lst = ContinuousListener(stt(), rec.callbacks())
    lst.start(open_mic=False)
    lst.feed(np.zeros(SR, np.float32))
    lst.feed(noise)
    lst.drain()
    lst.stop()
    assert rec.utts == [] and rec.starts == []


def test_silero_stream_matches_batch_model():
    from faster_whisper.vad import get_vad_model
    rng = np.random.default_rng(0)
    x = (rng.standard_normal(WINDOW * 20) * 0.05).astype(np.float32)
    batch = get_vad_model()(x).reshape(-1)
    s = SileroStream()
    stream = np.array([s.prob(x[i:i + WINDOW]) for i in range(0, len(x), WINDOW)])
    assert np.allclose(batch, stream, atol=1e-5)


# ---------------------------------------------------------------- segmenter (pure)
def test_segmenter_short_blip_and_hysteresis():
    seg = Segmenter(SegmenterConfig(endpoint_silence_ms=320, min_speech_ms=250))
    w = np.zeros(WINDOW, np.float32)
    evs = []
    for p in [0.0] * 5 + [0.9] * 3 + [0.0] * 15:
        evs += seg.feed(w, p)
    kinds = [e.kind for e in evs]
    assert kinds == ["start", "end"]
    assert evs[1].segment.speech_ms == pytest.approx(3 * WINDOW_MS)   # caller discards (< min)
    # a single speech window does not open a segment (start_ms = 64)
    seg2 = Segmenter()
    assert [e.kind for p in [0.9, 0.0, 0.9, 0.0] for e in seg2.feed(w, p)] == []


# ---------------------------------------------------------------- barge-in detector
def run_detector(det, n, prob, mic, out):
    hits = [det.update(prob, mic, out) for _ in range(n)]
    return hits.index(True) if True in hits else None


def test_echo_level_never_triggers():
    det = BargeInDetector(sensitivity=0.5)
    # speakers: echo at -16 dB of the output, Connor's voice is "speech" to the VAD
    assert run_detector(det, 200, prob=0.95, mic=0.03, out=0.2) is None


def test_learned_coupling_blocks_loud_speaker_echo():
    det = BargeInDetector(sensitivity=0.5)
    # echo louder than the initial guess (coupling 0.5) -> still no trigger, coupling adapts up
    assert run_detector(det, 200, prob=0.95, mic=0.1, out=0.2) is None
    assert det.coupling > 0.4


def test_loud_user_speech_triggers_after_sustain():
    det = BargeInDetector(sensitivity=0.5)
    i = run_detector(det, 100, prob=0.95, mic=0.3, out=0.2)
    assert i is not None
    assert (i + 1) * WINDOW_MS == pytest.approx(det.required_ms, abs=WINDOW_MS)


def test_sensitivity_scales_requirements():
    strict, easy = BargeInDetector(sensitivity=0.0), BargeInDetector(sensitivity=1.0)
    assert strict.required_ms == 400 and easy.required_ms == 250
    assert strict.prob_threshold > easy.prob_threshold and strict.margin > easy.margin


def test_short_bursts_do_not_accumulate():
    det = BargeInDetector(sensitivity=0.5)
    for _ in range(20):          # 5 speech windows then 4 quiet ones, repeatedly
        for _ in range(5):
            assert not det.update(0.95, 0.3, 0.2)
        for _ in range(4):
            det.update(0.1, 0.01, 0.2)
    assert not det.triggered


# ---------------------------------------------------------------- listener-level barge-in
class FakeVad:
    """Speech probability from the window's level: loud = speech."""

    def prob(self, w):
        return 0.95 if np.abs(w).mean() > 0.01 else 0.02


def tone_windows(n, level):
    t = np.arange(WINDOW * n) / SR
    return (np.sin(2 * np.pi * 220 * t) * level * np.sqrt(2)).astype(np.float32)


def make_listener(rec, speaking, out_level, **kw):
    return ContinuousListener(stt(**kw), rec.callbacks(), tts_speaking=lambda: speaking["on"],
                              output_level=lambda lb: out_level["v"], vad_factory=FakeVad)


def feed_windows(lst, audio):
    for i in range(0, len(audio), WINDOW):
        lst.process_window(audio[i:i + WINDOW])


def test_echo_while_speaking_is_discarded():
    rec = Recorder()
    speaking, out = {"on": True}, {"v": 0.2}
    lst = make_listener(rec, speaking, out)
    # Connor's voice leaking at rms 0.03 for 2 s, then silence
    feed_windows(lst, np.concatenate([tone_windows(60, 0.03), np.zeros(WINDOW * 40, np.float32)]))
    assert rec.barges == 0
    assert rec.utts == [] and rec.discards == ["overlap"]


def test_user_barge_in_triggers_and_keeps_first_words():
    rec = Recorder()
    speaking, out = {"on": True}, {"v": 0.2}
    lst = make_listener(rec, speaking, out)
    feed_windows(lst, tone_windows(20, 0.03))            # echo only
    assert rec.barges == 0
    user = tone_windows(40, 0.3)
    for i in range(0, len(user), WINDOW):
        lst.process_window(user[i:i + WINDOW])
        if rec.barges:                                   # service stops TTS on barge-in
            speaking["on"], out["v"] = False, 0.0
    feed_windows(lst, np.zeros(WINDOW * 40, np.float32))
    assert rec.barges == 1
    assert len(rec.utts) == 1
    u = rec.utts[0]
    assert u.barged and u.check_echo
    # the segment covers the whole user phrase (incl. the words before the trigger) + pre-roll
    assert len(u.segment.audio) >= len(user)
    assert u.segment.speech_ms >= 40 * WINDOW_MS


def test_barge_in_disabled_means_deaf_while_speaking():
    rec = Recorder()
    speaking, out = {"on": True}, {"v": 0.2}
    lst = make_listener(rec, speaking, out, barge_in=False)
    feed_windows(lst, np.concatenate([tone_windows(40, 0.3), np.zeros(WINDOW * 40, np.float32)]))
    assert rec.barges == 0 and rec.utts == [] and rec.discards == ["overlap"]


def test_speech_after_playback_end_is_accepted():
    rec = Recorder()
    speaking, out = {"on": True}, {"v": 0.2}
    lst = make_listener(rec, speaking, out, barge_in=False)
    feed_windows(lst, tone_windows(5, 0.3))              # starts during the last words
    speaking["on"], out["v"] = False, 0.0
    feed_windows(lst, np.concatenate([tone_windows(20, 0.3), np.zeros(WINDOW * 40, np.float32)]))
    assert len(rec.utts) == 1 and rec.utts[0].overlapped and rec.utts[0].check_echo


def test_one_shot_ignores_audio_after_first_utterance():
    rec = Recorder()
    lst = ContinuousListener(stt(), rec.callbacks(), vad_factory=FakeVad, one_shot=True)
    phrase = np.concatenate([tone_windows(20, 0.3), np.zeros(WINDOW * 40, np.float32)])
    feed_windows(lst, phrase)
    assert len(rec.utts) == 1 and lst.finished
    feed_windows(lst, phrase)
    assert len(rec.utts) == 1 and rec.starts == [rec.starts[0]]


def test_idle_auto_off():
    rec = Recorder()
    t = {"now": 0.0}
    fired = []
    lst = ContinuousListener(stt(), rec.callbacks(), vad_factory=FakeVad, idle_off_s=2.0,
                             clock=lambda: t["now"])
    lst.cb.on_idle = lambda: fired.append(1)
    for _ in range(100):
        t["now"] += WINDOW / SR
        lst.process_window(np.zeros(WINDOW, np.float32))
    assert fired == [1]


# ---------------------------------------------------------------- transcript echo filter
def test_echo_text_filter():
    spoken = ["It's going to be sunny and around seventy degrees tomorrow.",
              "Want me to set a reminder?"]
    assert is_echo_text("it's going to be sunny and around seventy", spoken)
    assert is_echo_text("Want me to set a reminder", spoken)
    assert is_echo_text("sunny and around seventy degrees tomorrow want me to", spoken)
    assert not is_echo_text("No, stop. What about Saturday?", spoken)
    assert not is_echo_text("set a timer for ten minutes", spoken)
    assert not is_echo_text("anything", [])
