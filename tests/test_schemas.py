"""Model outputs that don't fit fall to safe values; may_pay comes only from intent."""

import pytest
from pydantic import ValidationError

from agent.schemas import NavDecision, ReplyReading, RunRequest, TaskBrief


def brief(intent):
    return TaskBrief(intent=intent, items=[{"search_term": "tea", "description": "tea", "quantity": 1}])


@pytest.mark.parametrize("intent,may_pay", [("purchase", True), ("price_check", False),
                                            ("unsupported", False), ("unclear", False)])
def test_may_pay_only_from_intent(intent, may_pay):
    assert RunRequest.from_brief(brief(intent), "http://x", "1", 40).may_pay is may_pay


def test_unknown_intent_is_rejected():
    with pytest.raises(ValidationError):
        TaskBrief.model_validate({"intent": "buy_maybe", "items": []})


def test_unknown_decision_is_rejected():
    with pytest.raises(ValidationError):
        ReplyReading.model_validate({"decision": "yes"})


def test_quantity_bounds():
    with pytest.raises(ValidationError):
        TaskBrief.model_validate({"intent": "purchase", "items": [{"search_term": "a", "description": "a", "quantity": 0}]})


def test_nav_actions_capped():
    with pytest.raises(ValidationError):
        NavDecision.model_validate({"status": "continue", "actions": [{"kind": "click", "ref": i} for i in range(5)]})
