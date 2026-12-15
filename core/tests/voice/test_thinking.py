from connor.voice.thinking import MAX_S, PERIOD_S, ThinkingSound


class Env:
    def __init__(self):
        self.now = 0.0
        self.plays = 0
        self.silenced = 0
        self.audio = False
        self.pending = False
        self.thinking = True

    def make(self):
        def play():
            self.plays += 1

        def silence():
            self.silenced += 1
        return ThinkingSound(play, silence, lambda: self.audio, lambda: self.pending,
                             lambda: self.thinking, clock=lambda: self.now)


def run(ts, env, until, step=0.05):
    out = []
    while env.now < until:
        env.now += step
        r = ts.tick()
        if r:
            out.append((round(env.now, 2), r))
        if not ts.active:
            break
    return out


def test_waits_for_delay_then_loops():
    env = Env()
    ts = env.make()
    ts.arm(0.9)
    ev = run(ts, env, 0.85)
    assert ev == [] and env.plays == 0                # nothing before the delay
    run(ts, env, 0.95)
    assert env.plays == 1
    run(ts, env, 0.95 + 2 * PERIOD_S + 0.01)
    assert env.plays == 3


def test_no_sound_if_reply_audio_starts_quickly():
    env = Env()
    ts = env.make()
    ts.arm(0.9)
    run(ts, env, 0.5)
    env.audio = True
    ev = run(ts, env, 2.0)
    assert ev[-1][1] == "speech" and env.plays == 0 and env.silenced == 0


def test_stops_instantly_when_speech_audio_begins():
    env = Env()
    ts = env.make()
    ts.arm(0.2)
    run(ts, env, 1.0)
    assert env.plays >= 1
    env.audio = True
    ts.tick()
    assert not ts.active and ts.reason == "speech" and env.silenced == 1


def test_stops_when_turn_ends_without_speech():
    env = Env()
    ts = env.make()
    ts.arm(0.2)
    run(ts, env, 1.0)
    env.thinking = False          # text-only / failed turn
    env.now += 0.05
    assert ts.tick() == "done"


def test_keeps_going_while_reply_is_synthesizing():
    env = Env()
    ts = env.make()
    ts.arm(0.2)
    run(ts, env, 0.5)
    env.thinking, env.pending = False, True     # turn done, first sentence still synthesizing
    run(ts, env, 2.0)
    assert ts.active


def test_no_agent_grace_and_timeout():
    env = Env()
    env.thinking = False
    ts = env.make()
    ts.arm(0.5)
    assert run(ts, env, 10)[-1][1] == "no-agent"
    env2 = Env()
    ts2 = env2.make()
    ts2.arm(0.5)
    assert run(ts2, env2, MAX_S + 5, step=0.5)[-1][1] == "timeout"


def test_cancel_by_user():
    env = Env()
    ts = env.make()
    ts.arm(0.0)
    ts.tick()
    ts.cancel("user")
    assert not ts.active and env.silenced == 1 and ts.tick() is None
