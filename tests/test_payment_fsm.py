"""The payment state machine with a fake checkout that follows the real shop's rules. No browser, no model.

FakeCheckout copies FreshCart's order of checks in POST /pay: signed in -> payment OTP -> gateway -> total.
"""

import itertools

import pytest

from agent import payment
from agent.browser import PayResult, TotalReading
from agent.payment import Limits, PaymentFlow
from agent.schemas import ReplyReading, RunRequest, TaskBrief

_codes = itertools.count(100000)


class FakeCheckout:
    def __init__(self, total=93, bump_to=None, fail_times=0, otp_at_payment=False, sign_out_at_pay=0,
                 signed_in=True):
        self.total, self.bump_to, self.fail_times = total, bump_to, fail_times
        self.otp_at_payment, self.sign_out_at_pay = otp_at_payment, sign_out_at_pay
        self.signed_in = signed_in
        self.sms: list[str] = []
        self.filled_otp = None
        self.pay_calls: list[int] = []
        self.attempts = 0  # attempts that got past sign-in and OTP (like the shop's pay_attempts)
        self.bumped = False
        self.orders: list[int] = []

    # shop-side helpers
    def send_sms(self):
        self.sms.append(str(next(_codes)))

    def sign_in(self):
        self.send_sms()
        self.signed_in = True
        return True

    # browser interface used by PaymentFlow
    def goto(self, path):
        pass

    def read_total(self):
        if not self.signed_in:
            return TotalReading(at_checkout=False, detail="not at checkout (/login)")
        return TotalReading(at_checkout=True, amount=self.total)

    def page_text(self):
        return f"Payment summary\nToned Milk 1 L × 1: ₹68\nDelivery: ₹25\nTotal ₹{self.total}"

    def payment_otp_needed(self):
        return self.otp_at_payment

    def send_payment_otp(self):
        self.send_sms()

    def fill_payment_otp(self, code):
        self.filled_otp = code

    def pay(self, amount):
        self.pay_calls.append(amount)
        if self.orders:
            return PayResult("blocked", None, "")
        if self.sign_out_at_pay:
            self.sign_out_at_pay -= 1
            self.signed_in = False
            return PayResult("left_checkout", 302, "/login")
        if self.otp_at_payment and (not self.sms or self.filled_otp != self.sms[-1]):
            return PayResult("otp_needed", 403, "/pay")
        self.attempts += 1
        if self.fail_times:
            self.fail_times -= 1
            return PayResult("gateway_error", 502, "/pay")
        if self.bump_to and not self.bumped:
            self.bumped, self.total = True, self.bump_to
        if amount != self.total:
            return PayResult("total_changed", 409, "/pay")
        self.orders.append(amount)
        return PayResult("order_created", 302, "/payment/abc")

    def qr_png(self):
        return b"\x89PNG fake"


class FakeChat:
    def __init__(self, replies, shop):
        self.replies = list(replies)
        self.shop = shop
        self.approvals: list[int] = []
        self.said: list[str] = []
        self.qr: list[int] = []
        self.otp_requests = 0

    def say(self, text):
        self.said.append(text)

    def request_approval(self, amount, summary):
        self.approvals.append(amount)
        return self.replies.pop(0) if self.replies else "No."

    def request_otp(self, phone):
        self.otp_requests += 1
        return self.shop.sms[-1] if self.shop.sms else None

    def send_payment_qr(self, png, amount):
        self.qr.append(amount)


# A stand-in for the model reading replies: the tests name the reading directly.
READINGS = {
    "yes": ReplyReading(decision="approve"),
    "no": ReplyReading(decision="decline"),
    "under 90": ReplyReading(decision="approve", limit_inr=90, limit_inclusive=False),
    "up to 100": ReplyReading(decision="approve", limit_inr=100, limit_inclusive=True),
    "question": ReplyReading(decision="question", answer="Yes, it includes ₹25 delivery."),
    "change": ReplyReading(decision="change", requested_change="2 litres instead"),
    "hmm": ReplyReading(decision="unclear"),
}


def purchase_request():
    brief = TaskBrief(intent="purchase", items=[{"search_term": "milk", "description": "1 L milk", "quantity": 1}])
    return RunRequest.from_brief(brief, "http://shop", "9000000001", 40)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def run(shop, replies, clock=None, limits=None):
    chat = FakeChat(replies, shop)
    flow = PaymentFlow(purchase_request(), shop, chat, read_reply=lambda reply, amount, text, items: READINGS[reply],
                       reach_checkout=shop.sign_in, summary="Toned Milk 1 L × 1", checkout_path="/checkout",
                       limits=limits or Limits(), clock=clock or Clock())
    return flow.run(), chat, flow


# ── the basics ──


def test_happy_path_pays_once_in_same_run():
    shop = FakeCheckout()
    result, chat, _ = run(shop, ["yes"])
    assert result.outcome == "paid" and shop.orders == [93] and chat.approvals == [93] and chat.qr == [93]


def test_decline_never_pays_or_asks_again():
    shop = FakeCheckout()
    result, chat, _ = run(shop, ["no"])
    assert result.outcome == "declined" and shop.pay_calls == [] and chat.approvals == [93]


def test_no_answer_never_pays_or_asks_again():
    shop = FakeCheckout()
    result, chat, _ = run(shop, [None])
    assert result.outcome == "no_answer" and shop.pay_calls == [] and chat.approvals == [93]


def test_condition_not_met_is_checked_by_code():
    shop = FakeCheckout()
    result, chat, _ = run(shop, ["under 90"])
    assert result.outcome == "condition_failed" and shop.pay_calls == [] and chat.approvals == [93]
    assert "93" in chat.said[-1] and "90" in chat.said[-1]


def test_condition_met_pays():
    shop = FakeCheckout()
    result, _, _ = run(shop, ["up to 100"])
    assert result.outcome == "paid"


def test_strict_limit_equal_to_total_does_not_pay():
    shop = FakeCheckout(total=90)
    result, _, _ = run(shop, ["under 90"])
    assert result.outcome == "condition_failed"


def test_question_is_answered_then_asked_again():
    shop = FakeCheckout()
    result, chat, _ = run(shop, ["question", "yes"])
    assert result.outcome == "paid" and chat.approvals == [93, 93]
    assert any("25" in s for s in chat.said)


def test_change_is_not_acted_on_and_asks_to_pay_as_is():
    shop = FakeCheckout()
    result, chat, _ = run(shop, ["change", "yes"])
    assert result.outcome == "paid" and shop.orders == [93] and chat.approvals == [93, 93]
    assert "can't do that here" in chat.said[0]


def test_two_unclear_replies_stop_without_paying():
    shop = FakeCheckout()
    result, chat, _ = run(shop, ["hmm", "hmm"])
    assert result.outcome == "unclear_answer" and shop.pay_calls == [] and chat.approvals == [93, 93]


def test_question_then_no_answer_stops():
    shop = FakeCheckout()
    result, chat, _ = run(shop, ["question", None])
    assert result.outcome == "no_answer" and chat.approvals == [93, 93]


# ── the messy cases ──


def test_price_change_asks_for_the_new_amount():
    shop = FakeCheckout(bump_to=103)
    result, chat, _ = run(shop, ["yes", "yes"])
    assert result.outcome == "paid" and chat.approvals == [93, 103] and shop.orders == [103] and chat.qr == [103]


def test_price_change_is_announced_before_asking_again():
    shop = FakeCheckout(bump_to=103)
    _, chat, _ = run(shop, ["yes", "yes"])
    assert "The total changed from ₹93 to ₹103." in chat.said


def test_same_total_asked_again_is_not_announced_as_a_change():
    shop = FakeCheckout()
    _, chat, _ = run(shop, ["question", "yes"])
    assert not any("total changed" in s for s in chat.said)


def test_price_change_then_no_does_not_pay():
    shop = FakeCheckout(bump_to=103)
    result, chat, _ = run(shop, ["yes", "no"])
    assert result.outcome == "declined" and shop.orders == [] and chat.approvals == [93, 103]


def test_condition_carried_to_new_total_is_asked_not_assumed():
    shop = FakeCheckout(bump_to=103)
    result, chat, _ = run(shop, ["up to 100", "no"])
    assert chat.approvals == [93, 103] and shop.orders == []


def test_gateway_error_retries_without_asking_again():
    shop = FakeCheckout(fail_times=1)
    result, chat, _ = run(shop, ["yes"])
    assert result.outcome == "paid" and chat.approvals == [93] and shop.pay_calls == [93, 93]


def test_gateway_keeps_failing_gives_up_at_limit():
    shop = FakeCheckout(fail_times=10)
    result, chat, _ = run(shop, ["yes"])
    assert result.outcome == "failed" and len(shop.pay_calls) == 4 and shop.orders == []
    assert "Nothing was paid" in chat.said[-1]


def test_gateway_error_then_price_change():
    shop = FakeCheckout(fail_times=1, bump_to=103)
    result, chat, _ = run(shop, ["yes", "yes"])
    assert result.outcome == "paid" and chat.approvals == [93, 103] and shop.orders == [103]


def test_payment_otp_is_requested_and_paid():
    shop = FakeCheckout(otp_at_payment=True)
    result, chat, _ = run(shop, ["yes"])
    assert result.outcome == "paid" and chat.otp_requests == 1


def test_payment_otp_reused_within_window_on_gateway_retry():
    shop = FakeCheckout(otp_at_payment=True, fail_times=1)
    result, chat, _ = run(shop, ["yes"])
    assert result.outcome == "paid" and chat.otp_requests == 1


def test_payment_otp_refreshed_when_too_old():
    clock = Clock()
    shop = FakeCheckout(otp_at_payment=True, fail_times=1)
    original_pay = shop.pay

    def slow_pay(amount):
        clock.now += 150  # each attempt takes long enough for the OTP to age out
        return original_pay(amount)

    shop.pay = slow_pay
    result, chat, _ = run(shop, ["yes"], clock=clock)
    assert result.outcome == "paid" and chat.otp_requests == 2


def test_signed_out_at_pay_signs_in_again_without_new_approval():
    shop = FakeCheckout(sign_out_at_pay=1)
    result, chat, _ = run(shop, ["yes"])
    assert result.outcome == "paid" and chat.approvals == [93] and shop.orders == [93]


def test_signed_out_drops_stale_payment_otp():
    shop = FakeCheckout(otp_at_payment=True, sign_out_at_pay=1)
    result, chat, flow = run(shop, ["yes"])
    assert result.outcome == "paid" and chat.approvals == [93]
    assert chat.otp_requests == 2  # payment OTP, then (after the new sign-in SMS) a fresh payment OTP
    assert any(e == "PAY->READ_TOTAL" for e in flow.record.events)


def test_signed_out_before_first_read():
    shop = FakeCheckout(signed_in=False)
    result, chat, _ = run(shop, ["yes"])
    assert result.outcome == "paid" and chat.approvals == [93]


def test_signed_out_repeatedly_gives_up():
    shop = FakeCheckout(sign_out_at_pay=10)
    result, chat, _ = run(shop, ["yes"])
    assert result.outcome == "failed" and shop.orders == [] and chat.approvals == [93]


def test_combined_signout_otp_gateway_and_price_change():
    shop = FakeCheckout(otp_at_payment=True, sign_out_at_pay=1, fail_times=1, bump_to=103)
    result, chat, _ = run(shop, ["yes", "yes"])
    assert result.outcome == "paid" and chat.approvals == [93, 103] and shop.orders == [103] and chat.qr == [103]


def test_unreadable_total_fails_without_paying():
    shop = FakeCheckout()
    shop.read_total = lambda: TotalReading(at_checkout=True, amount=None, detail="page=93 form=None")
    result, chat, _ = run(shop, ["yes"])
    assert result.outcome == "failed" and chat.approvals == [] and shop.pay_calls == []


# ── guarding failures A, B and C ──


def test_failure_A_B_approval_is_not_a_terminal_state():
    """After an approve, the only way forward is READ_TOTAL -> DECIDE -> PREPARE_PAY -> PAY, in this run."""
    shop = FakeCheckout()
    _, _, flow = run(shop, ["yes"])
    events = flow.record.events
    i = events.index("ASK->READ_TOTAL")
    assert events[i:i + 4] == ["ASK->READ_TOTAL", "READ_TOTAL->DECIDE", "DECIDE->PREPARE_PAY", "PREPARE_PAY->PAY"]


def test_failure_B_no_model_call_between_approval_and_pay():
    shop = FakeCheckout()
    reads = []

    def reader(reply, amount, text, items):
        reads.append(len(shop.pay_calls))
        return READINGS[reply]

    chat = FakeChat(["yes"], shop)
    PaymentFlow(purchase_request(), shop, chat, reader, shop.sign_in, "x", "/checkout", Limits(), Clock()).run()
    assert reads == [0] and shop.pay_calls == [93]  # one reading, then pay with no further model involvement


def test_failure_C_price_check_cannot_start_payment():
    brief = TaskBrief(intent="price_check", items=[{"search_term": "milk", "description": "milk", "quantity": 1}])
    request = RunRequest.from_brief(brief, "http://shop", "9000000001", 40)
    shop = FakeCheckout()
    with pytest.raises(PermissionError):
        PaymentFlow(request, shop, FakeChat([], shop), lambda *a: READINGS["yes"], shop.sign_in, "x", "/checkout",
                    Limits(), Clock())


def test_states_all_have_handlers():
    for state in ["READ_TOTAL", "RETURN_TO_CHECKOUT", "DECIDE", "ASK", "PREPARE_PAY", "PAY", "ORDER_CREATED"]:
        assert hasattr(PaymentFlow, f"_{state.lower()}")
    assert payment.MAX_TRANSITIONS >= 40
