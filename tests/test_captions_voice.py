from middleman.generate.captions import build_states, chunk_words, render_state, write_caption_track
from middleman.generate.voice import join_scenes, scene_times, words_from_alignment


def _words(text, start=0.0, step=0.4, scene=0):
    out, t = [], start
    for w in text.split():
        out.append({"text": w, "start": round(t, 3), "end": round(t + 0.3, 3), "scene": scene})
        t += step
    return out


def test_join_and_alignment_to_words_and_scenes():
    text, spans = join_scenes(["Stop  scrolling.", "Here is why"])
    assert text == "Stop scrolling. Here is why"
    assert spans == [(0, 15), (16, 27)]
    chars = list(text)
    starts = [i * 0.05 for i in range(len(chars))]
    ends = [s + 0.05 for s in starts]
    words = words_from_alignment(chars, starts, ends, spans)
    assert [w["text"] for w in words] == ["Stop", "scrolling.", "Here", "is", "why"]
    assert [w["scene"] for w in words] == [0, 0, 1, 1, 1]
    assert words[2]["start"] == 16 * 0.05

    times = scene_times(words, 2, total=2.0)
    assert times[0]["start"] == 0.0 and times[0]["end"] == words[2]["start"]
    assert times[1]["end"] == 2.0


def test_scene_without_words_gets_a_slot():
    words = [{"text": "a", "start": 0.1, "end": 0.2, "scene": 0}, {"text": "b", "start": 3.0, "end": 3.2, "scene": 2}]
    t = scene_times(words, 3, total=4.0)
    assert t[1]["start"] == 1.55  # midway between scene 0 start (0.1) and scene 2 start (3.0)
    assert all(x["end"] > x["start"] for x in t)


def test_chunking_breaks_on_punctuation_and_length():
    chunks = chunk_words(_words("Stop scrolling. This one trick saves you hours every week"))
    texts = [" ".join(w["text"] for w in c) for c in chunks]
    assert texts[0] == "Stop scrolling."
    assert all(len(c) <= 3 for c in chunks)


def test_states_cover_timeline_without_gaps(tmp_path):
    words = _words("Stop scrolling. This one trick saves you hours", start=0.2)
    st = [{"start": 0.0, "end": 1.5}, {"start": 1.5, "end": 3.5}]
    states = build_states(words, st, ["Hook text", "Scene two"], 3.5)
    assert states[0][0] == 0.0 and states[-1][1] == 3.5
    for (_a0, a1, _), (b0, _, _) in zip(states, states[1:]):
        assert a1 == b0
    assert states[0][2].top == "Hook text" and states[0][2].top_is_hook
    assert any(s.active is not None for _, _, s in states)
    assert states[-1][2].top == "Scene two"

    img = render_state(states[1][2], 540, 960)
    assert img.size == (540, 960) and img.mode == "RGBA"
    concat = write_caption_track(states, tmp_path / "caps", 540, 960)
    lines = concat.read_text().splitlines()
    assert lines[0] == "ffconcat version 1.0"
    assert sum(1 for line in lines if line.startswith("duration")) == len(states)
    assert lines[-1].startswith("file")  # last file repeated


def test_kyrgyz_letters_get_a_font_that_draws_them():
    from middleman.generate import fonts

    path = fonts.pick_font(None, "Баарынан маанилүүсү — Өмүр, таң")
    if path is None:
        import pytest

        pytest.skip("no system fonts available")
    assert fonts.covers(path, "ҮӨҢүөң"), path
    # Latin-only text keeps the first (preferred) available font.
    latin = fonts.pick_font(None, "Hello world")
    assert latin == next(p for p in fonts.CANDIDATES if __import__("os").path.exists(p))


def test_the_bundled_font_is_used_everywhere():
    from middleman.generate import fonts

    assert fonts.BUNDLED.exists()
    assert fonts.pick_font(None, "Hello world") == str(fonts.BUNDLED)
    assert fonts.pick_font(None, "Баарынан маанилүүсү — Өмүр, таң, Türkiye’de 5€") == str(fonts.BUNDLED)
