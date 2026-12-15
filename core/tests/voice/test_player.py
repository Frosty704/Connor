import numpy as np

from connor.voice.player import Player


class FakeBackend:
    samplerate = 48000

    def __init__(self):
        self.fill = None
        self.closed = False

    def start(self, fill):
        self.fill = fill

    def close(self):
        self.closed = True


def make():
    be = FakeBackend()
    drains = []
    p = Player(lambda: be, on_drain=lambda: drains.append(1))
    return p, be, drains


def tone(n=4800, sr=48000, level=0.5):
    return (np.sin(np.arange(n) * 2 * np.pi * 440 / sr) * level * 32767).astype("<i2").tobytes()


def test_plays_in_order_and_drains():
    p, be, drains = make()
    assert p.enqueue(tone(480), 48000)
    assert p.enqueue(tone(480), 48000)
    assert p.busy
    out = be.fill(1000)
    assert np.abs(out[:960]).max() > 0.1
    assert np.all(out[960:] == 0)
    assert not p.busy
    assert drains == [1]


def test_clear_is_immediate():
    p, be, drains = make()
    p.enqueue(tone(48000), 48000)
    be.fill(480)
    assert p.busy
    assert p.clear() is True
    assert not p.busy
    out = be.fill(480)
    assert np.all(out == 0)                 # silence on the very next buffer
    assert p.clear() is False               # nothing left


def test_effects_survive_clear_and_mix():
    p, be, _ = make()
    p.play_effect(np.full(480, 0.25, np.float32), 48000)
    p.enqueue(tone(4800), 48000)
    p.clear()
    out = be.fill(480)
    assert np.allclose(out, 0.25, atol=1e-3)


def test_volume_and_resample():
    p, be, _ = make()
    p.volume = 0.5
    pcm = np.full(2400, 16384, "<i2").tobytes()         # 0.5 full scale @ 24 kHz
    p.enqueue(pcm, 24000)
    out = be.fill(4800)
    body = out[100:4600]
    assert np.allclose(body, 0.25, atol=0.01)            # volume applied
    assert 4700 <= np.count_nonzero(out) <= 4800        # 2x upsampled length


def test_reopen_closes_backend():
    p, be, _ = make()
    p.enqueue(tone(480), 48000)
    p.reopen()
    assert be.closed and not p.busy


# --------------------------------------------------------------------------- marks: where playback is
def test_a_mark_fires_when_its_first_sample_reaches_the_device_and_not_before():
    p, be, _ = make()
    hit = []
    p.enqueue(tone(480), 48000)                 # 10 ms of the first sentence
    p.mark(lambda: hit.append("second"))        # the second begins after it
    p.enqueue(tone(480), 48000)
    be.fill(480)                                # the first sentence plays out exactly
    assert hit == []                            # the second hasn't started
    be.fill(10)
    assert hit == ["second"]
    be.fill(1000)
    assert hit == ["second"]                    # once


def test_a_mark_on_an_idle_player_waits_for_sound():
    p, be, _ = make()
    hit = []
    p._ensure()                                 # the output is open, with nothing to say
    p.mark(lambda: hit.append(1))
    be.fill(480)                                # silence: nothing is playing
    assert hit == []
    p.enqueue(tone(480), 48000)
    be.fill(480)
    assert hit == [1]


def test_marks_in_one_buffer_fire_in_order_and_a_clear_drops_the_rest():
    p, be, _ = make()
    hit = []
    p.enqueue(tone(48), 48000)
    p.mark(lambda: hit.append("b"))
    p.enqueue(tone(48), 48000)
    p.mark(lambda: hit.append("c"))
    p.enqueue(tone(480), 48000)
    be.fill(100)                                # past both starts
    assert hit == ["b", "c"]
    p.mark(lambda: hit.append("never"))
    p.enqueue(tone(4800), 48000)
    p.clear()                                   # barge-in
    be.fill(4800)
    assert hit == ["b", "c"]
    p.enqueue(tone(9600), 48000)                # the next reply plays past where the dropped mark was
    be.fill(9600)
    assert hit == ["b", "c"]                    # and a mark never outlives the speech it was set for


def test_a_failing_mark_does_not_stop_the_audio():
    p, be, _ = make()
    p.mark(lambda: 1 / 0)
    p.enqueue(tone(480), 48000)
    out = be.fill(480)
    assert np.abs(out).max() > 0.1
