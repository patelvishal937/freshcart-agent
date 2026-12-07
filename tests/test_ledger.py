import pytest

from agent.approval import ApprovalLedger, within_limit
from agent.schemas import ReplyReading


def test_new_amount_may_be_asked():
    ledger = ApprovalLedger()
    assert ledger.may_ask(93) and ledger.status(93) is None


@pytest.mark.parametrize("status", ["approved", "declined", "no_answer", "condition_failed"])
def test_final_answer_is_never_asked_again(status):
    ledger = ApprovalLedger()
    ledger.asked(93)
    ledger.record(93, status)
    assert not ledger.may_ask(93)
    with pytest.raises(RuntimeError):
        ledger.asked(93)
    assert ledger.may_ask(103)  # a different total is always asked


def test_unclear_allows_exactly_one_more_ask():
    ledger = ApprovalLedger()
    ledger.asked(93)
    ledger.record(93, "unclear")
    assert ledger.may_ask(93)
    ledger.asked(93)
    ledger.record(93, "unclear")
    assert not ledger.may_ask(93)


@pytest.mark.parametrize("amount,limit,inclusive,ok", [
    (93, 90, False, False), (89, 90, False, True), (90, 90, False, False),
    (90, 90, True, True), (91, 90, True, False), (93, None, True, True),
])
def test_within_limit(amount, limit, inclusive, ok):
    assert within_limit(amount, ReplyReading(decision="approve", limit_inr=limit, limit_inclusive=inclusive)) is ok
