"""Sound-alike / normalised name matching (connor.names) and the speech-recognition prompt rule."""
import pytest

from connor import names as N

APPS = ["Doodlepad2000", "Google Chrome", "Discord", "Discord Canary", "Spotify", "Notepad", "Notepad++",
        "Notion", "Notion Calendar", "Visual Studio Code", "Microsoft Edge", "SteamVR", "Steam",
        "Steam Link", "JuiceBar", "Game Bar", "VRChat", "Beat Saber", "Grand Theft Auto V",
        "Minecraft Launcher", "Minecraft Education", "OBS Studio", "Sticky Notes", "Word", "Paint"]


def best(q, cands=APPS):
    chosen, options = N.decide(N.rank(q, cands, lambda a: [a]))
    return chosen, options


@pytest.mark.parametrize("heard, want", [
    ("dudel pad", "Doodlepad2000"),
    ("doodle pad", "Doodlepad2000"),
    ("Doodlepad", "Doodlepad2000"),
    ("doodle pad 2000", "Doodlepad2000"),
    ("doodle pad two thousand", "Doodlepad2000"),
    ("doodlepad two thousand", "Doodlepad2000"),
    ("steam vr", "SteamVR"),
    ("Steam V.R.", "SteamVR"),
    ("v r chat", "VRChat"),
    ("beatsaber", "Beat Saber"),
    ("spotifi", "Spotify"),
    ("grand theft auto five", "Grand Theft Auto V"),
    ("notepad", "Notepad"),                     # not Notepad++ (same letters, different name)
    ("notepad plus plus", "Notepad++"),
    ("notion", "Notion"),
    ("word", "Word"),
])
def test_resolves_mishearings(heard, want):
    chosen, options = best(heard)
    assert chosen == want, (heard, chosen, options)


@pytest.mark.parametrize("a, b", [
    ("notepad", "Notion"), ("notion", "Notepad"), ("paint", "Spotify"), ("steam", "Beat Saber"),
    ("photoshop", "Doodlepad2000"), ("word", "Ward"),
])
def test_no_false_positive_matches(a, b):
    assert N.name_score(a, b) < N.MIN_GUESS, (a, b, N.name_score(a, b))


def test_unknown_app_matches_nothing():
    assert best("photoshop") == (None, [])


def test_ambiguous_returns_candidates():
    chosen, options = best("minecraft")
    assert chosen is None and set(options) == {"Minecraft Launcher", "Minecraft Education"}
    chosen, options = best("dudel pad", APPS + ["Doodlepad Edit"])
    assert chosen is None and options[:2] == ["Doodlepad2000", "Doodlepad Edit"]


def test_weak_single_match_is_offered_not_guessed():
    chosen, options = best("krome", ["Google Chrome", "Discord"])
    assert chosen is None and options == ["Google Chrome"]


def test_number_must_match_when_said():
    assert N.name_score("doodlepad 3000", "Doodlepad2000") < N.name_score("doodlepad", "Doodlepad2000")
    assert N.name_score("doodle pad 2000", "Doodlepad2000") > N.name_score("doodle pad 3000", "Doodlepad2000")


@pytest.mark.parametrize("text, toks", [
    ("Doodlepad2000", ("doodlepad", "2000")),
    ("two thousand", ("2000",)),
    ("twenty one pilots", ("21", "pilots")),
    ("three hundred and five", ("300", "and", "5")),
    ("Final Fantasy X", ("final", "fantasy", "10")),
    ("x ray", ("x", "ray")),                    # a lone leading 'x' stays a letter
    ("Notepad++", ("notepad", "plus", "plus")),
    ("Civilization VI", ("civilization", "6")),
])
def test_canon_tokens(text, toks):
    assert N.canon_tokens(text) == toks


def test_same_items_are_not_ambiguous():
    ranked = [(0.8, "Chrome A"), (0.79, "Chrome B")]
    assert N.decide(ranked)[0] is None
    assert N.decide(ranked, same=lambda a, b: True) == ("Chrome A", [])


def test_did_you_mean_text():
    t = N.did_you_mean(["Doodlepad2000", "Doodlepad Edit"], "dudel pad", "app")
    assert "Did you mean: Doodlepad2000 or Doodlepad Edit?" in t and "ask the user" in t and "Nothing was done" in t
    assert "Did you mean: Discord?" in N.did_you_mean(["Discord"], "this cord")


def test_prompt_has_speech_recognition_rule():
    from connor.agent import prompts
    s = prompts.STATIC
    assert "speech recognition" in s and "sound-alike" in s and "Did you mean" in s
    from connor.config import Settings
    blocks = prompts.build_system(Settings(), None, "")
    assert "mishearings" in blocks[0]["text"]
