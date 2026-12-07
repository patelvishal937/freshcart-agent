"""Crash recovery: a process dies at a named point, a new process resumes. Never two orders, never two QRs.

Each crash is a real process death (os._exit in a child process), against the real shop in Chromium,
with the scripted model. The second run uses RESUME_RUNS=1 like the first.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent.journal import Journal
from agent.approval import ApprovalLedger
from agent.schemas import ApprovalRecord
from tests.conftest import orders

ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "order milk please"


class Runner:
    def __init__(self, shop_url, tmp_path):
        self.shop_url, self.tmp = shop_url, tmp_path
        self.journal_dir = tmp_path / "runs"
        self.events_file = tmp_path / "events.jsonl"
        self.runs = 0

    def run(self, readings, crash_point="", crash_mode="kill", resume=True):
        self.runs += 1
        spec = {"shop_url": self.shop_url, "journal_dir": str(self.journal_dir), "log_dir": str(self.tmp / "logs"),
                "events_file": str(self.events_file), "crash_point": crash_point, "crash_mode": crash_mode,
                "readings": readings, "resume": resume, "message": MESSAGE}
        path = self.tmp / f"spec{self.runs}.json"
        path.write_text(json.dumps(spec))
        with open(self.events_file, "a") as handle:
            handle.write(json.dumps({"type": "run", "value": self.runs}) + "\n")
        done = subprocess.run([sys.executable, str(ROOT / "tests" / "crash_child.py"), str(path)],
                              cwd=ROOT, capture_output=True, text=True, timeout=120)
        return done.returncode

    def events(self, kind, run=None):
        current, found = 0, []
        for line in self.events_file.read_text().splitlines():
            event = json.loads(line)
            if event["type"] == "run":
                current = event["value"]
            elif event["type"] == kind and (run is None or run == current):
                found.append(event["value"])
        return found

    def journal(self):
        files = list(self.journal_dir.glob("*.json"))
        return json.loads(files[0].read_text()) if files else None


@pytest.fixture
def runner(fresh_shop, tmp_path):
    return Runner(fresh_shop, tmp_path)


def test_crash_before_approval_resumes_with_new_sign_in(runner):
    assert runner.run(["approve"], crash_point="before_approval") == 137
    assert runner.journal()["status"] == "active"
    runner.run(["approve"])
    assert runner.events("approval") == [93] and runner.events("qr") == [93]
    assert len(runner.events("otp")) == 2  # the sign-in died with the old browser
    assert len(orders(runner.shop_url)) == 1 and runner.journal()["status"] == "done"


def test_crash_after_yes_before_pay_reuses_the_recent_yes(runner):
    assert runner.run(["approve"], crash_point="before_pay") == 137
    runner.run([])
    assert runner.events("approval") == [93]  # asked once, in the first run only
    assert runner.events("qr") == [93] and len(orders(runner.shop_url)) == 1
    assert any("picking up" in s for s in runner.events("say", run=2))


def test_crash_after_yes_with_an_old_yes_asks_again(runner):
    assert runner.run(["approve"], crash_point="before_pay") == 137
    path = next(runner.journal_dir.glob("*.json"))
    data = json.loads(path.read_text())
    for record in data["approvals"]:
        record["approved_at"] = time.time() - 700  # older than 10 minutes
    path.write_text(json.dumps(data))
    runner.run(["approve"])
    assert runner.events("approval") == [93, 93] and len(orders(runner.shop_url)) == 1


def test_crash_during_pay_click_never_pays_again(runner):
    assert runner.run(["approve"], crash_point="during_pay") == 137
    assert len(orders(runner.shop_url)) == 1  # the order was created, but the journal never heard back
    runner.run(["approve"])
    assert len(orders(runner.shop_url)) == 1 and runner.events("qr") == []
    assert runner.events("approval") == [93]
    assert any("can't tell whether the order went through" in s for s in runner.events("say", run=2))


def test_crash_after_order_before_qr_sends_the_qr_once_without_signing_in(runner):
    assert runner.run(["approve"], crash_point="before_qr") == 137
    runner.run([])
    assert runner.events("qr") == [93] and len(orders(runner.shop_url)) == 1
    assert len(runner.events("otp")) == 1  # the order page needs no sign-in


def test_crash_after_qr_does_nothing_twice(runner):
    assert runner.run(["approve"], crash_point="after_qr") == 137
    runner.run([])
    assert runner.events("qr") == [93] and len(orders(runner.shop_url)) == 1
    assert any("already placed" in s for s in runner.events("say", run=2))


def test_sigterm_marks_the_journal_done_so_nothing_resumes(runner):
    runner.run(["approve"], crash_point="before_pay", crash_mode="term")
    assert runner.journal()["status"] == "done"
    runner.run(["decline"])  # a new conversation: starts from scratch
    assert not any("picking up" in s for s in runner.events("say", run=2))
    assert runner.events("approval") == [93, 93] and orders(runner.shop_url) == []


def test_exception_marks_the_journal_done(runner):
    runner.run(["approve"], crash_point="before_pay", crash_mode="raise")
    assert runner.journal()["status"] == "done" and runner.journal()["outcome"] == "error"
    assert any("went wrong" in s for s in runner.events("say", run=1))


def test_resume_off_by_default_ignores_a_leftover_journal(runner):
    assert runner.run(["approve"], crash_point="before_pay") == 137
    runner.run(["decline"], resume=False)
    assert not any("picking up" in s for s in runner.events("say", run=2))
    assert orders(runner.shop_url) == []


# ── journal units ──


def test_disabled_journal_writes_nothing(tmp_path):
    journal, previous = Journal.open(False, tmp_path / "runs", "http://s", "1", "hi")
    journal.save(phase="x")
    journal.finish("paid")
    assert previous is None and not (tmp_path / "runs").exists()


def test_done_or_stale_journals_are_not_resumed(tmp_path):
    folder = tmp_path / "runs"
    journal, _ = Journal.open(True, folder, "http://s", "1", "hi")
    journal.finish("paid")
    assert Journal.open(True, folder, "http://s", "1", "hi")[1] is None
    stale, _ = Journal.open(True, folder, "http://s", "1", "other")
    stale.save(brief={"x": 1})
    later = lambda: time.time() + 16 * 60  # noqa: E731
    assert Journal.open(True, folder, "http://s", "1", "other", now=later)[1] is None


def test_journal_never_contains_otp_fields(runner):
    assert runner.run(["approve"], crash_point="before_qr") == 137
    text = json.dumps(runner.journal())
    assert "otp" not in text.lower().replace("otps", "")


def test_restored_ledger_drops_only_old_yes():
    now = time.time()
    records = [ApprovalRecord(amount_inr=93, status="approved", approved_at=now - 60),
               ApprovalRecord(amount_inr=103, status="approved", approved_at=now - 700),
               ApprovalRecord(amount_inr=120, status="declined")]
    ledger = ApprovalLedger.restored(records, 0, now=lambda: now)
    assert ledger.status(93) == "approved" and ledger.status(103) is None and ledger.status(120) == "declined"
