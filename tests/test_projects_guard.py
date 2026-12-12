import sqlite3
from types import SimpleNamespace

import httpx
import pytest
import respx

from middleman import costs, guard, pipeline
from middleman import projects as prj
from middleman.config import Brand, data_dir
from middleman.db import get_engine, init_db, session
from middleman.deliver import keyboards as kb
from middleman.deliver import messages as m
from middleman.models import Playbook

# ---------------------------------------------------------------- projects


def test_default_project_and_switching():
    init_db()
    first = prj.active_project()
    assert first.name == "My startup" and prj.get_brand().is_template()
    second = prj.create_project("Beta Labs")
    prj.set_active(second.id)
    assert prj.active_project_id() == second.id
    assert prj.get_brand().name == "Beta Labs"


def test_competitors_are_per_project_but_accounts_are_shared():
    init_db()
    a = prj.active_project_id()
    b = prj.create_project("Other").id
    acc1 = pipeline.add_account("tiktok", "shared_rival", a)
    acc2 = pipeline.add_account("tiktok", "@shared_rival", b)
    assert acc1.id == acc2.id  # one Account row: its scraped posts and analysis are reused
    pipeline.add_account("instagram", "only_b", b)
    assert [x.handle for x in pipeline.list_accounts(a)] == ["shared_rival"]
    assert {x.handle for x in pipeline.list_accounts(b)} == {"shared_rival", "only_b"}
    assert pipeline.remove_account("tiktok", "shared_rival", a)
    assert pipeline.list_accounts(a) == [] and len(pipeline.list_accounts(b)) == 2


def test_playbooks_are_per_project():
    init_db()
    a = prj.active_project_id()
    b = prj.create_project("Other").id
    with session() as s:
        s.add(Playbook(project_id=a, version=1, markdown="A"))
        s.add(Playbook(project_id=b, version=1, markdown="B"))
        s.commit()
    assert pipeline.latest_playbook(a).markdown == "A"
    assert pipeline.latest_playbook(b).markdown == "B"


def test_archive_switches_active_and_keeps_one():
    init_db()
    a = prj.active_project_id()
    with pytest.raises(ValueError):
        prj.archive_project(a)
    b = prj.create_project("Other").id
    prj.archive_project(a)
    assert prj.active_project_id() == b and [p.id for p in prj.list_projects()] == [b]


def test_costs_are_attributed_to_project():
    init_db()
    a = prj.active_project_id()
    b = prj.create_project("Other").id
    costs.record("anthropic", 1.0)
    prj.set_active(b)
    costs.record("anthropic", 2.0)
    assert costs.by_project(1) == {a: 1.0, b: 2.0}


def test_upgrade_from_single_brand_database(tmp_path):
    """A database from before projects: columns are added and old rows join the default project."""
    get_engine.cache_clear()
    path = data_dir() / "middleman.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE playbook (id INTEGER PRIMARY KEY, version INTEGER, accounts JSON, stats JSON, "
                "content JSON, markdown VARCHAR, created_at DATETIME)")
    con.execute("INSERT INTO playbook (version, accounts, stats, content, markdown, created_at) "
                "VALUES (3, '[]', '{}', '{}', 'old', '2026-01-01 00:00:00')")
    con.commit()
    con.close()
    init_db()
    book = pipeline.latest_playbook()
    assert book is not None and book.version == 3 and book.project_id == prj.active_project_id()


# ---------------------------------------------------------------- brand profile drafting


class FakeLLM:
    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, **kw):
        self.calls.append(kw)
        return self.result


def _fields(**kw):
    base = dict(name="Acme", one_liner="x", product="y", audience="", pains=[], value_props=[], proof_points=[],
                content_angles=[], tone="", language="en", cta="", do=[], dont=[], visual_style="",
                recurring_character="", characters="", website="", own_handles=[], questions=[])
    return prj.BrandFields(**(base | kw))


def test_brand_schema_is_flat():
    """Optional/nullable or nested fields make the structured-output API reject the schema (after minutes)."""
    schema = prj.BrandFields.model_json_schema()
    assert "$defs" not in schema and set(schema["required"]) == set(schema["properties"])
    for prop in schema["properties"].values():
        assert "anyOf" not in prop and "default" not in prop


def test_draft_brand_reads_website_and_keeps_voice(monkeypatch):
    init_db()
    fake = FakeLLM(_fields(questions=["q?"], recurring_character="", website=""))
    monkeypatch.setattr("middleman.llm.structured", fake)
    with respx.mock() as router:
        router.get("https://acme.io").mock(return_value=httpx.Response(
            200, text="<html><title>Acme</title><script>evil()</script><body><h1>Invoices in 1 click</h1></body></html>",
            headers={"content-type": "text/html"}))
        out = prj.draft_brand("Acme", "We do invoicing for freelancers, see acme.io", Brand(voice_id="MYVOICE"))
    sent = fake.calls[0]["content"]
    assert "Invoices in 1 click" in sent and "evil()" not in sent and '<website url="https://acme.io">' in sent
    assert out.profile.voice_id == "MYVOICE"  # not typed by the founder -> unchanged
    assert out.questions == ["q?"] and out.profile.website is None and out.profile.recurring_character is None
    assert fake.calls[0]["effort"] == "low" and fake.calls[0]["output_model"] is prj.BrandFields


def test_revise_brand_can_change_voice_when_typed(monkeypatch):
    monkeypatch.setattr("middleman.llm.structured", FakeLLM(_fields(product="p")))
    out = prj.revise_brand(Brand(name="Acme", product="p", voice_id="old"), "use voice id JBFqnCBsd6RMkjVDRZzb please")
    assert out.profile.voice_id == "JBFqnCBsd6RMkjVDRZzb"
    out = prj.revise_brand(Brand(name="Acme", product="p", voice_id="old"), "tone more playful")
    assert out.profile.voice_id == "old"


def test_find_urls():
    assert set(prj.find_urls("site: acme.io and https://x.com/a?b=1.")) == {"https://x.com/a?b=1", "https://acme.io"}
    assert prj.find_urls("email me at hi@acme.io") == []


def test_brand_text_lists_facts_and_questions():
    b = Brand(name="Acme", one_liner="Invoices in one click", product="p", proof_points=["12,000 users"])
    text = m.brand_text(b, ["Who is it for?"])
    assert "12,000 users" in text and "Who is it for?" in text and "No facts yet" not in text
    assert "No facts yet" in m.brand_text(Brand(name="A", product="p"))


# ---------------------------------------------------------------- guard


def test_clean_terms_drops_generic_and_own_brand():
    brand = Brand(name="Lumen", product="Coffee subscription in Berlin", own_handles=["@lumen"])
    terms = guard.clean_terms(["Acme Roasters", "App", "Berlin", "@lumen", "ai", "Joe's Café", "Acme Roasters"], brand)
    assert terms == ["Acme Roasters", "Joe's Café"]


def test_redact_removes_names_and_contacts():
    text = ("Hi, I'm Joe from Acme Roasters! Visit acmeroasters.com, call +1 415 555 0199, "
            "find us at 12 Baker Street, use code BEANS20, follow @acmeroasters.")
    out = guard.redact(text, guard.clean_terms(["Acme Roasters", "Joe"]))
    for bad in ("Acme Roasters", "acmeroasters.com", "555", "Baker", "BEANS20", "@acmeroasters", "Joe"):
        assert bad not in out, bad
    assert "[competitor]" in out and "[link]" in out and "[phone]" in out and "[promo code]" in out


def test_find_leaks_allows_own_brand_and_checks_hashtags():
    brand = Brand(name="Lumen", website="https://www.lumen.coffee", own_handles=["lumen"])
    leaks = guard.find_leaks({"caption": "Order at lumen.coffee or DM @lumen"}, ["Acme Roasters"], brand,
                             hashtags=["coffee", "AcmeRoasters"])
    assert [(lk.kind, lk.value) for lk in leaks] == [("competitor name", "#AcmeRoasters")]
    leaks = guard.find_leaks({"v": "Better than acme roasters, see acme.co"}, ["Acme Roasters"], brand)
    assert {lk.kind for lk in leaks} == {"competitor name", "link"}


def test_redact_deep_handles_nested_playbook():
    data = {"hook_bank": ["Why Acme Roasters wins"], "rules": [{"evidence": "@acmeroasters top video"}], "n": 3}
    out = guard.redact_deep(data, ["Acme Roasters"])
    assert out == {"hook_bank": ["Why [competitor] wins"], "rules": [{"evidence": "[handle] top video"}], "n": 3}


# ---------------------------------------------------------------- telegram bits


def test_project_keyboards_fit_callback_limit():
    items = [SimpleNamespace(id=100000 + i, name="N" * 80) for i in range(25)]
    for mk in [kb.projects(items, 100001), kb.brand(100000, can_remove=True), kb.brand_review(100000),
               kb.confirm_remove_project(100000), kb.home(0, False, False, brand_ready=False, project_id=100000, n_projects=3)]:
        for row in mk.inline_keyboard:
            for b in row:
                assert len(b.callback_data.encode()) <= 64


def test_menu_has_projects():
    assert m.menu_action(m.BTN_PROJECTS) == "projects"


def test_public_names_are_sorted_out_of_competitor_terms(monkeypatch):
    """Universities, countries and ordinary niche words seen in competitor videos are not competitor names;
    Claude sorts each word once, and only new words are asked about."""
    from middleman import llm
    from middleman.db import get_state
    from middleman.models import Post, PostAnalysis

    init_db()
    acc = pipeline.add_account("instagram", "ask_rival")
    with session() as s:
        for i, details in enumerate([["ASK Consulting", "Harvard", "Виза"], ["Кыргызстан", "ул. Алиева, 143"]]):
            post = Post(account_id=acc.id, platform="instagram", platform_post_id=f"p{i}")
            s.add(post)
            s.commit()
            s.refresh(post)
            s.add(PostAnalysis(post_id=post.id, vision={"identifying_details": details}))
        s.commit()

    # Not sorted yet (or sorting failed): every labeled term counts, as before.
    assert pipeline.sort_competitor_terms() == 0  # the test client refuses: nothing changes
    assert "Harvard" in pipeline.competitor_terms([acc.id])

    asked = []

    def fake_structured(*, content, output_model, **k):
        asked.append(content)
        public = {"harvard", "виза", "кыргызстан"}
        return output_model(verdicts=[{"term": t, "identifying": t.lower() not in public}
                                      for t in ["ASK Consulting", "Harvard", "Виза", "Кыргызстан", "ул. Алиева, 143"]])

    monkeypatch.setattr(llm, "structured", fake_structured)
    assert pipeline.sort_competitor_terms() == 5 and "@ask_rival" in asked[0]
    terms = pipeline.competitor_terms([acc.id])
    assert {"ASK Consulting", "ул. Алиева, 143", "ask_rival"} <= set(terms)
    assert not {"Harvard", "Виза", "Кыргызстан"} & set(terms)
    assert get_state(pipeline.TERM_VERDICTS)["harvard"] is False
    assert pipeline.sort_competitor_terms() == 0 and len(asked) == 1  # cached: nothing new to ask
