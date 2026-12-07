"""Real Chromium against the shop, no model: the pay guard, the snapshot's redaction, money reads, batch stopping."""

import pytest

from agent.browser import Browser, PayGuard
from agent.schemas import NavAction
from agent.site_profile import FRESHCART
from shop.mock_client import latest_otp
from tests.conftest import PHONE, chaos, orders


@pytest.fixture
def browser(fresh_shop):
    with Browser(fresh_shop, FRESHCART) as b:
        yield b


def scripted_checkout(b, shop_url, items=("milk-1l",)):
    """Test-only scripted walk (selectors allowed here; the agent navigates with the model)."""
    for item in items:
        b.goto("/")
        b.page.click(f"[data-product={item}] button")
    b.goto("/checkout")
    b.page.fill("input[name=phone]", PHONE)
    b.page.click("text=Send OTP")
    b.page.fill("input[name=otp]", latest_otp(PHONE, shop_url))
    b.page.click("text=Verify")
    b._settle()
    assert b.at_checkout()


# ── guard ──


def test_guard_unit():
    guard = PayGuard()
    assert not guard.allows("expected_total=93")  # never armed
    guard.arm(93)
    assert not guard.allows("expected_total=103")  # wrong amount
    guard.arm(93)
    assert guard.allows("expected_total=93")
    assert not guard.allows("expected_total=93")  # one shot
    guard.order_created()
    with pytest.raises(RuntimeError):
        guard.arm(93)


def test_unarmed_pay_click_is_blocked(browser, fresh_shop):
    scripted_checkout(browser, fresh_shop)
    browser.page.click(FRESHCART.pay_button)  # as if the model somehow clicked Pay
    browser._settle()
    assert orders(fresh_shop) == []
    assert browser.guard.last_blocked == "not armed by payment code"


def test_pay_armed_for_wrong_amount_is_blocked(browser, fresh_shop):
    scripted_checkout(browser, fresh_shop)
    assert browser.pay(90).kind == "blocked"
    assert orders(fresh_shop) == []


def test_pay_once_then_never_again(browser, fresh_shop):
    scripted_checkout(browser, fresh_shop)
    assert browser.read_total().amount == 93
    result = browser.pay(93)
    assert result.kind == "order_created"
    assert len(browser.qr_png()) > 100
    with pytest.raises(RuntimeError):
        browser.pay(93)
    assert len(orders(fresh_shop)) == 1


def test_mock_endpoints_are_blocked_for_the_agent(browser):
    with pytest.raises(Exception):
        browser.goto("/mock/orders")


# ── snapshot ──


def test_snapshot_hides_money_controls(browser, fresh_shop):
    chaos(fresh_shop, otp_at_payment=True)
    scripted_checkout(browser, fresh_shop)
    snap = browser.snapshot()
    labels = " | ".join(f"{e.role}:{e.label}" for e in snap.elements)
    assert "Pay" not in labels and "OTP" not in labels and "expected_total" not in labels
    assert "Total ₹93" in snap.text and "Delivery: ₹25" in snap.text  # the model can still read the summary


def test_snapshot_refs_click_the_right_element(browser):
    browser.goto("/")
    snap = browser.snapshot()
    milk_add = next(e for e in snap.elements if e.label == "Add to cart" and "Milk" in e.context)
    browser.run_actions([NavAction(kind="click", ref=milk_add.ref)])
    assert "Cart (1)" in browser.page_text()


def test_batch_stops_when_page_changes(browser):
    browser.goto("/")
    snap = browser.snapshot()
    adds = [e for e in snap.elements if e.label == "Add to cart"]
    results = browser.run_actions([NavAction(kind="click", ref=adds[0].ref), NavAction(kind="click", ref=adds[1].ref)])
    assert "skipped 1 remaining" in results[-1]
    assert "Cart (1)" in browser.page_text()


def test_fill_uses_placeholder_values_without_logging_them(browser):
    browser.goto("/login")
    snap = browser.snapshot()
    box = next(e for e in snap.elements if e.role == "textbox")
    browser.values["{PHONE}"] = PHONE
    results = browser.run_actions([NavAction(kind="fill", ref=box.ref, text="{PHONE}")])
    assert browser.page.input_value("input[name=phone]") == PHONE
    assert PHONE not in results[0] and "{PHONE}" in results[0]


def test_fill_with_missing_placeholder_value_fails_safely(browser):
    browser.goto("/login")
    box = next(e for e in browser.snapshot().elements if e.role == "textbox")
    results = browser.run_actions([NavAction(kind="fill", ref=box.ref, text="{OTP}")])
    assert "no value for {OTP}" in results[0]


# ── money reads and pay outcomes ──


def test_gateway_error_is_classified(browser, fresh_shop):
    chaos(fresh_shop, pay_fail_once=True)
    scripted_checkout(browser, fresh_shop)
    assert browser.pay(93).kind == "gateway_error"
    browser.goto("/checkout")
    assert browser.pay(browser.read_total().amount).kind == "order_created"


def test_price_bump_is_classified(browser, fresh_shop):
    chaos(fresh_shop, price_bump=True)
    scripted_checkout(browser, fresh_shop)
    assert browser.pay(93).kind == "total_changed"
    browser.goto("/checkout")
    assert browser.read_total().amount == 103


def test_payment_otp_flow(browser, fresh_shop):
    chaos(fresh_shop, otp_at_payment=True)
    scripted_checkout(browser, fresh_shop)
    assert browser.payment_otp_needed()
    browser.fill_payment_otp("000000")
    assert browser.pay(93).kind == "otp_needed"
    browser.goto("/checkout")
    browser.send_payment_otp()
    browser.fill_payment_otp(latest_otp(PHONE, fresh_shop))
    assert browser.pay(93).kind == "order_created"


def test_signed_out_at_pay_is_left_checkout(browser, fresh_shop):
    scripted_checkout(browser, fresh_shop)
    chaos(fresh_shop, session_ttl=0.001)
    assert browser.pay(93).kind == "left_checkout"
    browser.goto("/checkout")
    assert not browser.read_total().at_checkout
