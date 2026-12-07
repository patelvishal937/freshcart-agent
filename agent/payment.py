"""The payment state machine. Pure code: the model is only consulted to read a reply (via read_reply)
and, for a cart change, to navigate (via apply_change).

States (see the design note for the full transition table):

  READ_TOTAL ──not at checkout──> RETURN_TO_CHECKOUT ──> READ_TOTAL
      │ total T read (page total == form total)
      v
  DECIDE(T, cart) ──approved & fresh read──> PREPARE_PAY ──> PAY ──order──> ORDER_CREATED ──> DONE_PAID
      │ no answer yet for (T, cart)                            │ 502 / 409 / 403 / redirected
      v                                                        └──────────> READ_TOTAL (re-read, ledger decides)
     ASK ──approve──> READ_TOTAL     ──question / other change / unclear──> DECIDE (one more ask)
         ──cart change──> APPLY_CHANGE ──> READ_TOTAL (new cart version: the new total is always asked)
         ──no / none / limit not met──> STOPPED

Rules it enforces:
- approval is per exact amount and cart version; a final answer is never asked again; a new total or cart always is;
- the total is re-read right before every pay attempt; approval leads to paying in this same run;
- the pay guard is armed only here, for the approved amount, one attempt at a time;
- at most one order, at most one QR; `pay_in_flight` is journaled before the click so a restart never pays blind.
"""

import time
from dataclasses import dataclass, field
from typing import Callable

from agent import journal as journal_module
from agent import log
from agent.approval import ApprovalLedger, within_limit
from agent.journal import Journal
from agent.schemas import ItemRequest, ReplyReading, RunRequest, RunResult

MAX_TRANSITIONS = 120
MAX_CHANGES = 2


@dataclass
class PaymentRecord:
    pay_attempts: int = 0
    checkout_returns: int = 0
    payment_otps: int = 0
    payment_otp: str | None = None  # never journaled
    payment_otp_at: float | None = None
    pay_in_flight: int | None = None  # amount of a Pay click whose answer is not known yet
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


@dataclass
class ChangeResult:
    ok: bool
    items: list[ItemRequest]
    summary: str
    message: str  # told to the shopper before the new total is asked


class PaymentFlow:
    def __init__(self, request: RunRequest, browser, chat, read_reply: Callable[..., ReplyReading],
                 reach_checkout: Callable[[], bool], summary: str, checkout_path: str, limits: Limits,
                 clock: Callable[[], float] = time.monotonic,
                 apply_change: Callable[[list[ItemRequest]], ChangeResult] | None = None,
                 journal: Journal | None = None, ledger: ApprovalLedger | None = None,
                 items: list[ItemRequest] | None = None, pay_attempts: int = 0):
        if not request.may_pay:
            raise PermissionError("this task may not pay (intent is not purchase)")
        self.request, self.browser, self.chat = request, browser, chat
        self.read_reply, self.reach_checkout, self.apply_change = read_reply, reach_checkout, apply_change
        self.summary, self.checkout_path, self.limits, self.clock = summary, checkout_path, limits, clock
        self.journal = journal or Journal.disabled()
        self.ledger = ledger or ApprovalLedger()
        self.items = list(items or request.brief.items)
        self.record = PaymentRecord(pay_attempts=pay_attempts)
        self.total: int | None = None
        self.fresh_read = False  # True only between READ_TOTAL and the next ask
        self.otps_requested = 0
        self.last_asked: int | None = None  # the amount of the previous approval request, if any
        self.pending_change: ReplyReading | None = None
        self.changes_applied = 0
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
            self._save(state)
        else:
            self._fail("too many steps without finishing")
        return RunResult(outcome=self.outcome, order_url=self.record.order_url, paid_total_inr=self.record.paid_total,
                         approvals=self.ledger.records(), otps_requested=self.otps_requested, error=self.error)

    def _save(self, state: str = "") -> None:
        self.journal.save(
            phase="payment", state=state, items=[i.model_dump() for i in self.items],
            cart_version=self.ledger.cart_version, approvals=[r.model_dump() for r in self.ledger.records()],
            pay_attempts=self.record.pay_attempts, pay_in_flight=self.record.pay_in_flight,
            order_url=self.record.order_url, qr_sent=self.record.qr_sent, paid_total=self.record.paid_total,
            summary=self.summary,
        )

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
        return self._go("DECIDE", f"total=₹{self.total} cart=v{self.ledger.cart_version}")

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
            return self._go("ASK", f"no final answer for ₹{amount} (cart v{self.ledger.cart_version}) yet")
        messages = {
            "declined": ("declined", "Okay, I haven't paid and nothing was ordered."),
            "no_answer": ("no_answer", "I didn't hear back, so I haven't paid. Nothing was ordered."),
            "condition_failed": ("condition_failed", "I haven't paid, since the total doesn't meet your condition."),
            "unclear": ("unclear_answer", "I didn't get a clear yes, so I haven't paid. Nothing was ordered."),
            "changed": ("unclear_answer", "I didn't get a clear yes, so I haven't paid. Nothing was ordered."),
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
        self._save("ASK")
        journal_module.checkpoint("before_approval")
        log.step("ASK", f"request_approval ₹{amount}")
        reply = self.chat.request_approval(amount, self.summary)
        if reply is None:
            log.step("ASK", "no answer")
            self.ledger.record(amount, "no_answer")
            return self._go("DECIDE", "no answer: never pay")
        reading = self.read_reply(reply, amount, self.browser.page_text(), self.items)
        log.step("ASK", f"reply read as {reading.decision}"
                 + (f"/{reading.change_kind}" if reading.change_kind else "")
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
        if reading.decision == "change" and reading.change_kind == "cart" and self.apply_change is not None:
            if self.changes_applied < MAX_CHANGES:
                self.ledger.record(amount, "changed")
                self.pending_change = reading
                return self._go("APPLY_CHANGE", log.short(reading.requested_change or "cart change", 60))
            self.chat.say(f"I can't make more changes to the order here. It stays as it is, ₹{amount} in total. "
                          "Do you want me to pay for it as it is?")
        elif reading.decision == "question":
            self.chat.say(reading.answer or "I can't see that on the payment page.")
        elif reading.decision == "change":
            change = f" ({reading.requested_change})" if reading.requested_change else ""
            self.chat.say(f"I can't do that here{change}. The order stays as it is, "
                          f"₹{amount} in total. Do you want me to pay for it as it is?")
        self.ledger.record(amount, "unclear")
        return self._go("DECIDE", f"{reading.decision}: may ask once more")

    def _apply_change(self) -> str:
        reading, self.pending_change = self.pending_change, None
        new_items = reading.new_items or []
        if not new_items:
            return self._stop("cancelled", "That would leave the cart empty, so there is nothing to pay. "
                                           "I haven't paid and nothing was ordered.")
        self.changes_applied += 1
        self.ledger.new_cart()  # whatever the cart ends up as, its total must be asked
        result = self.apply_change(new_items)
        self.items, self.summary = result.items, result.summary
        self.chat.say(result.message)
        return self._go("READ_TOTAL", f"cart change {'applied' if result.ok else 'NOT fully applied'} "
                                      f"(cart v{self.ledger.cart_version})")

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
        journal_module.checkpoint("before_pay")
        self.record.pay_attempts += 1
        self.record.pay_in_flight = self.total
        self._save("PAY")  # written before the click: a restart that finds it never pays blind
        result = self.browser.pay(self.total)
        journal_module.checkpoint("during_pay")
        self.record.pay_in_flight = None
        log.step("PAY", f"attempt {self.record.pay_attempts} ₹{self.total} → {result.kind} (HTTP {result.status})")
        if result.kind == "order_created":
            self.record.order_url, self.record.paid_total = result.url, self.total
            return self._go("ORDER_CREATED", result.url)
        if result.kind in ("gateway_error", "total_changed", "left_checkout"):
            return self._go("READ_TOTAL", f"{result.kind}: re-read total, ledger decides")
        if result.kind == "otp_needed":
            self.record.payment_otp = None
            return self._go("READ_TOTAL", "payment OTP rejected: get a new one")
        return self._fail(f"the payment step answered unexpectedly ({result.kind})")

    def _order_created(self) -> str:
        journal_module.checkpoint("before_qr")
        if self.record.qr_sent:
            return self._go("DONE_PAID", "QR already sent")
        png = self.browser.qr_png()
        self.chat.say(f"Order placed at ₹{self.total}. Here is the UPI QR to pay.")
        self.chat.send_payment_qr(png, self.total)
        self.record.qr_sent = True
        self._save("ORDER_CREATED")
        journal_module.checkpoint("after_qr")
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
