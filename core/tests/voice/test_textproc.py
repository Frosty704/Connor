from connor.voice.textproc import SentenceChunker, split_sentences, strip_markdown


def stream(text: str, step: int = 1) -> list[str]:
    c = SentenceChunker()
    out = []
    for i in range(0, len(text), step):
        out += c.feed(text[i:i + step])
    return out + c.flush()


def test_strip_markdown_basics():
    md = "## Weather\n**Sunny** and *warm*, see [the forecast](https://x.com/a) or https://example.com/page."
    t = strip_markdown(md)
    assert "#" not in t and "*" not in t
    assert "the forecast" in t
    assert "https" not in t and "link" in t


def test_bullets_and_numbers():
    t = strip_markdown("- one\n- two\n1. three\n* four")
    assert t.split("\n") == ["one", "two", "three", "four"]


def test_code_fence_omitted():
    out = split_sentences("Here you go:\n```python\nprint('hi')\nx = 1. y = 2.\n```\nThat's it.")
    joined = " ".join(out)
    assert "print" not in joined and "x = 1" not in joined
    assert "code omitted" in joined
    assert out[-1] == "That's it."


def test_inline_code_kept_text():
    assert strip_markdown("Run `pip install x` now.") == "Run pip install x now."


def test_streaming_sentence_boundaries():
    text = "Hello there! It's 3.5 degrees outside. Dr. Smith said hi? Yes.\nNext line"
    out = stream(text)
    assert out == ["Hello there!", "It's 3.5 degrees outside.", "Dr. Smith said hi?", "Yes.", "Next line"]
    assert stream(text, 7) == out


def test_sentence_emitted_before_stream_ends():
    c = SentenceChunker()
    assert c.feed("First sentence.") == []          # no whitespace yet: could be "3.5"
    assert c.feed(" Second") == ["First sentence."]
    assert c.flush() == ["Second"]


def test_unclosed_fence_held_back():
    c = SentenceChunker()
    got = c.feed("Look. ```js\nconsole.log('a. b. c.');\n")
    assert got == ["Look."]
    got = c.feed("```\nDone. ")
    assert got == ["(code omitted).", "Done."]


def test_long_clause_split():
    long = ", ".join(["this is a fairly long clause about something"] * 10) + "."
    out = split_sentences(long)
    assert len(out) > 1
    assert all(len(s) <= 320 for s in out)
    assert " ".join(out).replace("  ", " ").count("clause") == 10


def test_no_punctuation_run_is_split():
    words = " ".join(["word"] * 120)
    out = stream(words, 5)
    assert len(out) >= 2 and all(len(s) <= 320 for s in out)


def test_unspeakable_dropped():
    assert split_sentences("---\n***\n| a | b |\n|---|---|\n") == ["a, b"]
