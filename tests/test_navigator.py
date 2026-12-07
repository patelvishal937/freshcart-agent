"""Navigator fallbacks (screenshot when stuck, CAPTCHA pause) and the price-check delivery line. No browser."""

from dataclasses import replace

import pytest

from agent import log
from agent.config import load_settings
from agent.llm import FakeModel
from agent.main import _delivery_line, _run
from agent.navigator import Navigator
from agent.schemas import ItemRequest, NavDecision, PageSnapshot
from tests.conftest import orders
from tests.helpers import ShopChat, scripted_model

ITEMS = [ItemRequest(search_term="tea", description="tea", quantity=1)]


class FakeBrowser:
    def __init__(self):
        self.values, self.screenshots, self.actions, self.visited = {}, 0, [], []
        self.profile = type("Profile", (), {"checkout_path": "/checkout"})()

    def goto(self, path):
        self.visited.append(path)

    def at_checkout(self):
        return False

    def snapshot(self):
        return PageSnapshot(url="http://shop/", title="Shop", text="Some page ₹25 delivery", elements=[])

    def screenshot(self):
        self.screenshots += 1
        return b"\xff\xd8jpeg"

    def run_actions(self, actions):
        self.actions += actions
        return ["clicked"]


class AskChat:
    def __init__(self, replies):
        self.replies, self.asked = list(replies), []

    def ask(self, question):
        self.asked.append(question)
        return self.replies.pop(0) if self.replies else None


def nav(decisions, headed=False, replies=()):
    model = FakeModel({"navigate": [NavDecision(**d) for d in decisions]})
    browser, chat = FakeBrowser(), AskChat(replies)
    return Navigator(model, browser, chat, "1", max_steps=6, headed=headed), model, browser, chat


STUCK = {"status": "stuck", "note": "can't find the button"}
CONTINUE = {"status": "continue", "actions": [{"kind": "click", "ref": 1}]}
DONE = {"status": "goal_reached", "cart_seen": []}
CAPTCHA = {"status": "captcha", "note": "human check"}


def test_stuck_retries_once_with_a_screenshot():
    navigator, model, browser, _ = nav([STUCK, CONTINUE, DONE])
    outcome = navigator.run("FILL_CART", ITEMS)
    assert outcome.status == "reached" and browser.screenshots == 1
    assert model.images == [("navigate", 1)]
    assert "screenshot of the current page" in model.prompts[1][1]


def test_still_stuck_after_screenshot_stops():
    navigator, model, browser, _ = nav([STUCK, STUCK])
    assert navigator.run("FILL_CART", ITEMS).status == "stuck" and browser.screenshots == 1


def test_only_one_screenshot_per_goal():
    navigator, model, browser, _ = nav([STUCK, CONTINUE, STUCK])
    assert navigator.run("FILL_CART", ITEMS).status == "stuck" and browser.screenshots == 1


def test_captcha_in_headless_run_stops_without_asking():
    navigator, _, browser, chat = nav([CAPTCHA])
    assert navigator.run("FILL_CART", ITEMS).status == "captcha"
    assert chat.asked == [] and browser.actions == []


def test_captcha_in_visible_browser_waits_for_the_user_then_continues():
    navigator, _, browser, chat = nav([CAPTCHA, DONE], headed=True, replies=["done"])
    assert navigator.run("FILL_CART", ITEMS).status == "reached"
    assert len(chat.asked) == 1 and "solve it in the browser window" in chat.asked[0]
    assert browser.actions == []  # the agent never clicks anything on a CAPTCHA


def test_captcha_no_answer_stops():
    navigator, _, _, chat = nav([CAPTCHA], headed=True, replies=[None])
    assert navigator.run("FILL_CART", ITEMS).status == "captcha"


def test_captcha_asks_at_most_twice():
    navigator, _, _, chat = nav([CAPTCHA, CAPTCHA, CAPTCHA], headed=True, replies=["ok", "ok", "ok"])
    assert navigator.run("FILL_CART", ITEMS).status == "captcha" and len(chat.asked) == 2


# ── delivery line ──


def test_delivery_note_shown_only_if_the_shop_showed_it():
    seen = ["Free delivery on orders over ₹199, else ₹25"]
    assert "₹199" in _delivery_line("Free delivery over ₹199, else ₹25", seen)
    fallback = _delivery_line("Delivery ₹30 under ₹250", seen)  # numbers not on any page: never repeated
    assert "₹30" not in fallback and "at checkout" in fallback
    assert "at checkout" in _delivery_line(None, seen)


@pytest.fixture
def settings(tmp_path):
    log.setup(None)
    return replace(load_settings(), headed=False, slow_mo_ms=0, rate_file=tmp_path / "r.json")


def test_price_check_keeps_item_price_and_says_where_delivery_shows(fresh_shop, settings):
    chat = ShopChat(fresh_shop, [])
    _run("price of milk", chat, fresh_shop, settings, scripted_model("price_check"))
    assert "₹68" in chat.said[-1] and "at checkout" in chat.said[-1]
    assert chat.otps == 0 and orders(fresh_shop) == []


NEED_OTP = {"status": "need_otp", "actions": [{"kind": "fill", "ref": 1, "text": "{OTP}"}]}


def test_code_with_no_live_otp_reopens_sign_in_instead_of_looping():
    """A rejected or wiped code: the code page has no resend link, so code reopens checkout (-> sign-in)."""
    navigator, model, browser, chat = nav([NEED_OTP, DONE])
    navigator.run("FILL_CART", ITEMS)
    assert browser.visited == ["/checkout"]
    assert "reopened sign-in" in model.prompts[1][1]


def test_sign_in_that_keeps_failing_stops_early():
    navigator, model, browser, _ = nav([NEED_OTP] * 6)
    outcome = navigator.run("FILL_CART", ITEMS)
    assert outcome.status == "stuck" and "kept failing" in outcome.detail
    assert len(model.prompts) == 3 and browser.visited == ["/checkout", "/checkout"]
