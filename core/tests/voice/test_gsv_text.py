"""What GPT-SoVITS is sent: times and numbers as words, in short sentences, no AM or PM left at the end.

The probe sentences are the ones in tts-bench results.md, run 2 ("what text does Connor need for times"), which found
the time read right 9 times in 9 once it was words in a sentence of its own."""
import re

import pytest

from connor.voice import gsv_text as g
from connor.voice.gsv_text import normalise

MORNING = "It's three eighteen in the morning."
DEGREES = "It's seventy two degrees."

PROBES = [                                  # tts-bench scripts/time_probe.py, in order
    "It's 3:18 AM and 72 degrees.",
    "It's 3:18 a.m. and 72 degrees.",
    "It's three eighteen A M and 72 degrees.",
    "It's three eighteen in the morning and 72 degrees.",
    "It's three eighteen in the morning and seventy two degrees.",
    "It's three eighteen A M and seventy two degrees.",
    "It's 3:18 in the morning and seventy two degrees.",
]


@pytest.mark.parametrize("probe", PROBES)
def test_every_time_probe_becomes_the_time_in_one_sentence_and_the_degrees_in_another(probe):
    assert normalise(probe) == [MORNING, DEGREES]


def test_the_probe_without_am_keeps_the_time_as_it_is_said():
    assert normalise("It's three eighteen and seventy two degrees.") == ["It's three eighteen.", DEGREES]


def test_the_split_digit_probe_stays_split():
    assert normalise("It's 3:18 AM. It's 72 degrees.") == [MORNING, DEGREES]


def test_the_full_sentence_form_that_read_best_stays_two_sentences():
    assert normalise("The time is 3:18 AM and the temperature is 72 degrees.") == [
        "The time is three eighteen in the morning.", "The temperature is seventy two degrees."]


@pytest.mark.parametrize("text,words", [
    ("It's 3:18 AM.", "It's three eighteen in the morning."),
    ("It's 3:18 PM.", "It's three eighteen in the afternoon."),
    ("Dinner is at 6:30 PM.", "Dinner is at six thirty in the evening."),
    ("Dinner is at 6 pm.", "Dinner is at six in the evening."),
    ("Bed at 11:45 PM.", "Bed at eleven forty five at night."),
    ("It's 12:05 AM.", "It's twelve oh five at night."),
    ("Lunch at 12:30 PM.", "Lunch at twelve thirty in the afternoon."),
    ("Up at 7 AM.", "Up at seven in the morning."),
    ("Up at 7:00 a.m.", "Up at seven in the morning."),
    ("The train is at 15:30.", "The train is at three thirty in the afternoon."),
    ("It's 3:18.", "It's three eighteen."),
    ("Wake me at 5:00.", "Wake me at five o'clock."),
])
def test_times_are_words_and_am_and_pm_say_the_part_of_the_day(text, words):
    assert normalise(text) == [words]


def test_no_piece_ends_in_am_or_pm():
    for t in ["It's 3:18 AM", "See you at 5 PM, and bring 2 friends", "It's 3:18 a.m.", "At 9:15 P.M. we leave.",
              "Meet at 4 pm; the show is at 8 pm"]:
        for piece in normalise(t):
            assert not re.search(r"\b[AaPp]\.?\s?[Mm]\.?$", piece) or piece.endswith(" am."), (t, piece)
            assert not re.search(r"(?<!\w)[AP]M\b|(?<!\w)[ap]\.m\.|(?<!\w)[AP]\.M\.", piece), (t, piece)


def test_a_period_after_a_dotted_am_that_ends_the_sentence_is_kept_and_one_inside_it_is_not():
    assert normalise("It's 3:18 a.m. It's cold.") == [MORNING, "It's cold."]
    assert normalise("Be there by 7 a.m. sharp please.") == ["Be there by seven in the morning sharp please."]


@pytest.mark.parametrize("n,words", [
    (0, "zero"), (7, "seven"), (13, "thirteen"), (21, "twenty one"), (72, "seventy two"), (100, "one hundred"),
    (101, "one hundred one"), (999, "nine hundred ninety nine"), (1001, "one thousand one"),
    (1200, "one thousand two hundred"), (1_000_000, "one million"), (2_500_000_000, "two billion five hundred million"),
])
def test_integers_in_words(n, words):
    assert g.int_to_words(n) == words


@pytest.mark.parametrize("text,words", [
    ("I have 3 apples.", "I have three apples."),
    ("That's 1,200 steps.", "That's one thousand two hundred steps."),
    ("It is 3.5 miles.", "It is three point five miles."),
    ("Press 0 now.", "Press zero now."),
    ("It's 50% done.", "It's fifty percent done."),
    ("It's 72.5% done.", "It's seventy two point five percent done."),
    ("It's 72°F outside.", "It's seventy two degrees Fahrenheit outside."),
    ("It's 21 °C outside.", "It's twenty one degrees Celsius outside."),
    ("It's -5 degrees.", "It's minus five degrees."),
    ("It costs $5.", "It costs five dollars."),
    ("It costs $5.50.", "It costs five dollars fifty cents."),
    ("It costs $1.", "It costs one dollar."),
    ("It costs £2.", "It costs two pounds."),
    ("It costs €3.01.", "It costs three euros one cent."),
    ("It costs $1.5 million.", "It costs one point five million dollars."),
    ("The 3rd and 21st.", "The third and twenty first."),
    ("The 12th floor.", "The twelfth floor."),
    ("Open pages 5-10.", "Open pages five to ten."),
    ("It happened in 1984.", "It happened in nineteen eighty four."),
    ("Since 2026 it works.", "Since twenty twenty six it works."),
    ("In 2005 we met.", "In two thousand five we met."),
    ("The 1990s were fun.", "The nineteen nineties were fun."),
    ("On 2026-12-06 it ended.", "On December sixth twenty twenty six it ended."),
    ("Call 5551234567 now.", "Call five five five one two three four five six seven now."),
    ("Room 007.", "Room zero zero seven."),
])
def test_numbers_words(text, words):
    assert normalise(text) == [words]


def test_a_plain_sentence_comes_back_exactly_as_it_was():
    for t in ["Sure, I can do that.", "The weather looks nice today.", "I like salt and pepper.", "Hello there!",
              "Why not? Because I said so.", "no capital and no full stop", "Dr. Smith and Mr. Jones agreed."]:
        assert "".join(normalise(t)).replace(" ", "") == t.replace(" ", ""), t
    assert normalise("Sure, I can do that.") == ["Sure, I can do that."]
    assert normalise("no capital and no full stop") == ["no capital and no full stop"]


def test_two_plain_sentences_are_two_pieces_and_abbreviations_do_not_cut():
    assert normalise("Why not? Because I said so.") == ["Why not?", "Because I said so."]
    assert normalise("Dr. Smith said it is 72 degrees. Mr. Jones agreed.") == [
        "Dr. Smith said it is seventy two degrees.", "Mr. Jones agreed."]


def test_nothing_to_say_is_nothing_to_send():
    assert normalise("") == [] and normalise("   ") == [] and normalise("...") == [] and normalise(None) == []   # type: ignore[arg-type]


def test_a_long_sentence_is_cut_at_a_comma_and_but_a_short_one_is_not():
    long = "I went to the store, and then I bought some bread and milk for the whole week ahead."
    assert normalise(long) == ["I went to the store.", "Then I bought some bread and milk for the whole week ahead."]
    assert normalise("I went out, and I came back.") == ["I went out, and I came back."]


def test_a_semicolon_between_facts_with_a_number_cuts():
    assert normalise("You have 3 new messages; the first came at 9 pm.") == ["You have three new messages.", "The first came at nine at night."]


def test_a_plain_and_between_things_without_numbers_never_cuts():
    assert normalise("The salt and the pepper and the bread and the milk are on the table over there.") == [
        "The salt and the pepper and the bread and the milk are on the table over there."]


def test_it_carries_its_to_the_bare_number_but_not_a_made_up_subject():
    assert normalise("It's 3:18 AM and 72 degrees and sunny.") == [MORNING, "It's seventy two degrees and sunny."]
    assert normalise("The time is 3:18 AM and 72 degrees.") == ["The time is three eighteen in the morning.", "Seventy two degrees."]
    assert normalise("I have 3 apples and 4 oranges.") == ["I have three apples.", "I have four oranges."]


def test_two_numbers_that_make_one_thought_are_not_cut_apart():
    assert normalise("The 3rd and 21st.") == ["The third and twenty first."]
    assert normalise("5 and 6 are numbers.") == ["Five and six are numbers."]
    assert normalise("Meet at 1:30 and bring 2 friends.") == ["Meet at one thirty and bring two friends."]


def test_a_length_of_time_a_version_and_a_ratio_are_not_read_as_a_time_of_day():
    assert normalise("It was 1:02:03 long.") == ["It was one hour two minutes three seconds long."]
    assert normalise("It ran 0:45:01.") == ["It ran forty five minutes one second."]
    assert normalise("Version 1.2.3 is out.") == ["Version one point two point three is out."]
    assert normalise("Ratio 25:61 holds.") == ["Ratio twenty five to sixty one holds."]
    assert normalise("It's 99:99 now.") == ["It's ninety nine to ninety nine now."]


def test_markers_never_reach_the_engine():
    for t in PROBES + ["a \ue000b\ue001 c 5"]:
        assert not any(g.S in p or g.E in p for p in normalise(t))


def test_pieces_end_with_punctuation_when_the_text_was_changed():
    for t in PROBES:
        assert all(p[-1] in ".!?" for p in normalise(t))


def test_a_length_of_time_with_units_glued_to_the_numbers_is_read_as_words():
    assert normalise("It took 1h 30m.") == ["It took one hour thirty minutes."]
    assert normalise("Ran for 2h 10m 5s.") == ["Ran for two hours ten minutes five seconds."]
    assert normalise("Wait 45 min.") == ["Wait forty five minutes."]
    assert "oneh" not in "".join(normalise("It took 1h 30m."))


def test_a_length_of_time_with_no_space_at_all_is_read_as_words():
    assert normalise("It took 1h30m.") == ["It took one hour thirty minutes."]
    assert normalise("Ran for 2h10m5s.") == ["Ran for two hours ten minutes five seconds."]


def test_a_toll_free_number_with_a_leading_one_is_read_digit_by_digit():
    assert normalise("Call 1-800-555-0199 now.") == ["Call one eight zero zero five five five zero one nine nine now."]


def test_a_phone_number_with_a_dash_is_read_digit_by_digit_and_not_as_a_range():
    assert normalise("Call 555-1234 now.") == ["Call five five five one two three four now."]
    assert normalise("Call 555-123-4567.") == ["Call five five five one two three four five six seven."]
    assert normalise("Open pages 5-10.") == ["Open pages five to ten."]                      # a real range stays one
