"""A project's real photos (the team, real results, the product, the place), sent in Telegram.

Carousels use them instead of AI pictures where they fit: on competitors' carousels, real faces and real proof
(acceptance letters, students and their results, the founder) got the comments, and the best app carousels end
on the real app screen (private/carousel-design-study.md). Each photo keeps the caption it was sent with, which
says what it shows; only described photos are offered to the writer, so a photo is never used for something it
isn't. Files live in data/projects/<id>/photos; the list is app state.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from PIL import Image

from middleman.config import data_dir
from middleman.db import get_state, set_state

MAX_PHOTOS = 40
NOTE_MAX = 200


def _key(project_id: int) -> str:
    return f"photos:{project_id}"


def folder(project_id: int) -> Path:
    d = data_dir() / "projects" / str(project_id) / "photos"
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_photos(project_id: int) -> list[dict[str, Any]]:
    """[{n, file, note, album}] in the order they were sent; files that are gone are skipped."""
    d = folder(project_id)
    return [p for p in get_state(_key(project_id)) or [] if (d / p["file"]).exists()]


def path(project_id: int, n: int) -> Path | None:
    p = next((x for x in list_photos(project_id) if x["n"] == n), None)
    return folder(project_id) / p["file"] if p else None


def described(project_id: int) -> list[dict[str, Any]]:
    """The photos the carousel writer may use: number and what it shows."""
    return [{"n": p["n"], "shows": p["note"]} for p in list_photos(project_id) if p["note"]]


def add(project_id: int, data: bytes, note: str = "", *, album: str | None = None) -> dict[str, Any]:
    """Save one photo. A photo of an album without its own caption takes the album's caption (Telegram puts the
    caption on one photo of an album only), now or when the captioned photo arrives."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
    except Exception as e:  # noqa: BLE001
        raise ValueError("That file isn't a picture I can read. Send a JPG, PNG or WebP photo.") from e
    items = list_photos(project_id)
    if len(items) >= MAX_PHOTOS:
        raise ValueError(f"There are already {MAX_PHOTOS} photos. Remove them all and send the best ones again.")
    note = " ".join((note or "").split())[:NOTE_MAX]
    if not note and album:
        note = next((p["note"] for p in items if p.get("album") == album and p["note"]), "")
    n = max((p["n"] for p in items), default=0) + 1
    with Image.open(io.BytesIO(data)) as im:
        im.convert("RGB").save(folder(project_id) / f"{n:03d}.jpg", "JPEG", quality=92)
    item = {"n": n, "file": f"{n:03d}.jpg", "note": note, "album": album}
    if note and album:
        for p in items:
            if p.get("album") == album and not p["note"]:
                p["note"] = note
    set_state(_key(project_id), items + [item])
    return item


def clear(project_id: int) -> int:
    items = list_photos(project_id)
    for p in items:
        (folder(project_id) / p["file"]).unlink(missing_ok=True)
    set_state(_key(project_id), [])
    return len(items)


def describe_last(project_id: int, note: str) -> dict[str, Any] | None:
    """A description typed after sending photos: it goes to the newest photo without one (and the rest of its
    album). None when every photo already has one."""
    items = list_photos(project_id)
    target = next((p for p in reversed(items) if not p["note"]), None)
    note = " ".join(note.split())[:NOTE_MAX]
    if target is None or not note:
        return None
    for p in items:
        if p is target or (target.get("album") and p.get("album") == target["album"] and not p["note"]):
            p["note"] = note
    set_state(_key(project_id), items)
    return target
