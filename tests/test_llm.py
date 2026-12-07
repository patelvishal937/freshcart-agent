"""The model client: pacing, retries on 429, budget, schema checks and key hygiene. No network."""

import logging
from dataclasses import replace

import pytest
from google.genai import errors

from agent import log
from agent.config import load_settings
from agent.llm import BadOutput, BudgetExceeded, GeminiModel, Pacer, RateLimited, _retry_delay
from agent.schemas import ReplyReading

FAKE_KEY = "AIzaFAKEKEYFORTESTS123456"


class FakeResponse:
    def __init__(self, text):
        self.text = text


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.sent = 0

    def generate_content(self, **kwargs):
        self.sent += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResponse(outcome)


class FakeClient:
    def __init__(self, outcomes):
        self.models = FakeModels(outcomes)


def make_model(tmp_path, outcomes, **overrides):
    settings = replace(load_settings(), api_key=FAKE_KEY, rate_file=tmp_path / "rate.json", rpm=600, **overrides)
    sleeps = []
    model = GeminiModel(settings, sleep=sleeps.append)
    model._client = FakeClient(outcomes)
    return model, sleeps


def rate_error(details):
    return errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": details}})


def test_valid_output_is_parsed(tmp_path):
    model, _ = make_model(tmp_path, ['{"decision": "approve"}'])
    assert model.ask("reply", "sys", "p", ReplyReading).decision == "approve"
    assert model.calls == 1


def test_429_waits_for_server_retry_delay_then_succeeds(tmp_path):
    error = rate_error([{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "13s"}])
    model, sleeps = make_model(tmp_path, [error, '{"decision": "decline"}'])
    assert model.ask("reply", "sys", "p", ReplyReading).decision == "decline"
    assert 13.0 in sleeps
    assert model.calls == 1  # a retry after 429 is not a second logical call


def test_daily_quota_is_reported_as_rate_limit_not_retried(tmp_path):
    error = rate_error([{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}])
    model, _ = make_model(tmp_path, [error])
    with pytest.raises(RateLimited, match="daily"):
        model.ask("reply", "sys", "p", ReplyReading)


def test_repeated_429_gives_up_with_rate_limited(tmp_path):
    model, _ = make_model(tmp_path, [rate_error([])] * GeminiModel.MAX_TRIES)
    with pytest.raises(RateLimited):
        model.ask("reply", "sys", "p", ReplyReading)


def test_bad_output_retried_once_then_raises(tmp_path):
    model, _ = make_model(tmp_path, ['{"decision": "maybe"}', "not json"])
    with pytest.raises(BadOutput):
        model.ask("reply", "sys", "p", ReplyReading)
    assert model.calls == 2


def test_bad_output_fixed_on_retry(tmp_path):
    model, _ = make_model(tmp_path, ['{"decision": "maybe"}', '{"decision": "unclear"}'])
    assert model.ask("reply", "sys", "p", ReplyReading).decision == "unclear"


def test_budget_is_enforced(tmp_path):
    model, _ = make_model(tmp_path, ['{"decision": "approve"}'] * 3, max_model_calls=2)
    model.ask("reply", "s", "p", ReplyReading)
    model.ask("reply", "s", "p", ReplyReading)
    with pytest.raises(BudgetExceeded):
        model.ask("reply", "s", "p", ReplyReading)


def test_pacer_spaces_calls(tmp_path):
    clock = [1000.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    pacer = Pacer(rpm=10, path=tmp_path / "r.json", sleep=sleep, now=lambda: clock[0])
    pacer.wait_turn()
    clock[0] += 1.0
    pacer.wait_turn()
    assert sleeps == [pytest.approx(5.0)]  # 6 s gap, 1 s already passed


def test_retry_delay_parsing():
    assert _retry_delay('{"retryDelay": "21s"}') == 21.0
    assert _retry_delay("nothing here") is None


def test_api_key_never_logged(tmp_path, caplog):
    log.setup(None)
    make_model(tmp_path, [])
    captured = []
    handler = logging.Handler()
    handler.emit = lambda record: captured.append(record.getMessage())
    handler.addFilter(log._Redact())
    logging.getLogger("agent").addHandler(handler)
    try:
        log.step("TEST", f"oops key={FAKE_KEY}")
    finally:
        logging.getLogger("agent").removeHandler(handler)
    assert captured and FAKE_KEY not in captured[0]
