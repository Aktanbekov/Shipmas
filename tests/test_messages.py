from middleman.config import Settings
from middleman.deliver import messages as m
from middleman.deliver.bot import _gen_args
from middleman.models import Generation


def test_split_respects_limit():
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(300))
    parts = m.split(text, 1000)
    assert all(len(p) <= 1000 for p in parts)
    assert "\n".join(parts) == text
    assert m.split("y" * 2500, 1000) == ["y" * 1000, "y" * 1000, "y" * 500]


def test_md_to_html_escapes_and_formats():
    html = m.md_to_html("# Title\n**bold** <script>\n- item")
    assert "<b>Title</b>" in html and "<b>bold</b>" in html and "&lt;script&gt;" in html and "• item" in html


def test_generation_details():
    g = Generation(id=7, provider="higgsfield", cost_usd=3.21, script={
        "title": "T <1>", "caption": "Cap", "hashtags": ["ai", "tools"], "cover_text": "C",
        "suggested_sound": "", "format_name": "Q&A", "rules_applied": ["Open with a question"],
    })
    text = m.generation_details(g)
    assert "T &lt;1&gt;" in text and "#ai #tools" in text and "$3.21" in text and "AI-generated" in text
    assert "voiceover only" in text


def test_settings_and_cost_text():
    assert "higgsfield" in m.settings_text(Settings(), 1.5)
    assert "Today: $3.00" in m.cost_text({"a": 1.0, "b": 2.0}, {})


def test_gen_args():
    assert _gen_args(["2", "dry"]) == (2, True)
    assert _gen_args([]) == (None, False)
    assert _gen_args(["99"]) == (5, False)
