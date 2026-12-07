"""The whole run (planner -> navigator -> payment) against the real shop in Chromium, with a scripted stand-in
for the model. It checks the wiring, OTP handling and the cart check without spending free-tier calls.

The stand-in reads the same snapshot text the real model gets and answers by label; it is test code only.
"""

from dataclasses import replace

import pytest

from agent import log
from agent.config import load_settings
from agent.llm import FakeModel
from agent.main import _run, cart_problem
from agent.schemas import CartLineSeen, ItemRequest, ReplyReading
from tests.conftest import chaos, orders
from tests.helpers import ScriptedShopper, ShopChat, brief, scripted_model


def model_for(intent, readings=(), double_add=False):
    return scripted_model(intent, readings, double_add=double_add)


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
    model = FakeModel({"understand": [brief("purchase", ("saffron", "saffron", 1))], "navigate": ScriptedShopper()})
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

    model = FakeModel({"understand": [brief("purchase")], "navigate": ScriptedShopper(), "reply": slow_reader})
    result = _run("buy milk", chat, fresh_shop, settings, model)
    assert result.outcome == "paid" and chat.approvals == [93] and chat.otps == 2


def test_cart_problem_check():
    items = [ItemRequest(search_term="milk", description="milk", quantity=1)]
    assert cart_problem(items, [CartLineSeen(name="Milk", quantity=1, item_index=0)]) is None
    assert "wanted 1" in cart_problem(items, [CartLineSeen(name="Milk", quantity=2, item_index=0)])
    assert "remove Bread" in cart_problem(items, [CartLineSeen(name="Milk", quantity=1, item_index=0),
                                                  CartLineSeen(name="Bread", quantity=1, item_index=None)])
    assert cart_problem(items, None)


class WrongFirstOtpChat(ShopChat):
    """The shopper types a wrong code first (a typo, or a code a shop reset wiped)."""

    def request_otp(self, phone):
        code = super().request_otp(phone)
        if self.otps == 1:
            return f"{(int(code) + 1) % 1_000_000:06d}"
        return code


def test_wrong_otp_gets_a_new_code_and_still_pays_once(fresh_shop, settings):
    chat = WrongFirstOtpChat(fresh_shop, ["yes"])
    result = _run("buy milk", chat, fresh_shop, settings, model_for("purchase", ["approve"]))
    assert result.outcome == "paid" and chat.otps == 2 and chat.approvals == [93]
    assert [o["total"] for o in orders(fresh_shop)] == [93]
