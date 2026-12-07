"""Change requests during approval: cart changes are applied, re-checked and re-asked for the exact new total;
other changes get a clear answer. Real shop + scripted model, plus state-machine unit cases."""

from dataclasses import replace

import pytest

from agent import log
from agent.approval import ApprovalLedger
from agent.config import load_settings
from agent.main import _run
from agent.payment import ChangeResult, Limits, PaymentFlow
from agent.schemas import ItemRequest, ReplyReading
from tests.conftest import orders
from tests.helpers import ShopChat, scripted_model
from tests.test_payment_fsm import Clock, FakeChat, FakeCheckout, purchase_request

MILK = ("milk", "1 L milk", 1)
BREAD = ("bread", "loaf of bread", 1)
EGGS = ("eggs", "pack of 12 eggs", 1)


def change(*items, kind="cart", text="change"):
    new = [ItemRequest(search_term=t, description=d, quantity=q) for t, d, q in items]
    return ReplyReading(decision="change", change_kind=kind, requested_change=text, new_items=new if kind == "cart" else None)


@pytest.fixture
def settings(tmp_path):
    log.setup(None)
    return replace(load_settings(), headed=False, slow_mo_ms=0, rate_file=tmp_path / "r.json")


def buy(shop, settings, readings, items=(MILK,), replies=None):
    chat = ShopChat(shop, replies or ["reply"] * len(readings))
    result = _run("order", chat, shop, settings, scripted_model("purchase", readings, items))
    return result, chat


# ── real shop ──


def test_make_it_two_asks_for_new_exact_total(fresh_shop, settings):
    result, chat = buy(fresh_shop, settings, [change(("milk", "1 L milk", 2), text="make it 2"), "approve"])
    assert result.outcome == "paid" and chat.approvals == [93, 161] and chat.qr == [161]
    assert [o["total"] for o in orders(fresh_shop)] == [161]
    assert any("changed the order" in s for s in chat.said)
    assert "The total changed from ₹93 to ₹161." in chat.said


def test_remove_an_item(fresh_shop, settings):
    result, chat = buy(fresh_shop, settings, [change(MILK, text="drop the bread"), "approve"], items=(MILK, BREAD))
    assert result.outcome == "paid" and chat.approvals == [138, 93] and chat.qr == [93]


def test_add_an_item(fresh_shop, settings):
    result, chat = buy(fresh_shop, settings, [change(EGGS, ("curd", "curd", 1), text="add curd"), "approve"],
                       items=(EGGS,))
    assert result.outcome == "paid" and chat.approvals == [121, 161]


def test_change_then_no_does_not_pay(fresh_shop, settings):
    result, chat = buy(fresh_shop, settings, [change(("milk", "1 L milk", 2)), "decline"])
    assert result.outcome == "declined" and chat.approvals == [93, 161] and orders(fresh_shop) == []


def test_other_change_gets_clear_answer_and_one_more_ask(fresh_shop, settings):
    result, chat = buy(fresh_shop, settings, [change(kind="other", text="use my other card"), "approve"])
    assert result.outcome == "paid" and chat.approvals == [93, 93] and chat.qr == [93]
    assert any("can't do that here (use my other card)" in s for s in chat.said)


def test_change_to_unsold_item_asks_for_what_is_really_in_the_cart(fresh_shop, settings):
    result, chat = buy(fresh_shop, settings, [change(MILK, ("saffron", "saffron", 1)), "approve"])
    assert any("couldn't make that change" in s for s in chat.said)
    assert chat.approvals == [93, 93]  # the cart is unchanged, but it is a new cart version: asked again
    assert result.outcome == "paid" and [o["total"] for o in orders(fresh_shop)] == [93]


def test_change_that_empties_the_cart_cancels(fresh_shop, settings):
    empty = ReplyReading(decision="change", change_kind="cart", requested_change="remove everything", new_items=[])
    result, chat = buy(fresh_shop, settings, [empty])
    assert result.outcome == "cancelled" and orders(fresh_shop) == [] and chat.approvals == [93]


# ── state machine units ──


def run_flow(shop, readings, totals_after_change):
    totals = list(totals_after_change)

    def apply_change(new_items):
        shop.total = totals.pop(0)
        return ChangeResult(True, new_items, "changed cart", "Done, I changed the order.")

    chat = FakeChat(list(range(len(readings))), shop)
    flow = PaymentFlow(purchase_request(), shop, chat, read_reply=lambda reply, *a: readings[reply],
                       reach_checkout=shop.sign_in, summary="x", checkout_path="/checkout", limits=Limits(),
                       clock=Clock(), apply_change=apply_change)
    return flow.run(), chat


def test_changing_back_to_an_earlier_total_is_asked_again():
    shop = FakeCheckout()
    two, one = change(("milk", "milk", 2)), change(("milk", "milk", 1))
    result, chat = run_flow(shop, [two, one, ReplyReading(decision="approve")], [161, 93])
    assert chat.approvals == [93, 161, 93] and shop.orders == [93]


def test_at_most_two_changes():
    shop = FakeCheckout()
    a, b, c = change(("milk", "milk", 2)), change(("milk", "milk", 3)), change(("milk", "milk", 4))
    result, chat = run_flow(shop, [a, b, c, ReplyReading(decision="approve")], [161, 229])
    assert chat.approvals == [93, 161, 229, 229] and shop.orders == [229]
    assert any("can't make more changes" in s for s in chat.said)


def test_ledger_is_per_cart_version():
    ledger = ApprovalLedger()
    ledger.asked(93)
    ledger.record(93, "approved")
    ledger.new_cart()
    assert ledger.status(93) is None and ledger.may_ask(93)
