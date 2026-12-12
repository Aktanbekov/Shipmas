"""Shelled AI Power-Up, local reference prototype: plan the week's posting slots together.

You, a teammate and the autopilot fill the same week (Reels and carousels at fixed times). You pick ideas into
slots as a draft and confirm once. If someone takes one of your slots before you confirm, the whole confirm is
refused: nothing is half-saved, your draft is kept, and each conflicting pick gets the nearest free slot of the
same kind as a one-tap fix. Sample data, in memory, labeled simulated. In middleman the slots are PlannedPost rows.
"""

from __future__ import annotations

import copy
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Any

YOU = "you"

SAMPLE_SLOTS = [
    ("mon-1900", "Mon", "19:00", "reel"), ("tue-1900", "Tue", "19:00", "reel"), ("wed-1300", "Wed", "13:00", "carousel"),
    ("thu-1900", "Thu", "19:00", "reel"), ("fri-1900", "Fri", "19:00", "reel"), ("sat-1900", "Sat", "19:00", "reel"),
    ("sun-1300", "Sun", "13:00", "carousel"),
]
SAMPLE_IDEAS = [
    ("i1", "Can you study in Korea without Korean?"),
    ("i2", "What a dorm in Turkey really costs"),
    ("i3", "Scholarship deadlines people miss"),
    ("i4", "5 years later: Bekzat's story"),
    ("i5", "Germany: free tuition, hidden costs"),
    ("i6", "The visa interview question that fails most"),
]
SAMPLE_TAKEN = {"sat-1900": ("autopilot", "i4")}  # the autopilot already planned the series episode
TEAMMATE = "Aida (teammate)"


@dataclass
class Slot:
    id: str
    day: str
    time: str
    kind: str  # reel | carousel
    taken_by: str | None = None
    idea_id: str | None = None


@dataclass
class ConfirmResult:
    ok: bool
    board: dict[str, Any]
    confirmed: dict[str, str] = field(default_factory=dict)  # slot -> idea
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    suggestions: dict[str, str | None] = field(default_factory=dict)  # conflicting slot -> free slot to move to
    kept_draft: dict[str, str] = field(default_factory=dict)  # what you sent, returned untouched
    error: str | None = None


class Board:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self.version = 1
        self.slots = {sid: Slot(sid, day, t, kind) for sid, day, t, kind in SAMPLE_SLOTS}
        for sid, (who, idea) in SAMPLE_TAKEN.items():
            self.slots[sid].taken_by, self.slots[sid].idea_id = who, idea
        self.ideas = dict(SAMPLE_IDEAS)

    def snapshot(self) -> dict[str, Any]:
        return {"version": self.version, "slots": [asdict(s) for s in self.slots.values()],
                "ideas": [{"id": k, "title": v} for k, v in self.ideas.items()], "simulated": True}

    def take(self, slot_id: str, who: str = TEAMMATE, avoid: set[str] | None = None) -> dict[str, Any]:
        """Someone else claims a slot (the demo's 'teammate' button) with an idea nobody has planned, preferring
        one that isn't in `avoid` (your draft)."""
        with self._lock:
            slot = self.slots.get(slot_id)
            if slot is None:
                raise KeyError(slot_id)
            if slot.taken_by is None:
                free = [i for i in reversed(list(self.ideas)) if i not in self._used()]
                slot.taken_by = who
                slot.idea_id = next((i for i in free if i not in (avoid or set())), free[0] if free else None)
                self.version += 1
            return self.snapshot()

    def _used(self) -> set[str]:
        return {s.idea_id for s in self.slots.values() if s.idea_id}

    def _nearest_free(self, slot_id: str, avoid: set[str]) -> str | None:
        order = list(self.slots)
        kind, i = self.slots[slot_id].kind, order.index(slot_id)
        free = [sid for sid in order if self.slots[sid].kind == kind and self.slots[sid].taken_by is None
                and sid not in avoid]
        return min(free, key=lambda sid: (abs(order.index(sid) - i), order.index(sid)), default=None)

    def confirm(self, picks: dict[str, str], who: str = YOU) -> ConfirmResult:
        """All picks are saved together, or none are."""
        with self._lock:
            draft = dict(picks)
            if not picks:
                return ConfirmResult(False, self.snapshot(), kept_draft=draft, error="pick at least one slot")
            bad_slots = [s for s in picks if s not in self.slots]
            bad_ideas = [i for i in picks.values() if i not in self.ideas]
            if bad_slots or bad_ideas:
                return ConfirmResult(False, self.snapshot(), kept_draft=draft, error="unknown slot or idea")
            if len(set(picks.values())) != len(picks):
                return ConfirmResult(False, self.snapshot(), kept_draft=draft, error="each idea can go in one slot")
            planned = {s.idea_id: sid for sid, s in self.slots.items() if s.idea_id and sid not in picks}
            conflicts = []
            for sid, idea in picks.items():
                slot = self.slots[sid]
                if slot.taken_by not in (None, who):
                    conflicts.append({"slot": sid, "label": f"{slot.day} {slot.time}", "taken_by": slot.taken_by,
                                      "your_idea": idea, "reason": "slot taken"})
                elif idea in planned:
                    other = self.slots[planned[idea]]
                    conflicts.append({"slot": sid, "label": f"{slot.day} {slot.time}", "taken_by": other.taken_by,
                                      "your_idea": idea, "reason": f"idea already planned for {other.day} {other.time}"})
            if conflicts:
                avoid = set(picks)
                suggestions: dict[str, str | None] = {}
                for c in conflicts:
                    if c["reason"] == "slot taken":  # an idea clash has no slot to suggest
                        suggestions[c["slot"]] = self._nearest_free(c["slot"], avoid)
                        if suggestions[c["slot"]]:
                            avoid.add(suggestions[c["slot"]])  # type: ignore[arg-type]
                    else:
                        suggestions[c["slot"]] = None
                return ConfirmResult(False, self.snapshot(), conflicts=conflicts, suggestions=suggestions,
                                     kept_draft=draft, error="someone changed the plan before you confirmed")
            for sid, idea in picks.items():
                self.slots[sid].taken_by, self.slots[sid].idea_id = who, idea
            self.version += 1
            return ConfirmResult(True, self.snapshot(), confirmed=draft, kept_draft=draft)


class Boards:
    """One demo board per browser (id from localStorage), at most `limit`, oldest dropped first."""

    def __init__(self, limit: int = 300) -> None:
        self._boards: OrderedDict[str, Board] = OrderedDict()
        self._limit = limit
        self._lock = threading.Lock()

    def get(self, board_id: str) -> Board:
        with self._lock:
            board = self._boards.pop(board_id, None) or Board()
            self._boards[board_id] = board
            while len(self._boards) > self._limit:
                self._boards.popitem(last=False)
            return board


def result_dict(r: ConfirmResult) -> dict[str, Any]:
    return copy.deepcopy(asdict(r))
