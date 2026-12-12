"""Shelled prototype: planning the week's posting slots together, offline."""

from __future__ import annotations

from middleman.powerups.plan_board import TEAMMATE, Board


def test_confirm_saves_all_picks() -> None:
    b = Board()
    r = b.confirm({"mon-1900": "i1", "wed-1300": "i3"})
    assert r.ok and r.confirmed == {"mon-1900": "i1", "wed-1300": "i3"}
    assert b.slots["mon-1900"].taken_by == "you" and b.slots["wed-1300"].idea_id == "i3"
    assert b.version == 2


def test_changed_picks_change_the_plan() -> None:
    a, b = Board(), Board()
    a.confirm({"mon-1900": "i1"})
    b.confirm({"tue-1900": "i2", "thu-1900": "i5"})
    assert a.slots["mon-1900"].idea_id == "i1" and a.slots["tue-1900"].taken_by is None
    assert b.slots["tue-1900"].idea_id == "i2" and b.slots["mon-1900"].taken_by is None


def test_taken_slot_refuses_whole_confirm_keeps_draft_and_recovers() -> None:
    b = Board()
    draft = {"mon-1900": "i1", "thu-1900": "i2", "sun-1300": "i3"}
    b.take("thu-1900", TEAMMATE)  # someone takes Thursday before I confirm
    r = b.confirm(draft)
    assert not r.ok and r.kept_draft == draft
    assert [c["slot"] for c in r.conflicts] == ["thu-1900"] and r.conflicts[0]["taken_by"] == TEAMMATE
    assert b.slots["mon-1900"].taken_by is None  # nothing half-saved
    assert r.suggestions == {"thu-1900": "fri-1900"}  # nearest free Reel slot
    fixed = {**{k: v for k, v in draft.items() if k != "thu-1900"}, "fri-1900": "i2"}
    r2 = b.confirm(fixed)
    assert r2.ok and b.slots["fri-1900"].idea_id == "i2" and b.slots["thu-1900"].taken_by == TEAMMATE


def test_idea_already_planned_by_someone_else_conflicts() -> None:
    b = Board()
    r = b.confirm({"mon-1900": "i4"})  # the autopilot already planned i4 on Saturday
    assert not r.ok and r.conflicts[0]["reason"] == "idea already planned for Sat 19:00"


def test_an_idea_you_confirmed_cant_be_planned_twice() -> None:
    b = Board()
    assert b.confirm({"mon-1900": "i1"}).ok
    r = b.confirm({"tue-1900": "i1"})
    assert not r.ok and r.conflicts[0]["reason"] == "idea already planned for Mon 19:00"


def test_invalid_picks_are_refused_without_changes() -> None:
    b = Board()
    assert b.confirm({}).error == "pick at least one slot"
    assert b.confirm({"nope": "i1"}).error == "unknown slot or idea"
    assert b.confirm({"mon-1900": "i1", "tue-1900": "i1"}).error == "each idea can go in one slot"
    assert b.version == 1
