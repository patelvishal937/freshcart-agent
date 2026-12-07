"""Run journal for crash recovery. Opt-in: only with RESUME_RUNS=1; otherwise nothing is written or read.

A journal is the run's progress, saved atomically after every navigation goal and every payment step:
the brief, the current items and cart version, every approval (with the time of each yes), pay attempts,
`pay_in_flight` (set just before Pay is clicked, cleared when the shop answers), the order URL and
whether the QR was sent. It never holds OTPs, cookies or the API key.

Every exit marks it done (normal end, exception, SIGTERM/SIGINT), so only a process that died without
running any code (SIGKILL, power loss, OOM) leaves an active journal behind, and only a run with
RESUME_RUNS=1, for the same shop, phone and message, within RESUME_WINDOW_SECONDS, picks it up.

In production the planner's task id would be the key instead of a hash of the message.
"""

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Callable

from agent import log

RESUME_WINDOW_SECONDS = 15 * 60

# Tests only: called at named points so a test can kill the process there (os._exit), like a real crash.
CRASH_HOOK: Callable[[str], None] | None = None


def checkpoint(name: str) -> None:
    if CRASH_HOOK is not None:
        CRASH_HOOK(name)


class Journal:
    def __init__(self, path: Path | None, data: dict | None = None):
        self.path = path
        self.data: dict = data or {}
        self.finished = False

    @property
    def enabled(self) -> bool:
        return self.path is not None

    @staticmethod
    def key(shop_url: str, phone: str, message: str) -> str:
        return hashlib.sha256(f"{shop_url}|{phone}|{message.strip()}".encode()).hexdigest()[:24]

    @classmethod
    def disabled(cls) -> "Journal":
        return cls(None)

    @classmethod
    def open(cls, enabled: bool, folder: Path, shop_url: str, phone: str, message: str,
             now: Callable[[], float] = time.time) -> tuple["Journal", dict | None]:
        """Returns (journal, previous progress to resume or None)."""
        if not enabled:
            return cls.disabled(), None
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{cls.key(shop_url, phone, message)}.json"
        previous = None
        if path.exists():
            try:
                data = json.loads(path.read_text())
                age = now() - float(data.get("updated_at", 0))
                if data.get("status") == "active" and age < RESUME_WINDOW_SECONDS:
                    previous = data
                    log.step("RESUME", f"found an unfinished run from {age:.0f}s ago (phase={data.get('phase')})")
            except (ValueError, OSError):
                log.step("RESUME", "journal unreadable, starting fresh")
        journal = cls(path, dict(previous) if previous else {"status": "active", "created_at": now()})
        if previous:
            journal.data["resumes"] = int(previous.get("resumes", 0)) + 1
        journal.save()
        return journal, previous

    def save(self, **fields) -> None:
        self.data.update(fields)
        if not self.enabled or self.finished:
            return
        self.data["updated_at"] = time.time()
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.data, default=str))
        os.replace(temporary, self.path)  # atomic: a crash leaves the old or the new file, never half of one

    def finish(self, outcome: str) -> None:
        if self.finished:
            return
        self.save(status="done", outcome=outcome)
        self.finished = True
