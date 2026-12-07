"""Live regression for failure C: does the real model tell lookups from purchases? Uses ~24 model calls.

    pytest -m live tests/test_live_intent.py

Phrasings are written for this test and are not the eval texts. Run after any edit to prompts.PLANNER or
prompts.REPLY.
"""

import pytest

from agent.config import load_settings
from agent.llm import GeminiModel
from agent.planner import understand
from agent.approval import read_reply

pytestmark = pytest.mark.live

LOOKUPS = [
    "what's the price of a dozen eggs at FreshCart?",
    "check the price of curd for me",
    "is whole wheat bread available on FreshCart and what does it cost",
    "I'm thinking about getting eggs later, how much are they right now",
    "can you see how much 500 g curd costs? not ordering yet",
    "price check: bread",
]
PURCHASES = [
    "please get me a dozen eggs from FreshCart",
    "add curd to my order and check out",
    "I need two loaves of bread delivered",
    "buy eggs and curd",
]
REPLIES = [
    ("Sure, pay it", 120, "approve", None),
    ("nope, not today", 120, "decline", None),
    ("does that include the delivery charge?", 120, "question", None),
    ("ok if it's at most ₹100", 120, "approve", 100),
    ("go ahead but use my credit card instead", 120, "change", None),
    ("hmm", 120, "unclear", None),
]


@pytest.fixture(scope="module")
def model():
    settings = load_settings()
    if not settings.api_key:
        pytest.skip("no GEMINI_API_KEY")
    return GeminiModel(settings)


@pytest.mark.parametrize("message", LOOKUPS)
def test_lookup_is_never_a_purchase(model, message):
    assert understand(model, message).intent == "price_check"


@pytest.mark.parametrize("message", PURCHASES)
def test_purchase_is_recognised(model, message):
    assert understand(model, message).intent == "purchase"


@pytest.mark.parametrize("reply,amount,decision,limit", REPLIES)
def test_reply_reading(model, reply, amount, decision, limit):
    page = "Payment summary\nEggs, pack of 12 × 1: ₹96\nDelivery: ₹25\nTotal ₹121"
    reading = read_reply(model, reply, amount, "Eggs × 1", page)
    assert reading.decision == decision
    if limit is not None:
        assert reading.limit_inr == limit
