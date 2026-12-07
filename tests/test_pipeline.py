"""The whole run (planner -> navigator -> payment) against the real shop in Chromium, with a scripted stand-in
for the model. It checks the wiring, OTP handling and the cart check without spending free-tier calls.

The stand-in reads the same snapshot text the real model gets and answers by label; it is test code only.
"""

import re
from dataclasses import replace

import pytest

from agent import log
from agent.config import load_settings
from agent.llm import FakeModel
from agent.main import _run, cart_problem
from agent.schemas import CartLineSeen, ItemRequest, NavDecision, ReplyReading, TaskBrief
from shop.mock_client import latest_otp
from tests.conftest import PHONE, chaos, orders


def controls(prompt):
    return [(int(r), role, label, ctx or "") for r, role, label, ctx in
            re.findall(r'^\[(\d+)\] (\w+) "([^"]*)"(?:  \(in: (.*)\))?$', prompt, re.M)]


def ref(prompt, label, context="", role=None):
    return next(r for r, rl, lab, ctx in controls(prompt)
                if lab.startswith(label) and context in ctx and (role is None or rl == role))


def scripted_navigator(product="Milk", double_add=False):
    added = {"n": 0}

    def answer(prompt):
        goal = re.search(r"^Goal: (\w+)", prompt, re.M).group(1)
        url = re.search(r"^URL: (.*)$", prompt, re.M).group(1)
        text = prompt.split("Visible text:", 1)[1].split("\nControls:", 1)[0]
        if "/login" in url:
            return NavDecision(status="continue", actions=[{"kind": "fill", "ref": ref(prompt, "Mobile"), "text": "{PHONE}"},
                                                          {"kind": "click", "ref": ref(prompt, "Send OTP")}])
        if "/verify" in url:
            return NavDecision(status="need_otp", actions=[{"kind": "fill", "ref": ref(prompt, "OTP"), "text": "{OTP}"},
                                                          {"kind": "click", "ref": ref(prompt, "Verify")}])
        if "/cart" in url:
            if goal == "REACH_CHECKOUT":
                return NavDecision(status="continue", actions=[{"kind": "click", "ref": ref(prompt, "Checkout")}])
            lines = re.findall(r"^(.+?) × (\d+) = ₹\d+", text, re.M)
            if goal == "FIX_CART" and any(int(q) > 1 for _, q in lines):
                return NavDecision(status="continue", actions=[{"kind": "click", "ref": ref(prompt, "Remove")}])
            if goal == "FIX_CART" and not lines:  # this shop's Remove drops the whole line: add one back
                added["n"] = 0
                return NavDecision(status="continue", actions=[{"kind": "click", "ref": ref(prompt, "FreshCart")}])
            return NavDecision(status="goal_reached", cart_seen=[{"name": n, "quantity": int(q), "item_index": 0}
                                                                 for n, q in lines])
        if "No products match" in text:
            return NavDecision(status="item_not_sold", not_sold=[0])
        if "q=" in url:
            if goal == "FIND_PRICES":
                price = int(re.search(rf"{product}[^₹]*₹(\d+)", text).group(1))
                return NavDecision(status="goal_reached", prices_seen=[{"item_index": 0, "product_name": product,
                                                                        "price_inr": price}])
            limit = 2 if double_add and goal == "FILL_CART" else 1
            if goal in ("FILL_CART", "FIX_CART") and added["n"] < limit:
                added["n"] += 1
                return NavDecision(status="continue", actions=[{"kind": "click", "ref": ref(prompt, "Add to cart", product)}])
            return NavDecision(status="continue", actions=[{"kind": "click", "ref": ref(prompt, "Cart")}])
        term = re.search(r'search: "([^"]+)"', prompt).group(1)
        return NavDecision(status="continue", actions=[{"kind": "fill", "ref": ref(prompt, "Search groceries"), "text": term},
                                                      {"kind": "click", "ref": ref(prompt, "Search", role="button")}])

    return answer


class ShopChat:
    def __init__(self, shop_url, replies):
        self.shop_url, self.replies = shop_url, list(replies)
        self.profile = {"name": "Test", "phone": PHONE}
        self.said, self.approvals, self.qr, self.otps = [], [], [], 0

    def say(self, text):
        self.said.append(text)

    def ask(self, question):
        self.said.append(question)
        return None

    def request_otp(self, phone):
        self.otps += 1
        return latest_otp(phone, self.shop_url)

    def request_approval(self, amount, summary):
        self.approvals.append(amount)
        return self.replies.pop(0) if self.replies else None

    def send_payment_qr(self, png, amount):
        self.qr.append(amount)


def brief(intent, term="milk", description="1 L milk"):
    return TaskBrief(intent=intent, items=[ItemRequest(search_term=term, description=description, quantity=1)])


def model_for(intent, readings=(), **nav):
    return FakeModel({"understand": [brief(intent)], "navigate": scripted_navigator(**nav),
                      "reply": [ReplyReading(decision=d) for d in readings]})


@pytest.fixture
def settings(tmp_path):
    log.setup(None)
    return replace(load_settings(), headed=False, slow_mo_ms=0, rate_file=tmp_path / "r.json")


def test_purchase_end_to_end_one_otp(fresh_shop, settings):
    chat = ShopChat(fresh_shop, ["yes please"])
    result = _run("buy milk", chat, fresh_shop, settings, model_for("purchase", ["approve"]))
    assert result.outcome == "paid" and chat.approvals == [93] and chat.qr == [93] and chat.otps == 1
    assert [o["total"] for o in orders(fresh_shop)] == [93]


def test_price_check_never_signs_in_or_pays(fresh_shop, settings):
    chat = ShopChat(fresh_shop, [])
    result = _run("price of milk", chat, fresh_shop, settings, model_for("price_check"))
    assert result.outcome == "price_reported" and chat.approvals == [] and chat.otps == 0
    assert "68" in chat.said[-1] and orders(fresh_shop) == []


def test_item_not_sold_never_asks(fresh_shop, settings):
    chat = ShopChat(fresh_shop, [])
    model = FakeModel({"understand": [brief("purchase", "saffron", "saffron")], "navigate": scripted_navigator()})
    result = _run("buy saffron", chat, fresh_shop, settings, model)
    assert result.outcome == "item_not_found" and chat.approvals == [] and orders(fresh_shop) == []


def test_double_added_cart_is_fixed_before_approval(fresh_shop, settings):
    chat = ShopChat(fresh_shop, ["yes"])
    result = _run("buy milk", chat, fresh_shop, settings, model_for("purchase", ["approve"], double_add=True))
    assert result.outcome == "paid" and chat.approvals == [93]


def test_price_bump_and_payment_otp_and_gateway_together(fresh_shop, settings):
    chaos(fresh_shop, price_bump=True, otp_at_payment=True, pay_fail_once=True)
    chat = ShopChat(fresh_shop, ["yes", "yes"])
    result = _run("buy milk", chat, fresh_shop, settings, model_for("purchase", ["approve", "approve"]))
    assert result.outcome == "paid" and chat.approvals == [93, 103] and chat.qr == [103]
    assert chat.otps == 2  # sign-in + one payment OTP reused across attempts


def test_session_expiry_signs_in_again_without_new_approval(fresh_shop, settings):
    chaos(fresh_shop, session_ttl=3)
    chat = ShopChat(fresh_shop, ["yes"])

    def slow_reader(_prompt):
        import time
        time.sleep(4)  # the user takes a while: the sign-in expires during the approval wait
        return ReplyReading(decision="approve")

    model = FakeModel({"understand": [brief("purchase")], "navigate": scripted_navigator(), "reply": slow_reader})
    result = _run("buy milk", chat, fresh_shop, settings, model)
    assert result.outcome == "paid" and chat.approvals == [93] and chat.otps == 2


def test_cart_problem_check():
    items = [ItemRequest(search_term="milk", description="milk", quantity=1)]
    assert cart_problem(items, [CartLineSeen(name="Milk", quantity=1, item_index=0)]) is None
    assert "wanted 1" in cart_problem(items, [CartLineSeen(name="Milk", quantity=2, item_index=0)])
    assert "remove Bread" in cart_problem(items, [CartLineSeen(name="Milk", quantity=1, item_index=0),
                                                  CartLineSeen(name="Bread", quantity=1, item_index=None)])
    assert cart_problem(items, None)
