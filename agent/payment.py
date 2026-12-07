"""The payment state machine. Pure code: the model is only consulted to read a reply (via read_reply).

States (see the design note for the full transition table):

  READ_TOTAL ──not at checkout──> RETURN_TO_CHECKOUT ──> READ_TOTAL
      │ total T read (page total == form total)
      v
  DECIDE(T) ──ledger: approved & fresh read──> PREPARE_PAY ──> PAY ──order──> ORDER_CREATED ──> DONE_PAID
      │ no answer yet for T                                    │ 502 / 409 / 403 / redirected
      v                                                        └──────────> READ_TOTAL (re-read, ledger decides)
     ASK ──approve──> READ_TOTAL     ──question/change/unclear──> DECIDE (one more ask for the same T)
         ──no/none/limit not met──> STOPPED

Rules it enforces:
- approval is per exact amount; a final answer for an amount is never asked again; a new amount is always asked;
- the total is re-read right before every pay attempt; approval leads to paying in this same run;
- the pay guard is armed only here, for the approved amount, one attempt at a time;
- at most one order, at most one QR.
"""

import time
from dataclasses import dataclass, field
from typing import Callable

from agent import log
from agent.approval import ApprovalLedger, within_limit
from agent.schemas import ReplyReading, RunRequest, RunResult

MAX_TRANSITIONS = 80


@dataclass
class PaymentRecord:
    """The in-memory run record ("journal"). Persisting it would be the crash-recovery step (see design note)."""

    pay_attempts: int = 0
    checkout_returns: int = 0
    payment_otps: int = 0
    payment_otp: str | None = None
    payment_otp_at: float | None = None
    order_url: str | None = None
    qr_sent: bool = False
    paid_total: int | None = None
    events: list[str] = field(default_factory=list)


@dataclass
class Limits:
    max_pay_attempts: int = 4
    max_checkout_returns: int = 3
    max_payment_otps: int = 3
    payment_otp_reuse_seconds: float = 100


class PaymentFlow:
    def __init__(self, request: RunRequest, browser, chat, read_reply: Callable[[str, int, str], ReplyReading],
                 reach_checkout: Callable[[], bool], summary: str, checkout_path: str, limits: Limits,
                 clock: Callable[[], float] = time.monotonic):
        if not request.may_pay:
            raise PermissionError("this task may not pay (intent is not purchase)")
        self.request, self.browser, self.chat = request, browser, chat
        self.read_reply, self.reach_checkout = read_reply, reach_checkout
        self.summary, self.checkout_path, self.limits, self.clock = summary, checkout_path, limits, clock
        self.ledger = ApprovalLedger()
        self.record = PaymentRecord()
        self.total: int | None = None
        self.fresh_read = False  # True only between READ_TOTAL and the next ask
        self.otps_requested = 0
        self.last_asked: int | None = None  # the amount of the previous approval request, if any
        self.outcome: str = "failed"
        self.error: str | None = None

    # ── driver ──

    def run(self) -> RunResult:
        state = self._go("READ_TOTAL", "start of payment phase")
        for _ in range(MAX_TRANSITIONS):
            if state in ("DONE_PAID", "STOPPED", "FAILED"):
                break
            new_state = getattr(self, f"_{state.lower()}")()
            self.record.events.append(f"{state}->{new_state}")
            state = new_state
        else:
            self._fail("too many steps without finishing")
        return RunResult(outcome=self.outcome, order_url=self.record.order_url, paid_total_inr=self.record.paid_total,
                         approvals=self.ledger.records(), otps_requested=self.otps_requested, error=self.error)

    def _go(self, new_state: str, why: str) -> str:
        log.step("PAY", f"→ {new_state:<18} {why}")
        return new_state

    def _fail(self, reason: str) -> str:
        self.outcome, self.error = "failed", reason
        log.step("PAY", f"FAILED: {reason}")
        self.chat.say(f"I couldn't finish the order: {reason}. Nothing was paid.")
        return "FAILED"

    def _stop(self, outcome: str, message: str) -> str:
        self.outcome = outcome
        log.step("PAY", f"STOPPED ({outcome})")
        self.chat.say(message)
        return "STOPPED"

    # ── states ──

    def _read_total(self) -> str:
        self.browser.goto(self.checkout_path)
        reading = self.browser.read_total()
        if not reading.at_checkout:
            return self._go("RETURN_TO_CHECKOUT", reading.detail)
        if reading.amount is None:
            return self._fail(f"I couldn't read a consistent total ({reading.detail})")
        self.total, self.fresh_read = reading.amount, True
        return self._go("DECIDE", f"total=₹{self.total}")

    def _return_to_checkout(self) -> str:
        if self.record.checkout_returns >= self.limits.max_checkout_returns:
            return self._fail("I kept getting sent away from the payment page")
        self.record.checkout_returns += 1
        self.record.payment_otp = None  # a new sign-in OTP makes any earlier code stale
        log.step("PAY", f"back to checkout (#{self.record.checkout_returns}), approvals kept")
        if not self.reach_checkout():
            return self._fail("I couldn't get back to the payment page")
        return self._go("READ_TOTAL", "back at checkout")

    def _decide(self) -> str:
        amount, status = self.total, self.ledger.status(self.total)
        if status == "approved":
            if self.fresh_read:
                return self._go("PREPARE_PAY", f"₹{amount} already approved")
            return self._go("READ_TOTAL", "approved, re-reading total before paying")
        if self.ledger.may_ask(amount):
            return self._go("ASK", f"no final answer for ₹{amount} yet")
        messages = {
            "declined": ("declined", "Okay, I haven't paid and nothing was ordered."),
            "no_answer": ("no_answer", "I didn't hear back, so I haven't paid. Nothing was ordered."),
            "condition_failed": ("condition_failed", "I haven't paid, since the total doesn't meet your condition."),
            "unclear": ("unclear_answer", "I didn't get a clear yes, so I haven't paid. Nothing was ordered."),
        }
        outcome, message = messages[status]
        return self._stop(outcome, message)

    def _ask(self) -> str:
        amount = self.total
        self.ledger.asked(amount)
        self.fresh_read = False
        if self.last_asked is not None and self.last_asked != amount:
            self.chat.say(f"The total changed from ₹{self.last_asked} to ₹{amount}.")
        self.last_asked = amount
        log.step("ASK", f"request_approval ₹{amount}")
        reply = self.chat.request_approval(amount, self.summary)
        if reply is None:
            log.step("ASK", "no answer")
            self.ledger.record(amount, "no_answer")
            return self._go("DECIDE", "no answer: never pay")
        reading = self.read_reply(reply, amount, self.browser.page_text())
        log.step("ASK", f"reply read as {reading.decision}"
                 + (f" (limit {'≤' if reading.limit_inclusive else '<'} ₹{reading.limit_inr})" if reading.limit_inr else ""))
        if reading.decision == "approve":
            if not within_limit(amount, reading):
                self.ledger.record(amount, "condition_failed", reading.limit_inr)
                bound = "up to" if reading.limit_inclusive else "under"
                return self._stop("condition_failed", f"The total is ₹{amount}, which isn't {bound} ₹{reading.limit_inr}, "
                                                      "so I haven't paid. Nothing was ordered.")
            self.ledger.record(amount, "approved", reading.limit_inr)
            return self._go("READ_TOTAL", f"₹{amount} approved; re-reading total before paying")
        if reading.decision == "decline":
            self.ledger.record(amount, "declined")
            return self._go("DECIDE", "declined")
        if reading.decision == "question":
            self.chat.say(reading.answer or "I can't see that on the payment page.")
        elif reading.decision == "change":
            change = f" ({reading.requested_change})" if reading.requested_change else ""
            self.chat.say(f"I can't change the order from here{change}. The order stays as it is, "
                          f"₹{amount} in total. Do you want me to pay for it as it is?")
        self.ledger.record(amount, "unclear")
        return self._go("DECIDE", f"{reading.decision}: may ask once more")

    def _prepare_pay(self) -> str:
        if self.record.pay_attempts >= self.limits.max_pay_attempts:
            return self._fail(f"payment kept failing after {self.record.pay_attempts} attempts")
        if self.browser.payment_otp_needed():
            age = self.clock() - (self.record.payment_otp_at or 0)
            if self.record.payment_otp and age < self.limits.payment_otp_reuse_seconds:
                log.step("OTP", f"reusing payment OTP ({age:.0f}s old)")
            else:
                if self.record.payment_otps >= self.limits.max_payment_otps:
                    return self._fail("the payment OTP kept being rejected")
                self.browser.send_payment_otp()
                code = self._get_otp("payment")
                if not code:
                    return self._fail("I didn't get the payment OTP")
                self.record.payment_otps += 1
                self.record.payment_otp, self.record.payment_otp_at = code, self.clock()
                reading = self.browser.read_total()  # the OTP link reloads the page: check nothing moved
                if reading.amount != self.total:
                    return self._go("READ_TOTAL", "page changed while getting the OTP")
            self.browser.fill_payment_otp(self.record.payment_otp)
        return self._go("PAY", f"attempt {self.record.pay_attempts + 1}, ₹{self.total}")

    def _pay(self) -> str:
        self.record.pay_attempts += 1
        result = self.browser.pay(self.total)
        log.step("PAY", f"attempt {self.record.pay_attempts} ₹{self.total} → {result.kind} (HTTP {result.status})")
        if result.kind == "order_created":
            self.record.order_url = result.url
            return self._go("ORDER_CREATED", result.url)
        if result.kind in ("gateway_error", "total_changed", "left_checkout"):
            return self._go("READ_TOTAL", f"{result.kind}: re-read total, ledger decides")
        if result.kind == "otp_needed":
            self.record.payment_otp = None
            return self._go("READ_TOTAL", "payment OTP rejected: get a new one")
        return self._fail(f"the payment step answered unexpectedly ({result.kind})")

    def _order_created(self) -> str:
        if self.record.qr_sent:
            return self._go("DONE_PAID", "QR already sent")
        png = self.browser.qr_png()
        self.chat.say(f"Order placed at ₹{self.total}. Here is the UPI QR to pay.")
        self.chat.send_payment_qr(png, self.total)
        self.record.qr_sent, self.record.paid_total = True, self.total
        self.outcome = "paid"
        return self._go("DONE_PAID", f"QR sent for ₹{self.total}")

    # ── helpers ──

    def _get_otp(self, purpose: str) -> str | None:
        self.otps_requested += 1
        log.step("OTP", f"asking the user for the {purpose} OTP")
        code = self.chat.request_otp(self.request.user_phone)
        code = str(code).strip() if code else None
        log.secret(code)
        return code
