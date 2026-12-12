"""Background work for the iMessage assistant: one paid job at a time (scripts, videos, analyses), in order.

Each job knows which chat asked for it, so its result (a script to read, a finished video) is texted back there.
The queue lives in memory: a restart drops waiting jobs (whatever the pipeline already saved, such as a draft or
finished scenes, stays).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from middleman import costs
from middleman.config import get_settings
from middleman.imessage import outbox

log = logging.getLogger(__name__)

TYPING_EVERY_S = 60  # the typing bubble clears by itself after ~85 s


class GuestLimit(RuntimeError):
    """A guest's free allowance (or all guests' daily cap) would be passed."""


@dataclass
class Chat:
    """Who asked, and where the results go."""

    key: str
    linq_chat_id: str | None
    project_id: int | None
    owner: bool
    turn: int = 0
    message_id: str | None = None  # the text being answered (for an emoji reaction)
    service: str | None = None  # iMessage, RCS or SMS


@dataclass
class Job:
    id: int
    chat: Chat
    title: str
    work: Callable[[Callable[[str], None]], Any]
    on_done: Callable[[Any], None]
    on_fail: Callable[[Exception], str | None] | None = None  # returns the text to send, or None for the default
    status: str = "queued"  # queued | running
    step: str = ""
    started: float | None = None
    cancel: bool = False
    created: float = field(default_factory=time.time)


class Queue:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: list[Job] = []
        self._next = 1
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="imessage-job")

    def submit(self, chat: Chat, title: str, work: Callable[[Callable[[str], None]], Any],
               on_done: Callable[[Any], None], on_fail: Callable[[Exception], str | None] | None = None) -> int:
        """Queue a job; returns its place in line (1 = starts now)."""
        with self._lock:
            job = Job(self._next, chat, title, work, on_done, on_fail)
            self._next += 1
            self._jobs.append(job)
            place = len(self._jobs)
        self._pool.submit(self._run, job)
        return place

    def for_chat(self, key: str) -> list[tuple[int, Job]]:
        """This chat's jobs with their place in line."""
        with self._lock:
            return [(i, j) for i, j in enumerate(self._jobs, 1) if j.chat.key == key]

    def busy(self) -> bool:
        with self._lock:
            return bool(self._jobs)

    def stop(self, key: str) -> int:
        """Cancel this chat's jobs: waiting ones never start, the running one stops at its next step."""
        n = 0
        with self._lock:
            for j in self._jobs:
                if j.chat.key == key and not j.cancel:
                    j.cancel = True
                    n += 1
        return n

    def _run(self, job: Job) -> None:
        if job.cancel:
            self._remove(job)
            outbox.text(job.chat.linq_chat_id, f"Stopped before it started: {job.title}.")
            return
        job.status, job.started = "running", time.time()
        since = costs.utcnow()
        done = threading.Event()
        threading.Thread(target=self._keep_typing, args=(job, done), daemon=True).start()

        def notify(msg: str) -> None:
            if job.cancel:
                from middleman.pipeline import Cancelled

                raise Cancelled()
            job.step = msg

        try:
            with costs.job_scope(job.chat.project_id):
                result = job.work(notify)
        except Exception as e:  # noqa: BLE001
            done.set()
            spent = self._spent(job, since)
            msg = job.on_fail(e) if job.on_fail else None
            outbox.text(job.chat.linq_chat_id, msg or self._failure_text(job, e, spent))
        else:
            done.set()
            try:
                job.on_done(result)
            except Exception as e:  # noqa: BLE001
                log.error("sending the result of job %s failed (%s)", job.id, type(e).__name__)
                outbox.text(job.chat.linq_chat_id, f"Finished {job.title}, but sending the result failed. "
                                                   "Ask me to show it again.")
        finally:
            done.set()
            outbox.typing(job.chat.linq_chat_id, False)
            self._remove(job)

    @staticmethod
    def _spent(job: Job, since: Any) -> float:
        if job.chat.project_id is None:
            return 0.0
        return costs.spent_by_projects([job.chat.project_id], since=since)

    @staticmethod
    def _failure_text(job: Job, e: Exception, spent: float) -> str:
        from middleman.pipeline import Cancelled

        if job.cancel or isinstance(e, Cancelled):
            return f"Stopped: {job.title}. Spent ${spent:.2f}."
        if isinstance(e, costs.BudgetExceeded):
            return f"Stopped by today's budget: {e}"
        if isinstance(e, GuestLimit):
            return str(e)
        log.error("job %s (%s) failed: %s", job.id, job.title, type(e).__name__)
        return (f"Sorry, {job.title} failed ({type(e).__name__}). Spent ${spent:.2f}; "
                "anything already made is saved and isn't paid for again if you try once more.")

    def _keep_typing(self, job: Job, done: threading.Event) -> None:
        """Keep the typing bubble up, and on long jobs text a "Still cooking: <step>" note now and then (after
        imessage.cooking_every_s, then twice as long each time, so a stuck job doesn't keep buzzing their phone)."""
        gap = get_settings().imessage.cooking_every_s
        tick = min(TYPING_EVERY_S, gap) if gap > 0 else TYPING_EVERY_S
        waited, next_note = 0.0, gap
        while not done.is_set():
            if gap > 0 and waited >= next_note and not job.cancel:
                outbox.text(job.chat.linq_chat_id, outbox.still_cooking(job.title, job.step))
                gap *= 2
                next_note = waited + gap
            outbox.typing(job.chat.linq_chat_id, True)
            if done.wait(tick):
                return
            waited += tick

    def _remove(self, job: Job) -> None:
        with self._lock:
            if job in self._jobs:
                self._jobs.remove(job)


QUEUE = Queue()
