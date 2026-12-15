from connor.vr import bindings_heal as bh

LOG = """\
Mon Nov 02 2026 15:20:20.543 [Info] - [Input] connor.assistant (frame_controller) attempting to load current setting config
Mon Nov 02 2026 15:20:20.600 [Info] - User had an invalid config selected for connor.assistant(knuckles) version 0 < 0 (0) category legacy != steamvr_input. Setting back to default URL file:///x
Mon Nov 02 2026 16:08:02.258 [Info] - SetApplicationPid appkey=connor.assistant pid=24120, external transition
Mon Nov 02 2026 16:08:02.274 [Info] - User had an invalid config selected for connor.assistant(frame_controller) version 0 < 0 (0) category legacy != steamvr_input. Setting back to default URL file:///C:/x
Mon Nov 02 2026 16:08:02.275 [Info] - User had an invalid config selected for other.app(frame_controller) version 0 < 0 (0) category legacy != steamvr_input. Setting back
"""


class FakeSettings:
    def __init__(self):
        self.removed = []

    def removeKeyInSection(self, section, key):
        self.removed.append((section, key))


def test_only_rejections_after_our_pid_anchor():
    assert bh.legacy_rejections(LOG, "connor.assistant", 24120) == ["frame_controller"]


def test_no_anchor_no_action():
    assert bh.legacy_rejections(LOG, "connor.assistant", 999) == []


def test_heal_removes_autosave_keys(tmp_path):
    p = tmp_path / "vrserver.txt"
    p.write_text(LOG, encoding="utf-8")
    s = FakeSettings()
    assert bh.check_and_heal(s, "connor.assistant", 24120, log_path=p) == ["frame_controller"]
    assert ("connor.assistant", "frame_controller_250820_AutosaveURL_steamvrinput") in s.removed
    assert all(sec == "connor.assistant" for sec, _ in s.removed) and len(s.removed) == 3


def test_clean_log_touches_nothing(tmp_path):
    p = tmp_path / "vrserver.txt"
    p.write_text("SetApplicationPid appkey=connor.assistant pid=5, external\nall good\n", encoding="utf-8")
    s = FakeSettings()
    assert bh.check_and_heal(s, "connor.assistant", 5, log_path=p) == [] and s.removed == []
