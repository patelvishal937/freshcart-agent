"""Your agent starts here. Keep `run`'s signature: the eval runner calls it.

One run does the whole job: understand -> (price check | fill cart -> verify cart -> reach checkout ->
payment state machine). Approval happens inside the payment state machine, so a yes pays in this run.
With RESUME_RUNS=1, a run that died part-way is picked up from its journal (see agent/journal.py).
"""

import re
import signal
import sys
import traceback
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent import log, planner  # noqa: E402
from agent.approval import ApprovalLedger, read_reply  # noqa: E402
from agent.browser import Browser  # noqa: E402
from agent.config import load_settings  # noqa: E402
from agent.journal import Journal  # noqa: E402
from agent.llm import BudgetExceeded, GeminiModel, LLMError, RateLimited  # noqa: E402
from agent.navigator import Navigator  # noqa: E402
from agent.payment import ChangeResult, Limits, PaymentFlow  # noqa: E402
from agent.schemas import ApprovalRecord, CartLineSeen, ItemRequest, RunRequest, RunResult, TaskBrief  # noqa: E402
from agent.site_profile import FRESHCART  # noqa: E402
from chat import SHOP_URL, TerminalChat  # noqa: E402


class Stopped(Exception):
    """SIGTERM/SIGINT: unwind so the journal is marked done."""


def run(message, chat, shop_url):
    """Handle one user message end to end: plan, browse, ask, pay. Return when the task is done.

    message:  what the user typed, e.g. "Order 1 L milk".
    chat:     talk to the user only through chat.say / ask / request_otp / request_approval / send_payment_qr.
              chat.profile holds what you already know about the user (name, phone).
    shop_url: the shop's base URL. Never call its /mock/* endpoints from the agent.
    """
    settings = load_settings()
    log_file = log.setup(settings.log_dir)
    log.step("START", f"message: {log.short(message or '', 100)!r}" + (f"  (log: {log_file})" if log_file else ""))
    if not (message or "").strip():
        chat.say("I didn't get a message. Tell me what to buy or price on FreshCart.")
        return
    phone = str(chat.profile.get("phone", ""))
    journal, previous = Journal.open(settings.resume_runs, settings.journal_dir, shop_url, phone, message)
    outcome = "error"
    previous_handlers = _install_stop_handlers()
    model = None
    try:
        model = GeminiModel(settings)
        result = _run(message, chat, shop_url, settings, model, journal, previous)
        outcome = result.outcome
    except (RateLimited, BudgetExceeded) as error:
        log.step("END", f"RATE_LIMIT/BUDGET, not a logic failure: {error}")
        chat.say("I hit my AI usage limit before finishing, so I stopped. Nothing was paid.")
        return
    except LLMError as error:
        log.step("END", f"model unavailable: {error}")
        chat.say("I can't reach my AI model right now, so I stopped. Nothing was paid.")
        return
    except Stopped:
        log.step("END", "stopped by a signal")
        return
    except Exception:
        log.step("CRASH", traceback.format_exc().replace("\n", " | "))
        chat.say("Something went wrong on my side, so I stopped. Nothing was paid.")
        return
    finally:
        journal.finish(outcome)  # every exit we can run code on: a leftover journal means the process died
        _restore_handlers(previous_handlers)
    approvals = [f"₹{a.amount_inr}:{a.status}" for a in result.approvals]
    log.step("END", f"outcome={result.outcome} paid={result.paid_total_inr} approvals={approvals} "
                    f"otps={result.otps_requested} model_calls={model.calls}"
             + (f" error={result.error}" if result.error else ""))


def _install_stop_handlers():
    def stop(signum, frame):
        raise Stopped(signal.Signals(signum).name)
    try:
        return {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    except ValueError:  # not in the main thread (e.g. some test runners)
        return {}


def _restore_handlers(handlers):
    for sig, handler in handlers.items():
        signal.signal(sig, handler)


def _run(message, chat, shop_url, settings, model, journal=None, previous=None) -> RunResult:
    journal = journal or Journal.disabled()
    phone = str(chat.profile.get("phone", ""))
    if previous and previous.get("brief"):
        return _resume(previous, chat, shop_url, settings, model, journal, phone)

    brief = planner.understand(model, message)
    items = ", ".join(f"{i.quantity}× {i.description} [{i.search_term}]" for i in brief.items)
    log.step("PLAN", f"intent={brief.intent} items=[{items}] ({log.short(brief.reason, 60)})")
    request = RunRequest.from_brief(brief, shop_url, phone, settings.max_model_calls)

    if brief.intent not in ("purchase", "price_check"):
        chat.say("I can help you buy groceries on FreshCart or check their prices. "
                 "Could you tell me what you'd like to buy or price?")
        return RunResult(outcome="not_a_task")

    with Browser(shop_url, FRESHCART, headed=settings.headed, slow_mo_ms=settings.slow_mo_ms) as browser:
        browser.values["{PHONE}"] = phone
        nav = Navigator(model, browser, chat, phone, settings.max_nav_steps, headed=settings.headed)
        browser.goto("/")
        if not request.may_pay:
            return _price_check(nav, chat, brief.items)
        journal.save(phase="planned", brief=brief.model_dump(), items=[i.model_dump() for i in brief.items],
                     cart_version=0, approvals=[], pay_attempts=0)
        return _purchase(request, nav, browser, chat, model, settings, journal, brief.items)


# ── price check ──


def _price_check(nav, chat, items) -> RunResult:
    outcome = nav.run("FIND_PRICES", items)
    if outcome.status == "captcha":
        return _captcha_stop(chat, nav)
    decision = outcome.decision
    if decision is None:
        chat.say(f"I couldn't look that up on FreshCart ({outcome.detail}).")
        return RunResult(outcome="failed", error=outcome.detail, otps_requested=nav.otps_requested)
    lines = [f"{p.product_name}: ₹{p.price_inr}" for p in decision.prices_seen or []]
    missing = [items[i].description for i in decision.not_sold if 0 <= i < len(items)]
    text = "Here's what I found on FreshCart (I haven't bought anything):\n" + "\n".join(lines) if lines else ""
    if lines:
        text += "\n" + _delivery_line(decision.delivery_note, outcome.seen_text)
    if missing:
        text += ("\n" if text else "") + f"FreshCart doesn't seem to sell: {', '.join(missing)}."
    chat.say(text or "I couldn't find those items on FreshCart.")
    return RunResult(outcome="price_reported" if lines else "item_not_found", otps_requested=nav.otps_requested)


def _delivery_line(note: str | None, seen_text: list[str]) -> str:
    """Only repeats a delivery rule the shop actually showed: every number in the note must be on a page seen."""
    seen = "\n".join(seen_text)
    if note and all(number in seen for number in re.findall(r"\d+", note)) and re.search(r"\d", note):
        return f"Delivery, as the shop shows it: {note.strip()}"
    if note:
        log.step("PRICE", f"ignoring a delivery note not found on the pages seen: {log.short(note, 60)}")
    return "The shop doesn't show delivery charges before sign-in; any delivery fee appears at checkout."


# ── purchase ──


@dataclass
class CartCheck:
    status: str  # "ok", "not_sold", "captcha", "failed"
    cart: list[CartLineSeen] | None = None
    detail: str = ""
    not_sold: list[int] | None = None


def cart_problem(items: list[ItemRequest], cart: list[CartLineSeen] | None) -> str | None:
    """Code check of the model's cart reading against the request. None means the cart matches."""
    if cart is None:
        return "the cart lines were not reported; open the cart page and report every line"
    got, extra = defaultdict(int), []
    for line in cart:
        if line.item_index is None or not 0 <= line.item_index < len(items):
            extra.append(f"{line.name} × {line.quantity}")
        else:
            got[line.item_index] += line.quantity
    problems = [f"remove {name} (not requested)" for name in extra]
    for index, item in enumerate(items):
        if got[index] != item.quantity:
            problems.append(f"item {index} ({item.description}): cart has {got[index]}, wanted {item.quantity}")
    return "; ".join(problems) or None


def ensure_cart(nav, items, settings, first_goal="FILL_CART", problem=None) -> CartCheck:
    """Navigate until the model's cart reading matches the items (code check), with at most N fixes."""
    outcome = nav.run(first_goal, items, problem)
    for attempt in range(settings.max_cart_fixes + 1):
        if outcome.status == "captcha":
            return CartCheck("captcha", detail=outcome.detail)
        if outcome.status == "not_sold":
            return CartCheck("not_sold", not_sold=list(outcome.decision.not_sold),
                            detail=outcome.decision.note or "an item is not sold")
        if outcome.status != "reached":
            return CartCheck("failed", detail=outcome.detail or outcome.status)
        mismatch = cart_problem(items, outcome.decision.cart_seen)
        if mismatch is None:
            log.step("CART", "cart matches the request")
            return CartCheck("ok", cart=outcome.decision.cart_seen)
        log.step("CART", f"mismatch: {mismatch}")
        if attempt == settings.max_cart_fixes:
            return CartCheck("failed", cart=outcome.decision.cart_seen, detail=f"cart mismatch: {mismatch}")
        outcome = nav.run("FIX_CART", items, mismatch)
    return CartCheck("failed", detail="unreachable")


def summarize(cart: list[CartLineSeen] | None) -> str:
    if not cart:
        return "FreshCart order (I couldn't confirm the cart lines)."
    return "FreshCart order: " + ", ".join(f"{line.name} × {line.quantity}" for line in cart) + "."


def _describe(items: list[ItemRequest]) -> str:
    return ", ".join(f"{item.description} × {item.quantity}" for item in items)


def _captcha_stop(chat, nav) -> RunResult:
    chat.say("The shop is showing a CAPTCHA and it wasn't solved, so I stopped. I never solve those myself. "
             "Nothing was paid.")
    return RunResult(outcome="captcha", otps_requested=nav.otps_requested)


def _purchase(request, nav, browser, chat, model, settings, journal, items, ledger=None,
              announce_resume=False) -> RunResult:
    check = ensure_cart(nav, items, settings)
    if check.status == "captcha":
        return _captcha_stop(chat, nav)
    if check.status == "not_sold":
        missing = [items[i].description for i in check.not_sold or [] if 0 <= i < len(items)]
        seen = f" ({check.detail.rstrip('.')})" if check.detail and check.detail != "an item is not sold" else ""
        chat.say(f"FreshCart doesn't seem to sell {', '.join(missing) or 'one of those items'}{seen}, "
                 "so I haven't ordered anything. Tell me if you'd like something else from the shop instead.")
        return RunResult(outcome="item_not_found", otps_requested=nav.otps_requested)
    if check.status != "ok":
        chat.say(f"I couldn't get the cart to match what you asked for ({check.detail}), so I stopped. "
                 "Nothing was ordered.")
        return RunResult(outcome="failed", error=check.detail, otps_requested=nav.otps_requested)
    summary = summarize(check.cart)
    journal.save(phase="cart", summary=summary)

    reached = nav.run("REACH_CHECKOUT", items)
    if reached.status == "captcha":
        return _captcha_stop(chat, nav)
    if reached.status != "reached":
        chat.say(f"I couldn't get to the payment page ({reached.detail or reached.status}). Nothing was paid.")
        return RunResult(outcome="failed", error=reached.detail, otps_requested=nav.otps_requested)
    journal.save(phase="checkout")

    summary_holder, items_holder = {"summary": summary}, {"items": items}

    def apply_change(new_items: list[ItemRequest]) -> ChangeResult:
        before = summary_holder["summary"]
        log.step("CHANGE", f"changing the cart to: {_describe(new_items)}")
        result = ensure_cart(nav, new_items, settings, first_goal="FIX_CART",
                             problem=f"The shopper changed the order. The cart must contain exactly: "
                                     f"{_describe(new_items)}. Before the change it had: {before}")
        if result.status == "ok":
            summary_holder["summary"] = summarize(result.cart)
            message = f"Done, I changed the order. {summary_holder['summary']}"
            ok, kept = True, new_items
        else:
            if result.cart:
                summary_holder["summary"] = summarize(result.cart)
            reason = ("one of the items isn't sold here" if result.status == "not_sold"
                      else "the cart didn't end up as you asked")
            message = (f"I couldn't make that change ({reason}). "
                       f"Here's what is in the cart now: {summary_holder['summary']}")
            ok, kept = False, items_holder["items"]  # the request still stands as before; the total asked is the real one
        items_holder["items"] = kept
        nav.run("REACH_CHECKOUT", kept)  # if this fails, READ_TOTAL notices and returns to checkout
        return ChangeResult(ok, kept, summary_holder["summary"], message)

    flow = PaymentFlow(
        request, browser, chat,
        read_reply=lambda reply, amount, text, current: read_reply(model, reply, amount, summary_holder["summary"],
                                                                   text, current),
        reach_checkout=lambda: nav.run("REACH_CHECKOUT", items_holder["items"]).status == "reached",
        summary=summary, checkout_path=FRESHCART.checkout_path,
        limits=Limits(settings.max_pay_attempts, settings.max_checkout_returns, settings.max_payment_otps,
                      settings.payment_otp_reuse_seconds),
        apply_change=apply_change, journal=journal, ledger=ledger, items=items,
    )
    result = flow.run()
    result.otps_requested += nav.otps_requested
    return result


# ── resume after a crash (RESUME_RUNS=1 only) ──


def _resume(previous, chat, shop_url, settings, model, journal, phone) -> RunResult:
    brief = TaskBrief.model_validate(previous["brief"])
    items = [ItemRequest.model_validate(i) for i in previous.get("items") or previous["brief"]["items"]]
    request = RunRequest.from_brief(brief, shop_url, phone, settings.max_model_calls)
    log.step("RESUME", f"phase={previous.get('phase')} state={previous.get('state')} "
                       f"order={previous.get('order_url')} qr_sent={previous.get('qr_sent')} "
                       f"pay_in_flight={previous.get('pay_in_flight')}")
    chat.say("I'm picking up your earlier order where I left off.")

    if previous.get("qr_sent"):
        chat.say(f"That order is already placed and I sent you the payment QR for ₹{previous.get('paid_total')}.")
        return RunResult(outcome="paid", order_url=previous.get("order_url"), paid_total_inr=previous.get("paid_total"))

    with Browser(shop_url, FRESHCART, headed=settings.headed, slow_mo_ms=settings.slow_mo_ms) as browser:
        if previous.get("order_url"):
            return _resend_qr(previous, browser, chat, journal)
        if previous.get("pay_in_flight"):
            amount = previous["pay_in_flight"]
            log.step("RESUME", f"a ₹{amount} payment was in progress when the run stopped: outcome unknown")
            chat.say(f"When I stopped, a payment of ₹{amount} was in progress and I can't tell whether the order "
                     "went through (the shop has no order history I can check). To avoid paying twice I won't "
                     "try again. Please check with FreshCart before ordering again.")
            return RunResult(outcome="payment_unknown", error="payment in flight at crash")
        # Before Pay: the sign-in and cart lived in the old browser session, so rebuild both (new OTP).
        browser.values["{PHONE}"] = phone
        nav = Navigator(model, browser, chat, phone, settings.max_nav_steps, headed=settings.headed)
        browser.goto("/")
        records = [ApprovalRecord.model_validate(r) for r in previous.get("approvals") or []]
        ledger = ApprovalLedger.restored(records, int(previous.get("cart_version", 0)))
        return _purchase(request, nav, browser, chat, model, settings, journal, items, ledger=ledger)


def _resend_qr(previous, browser, chat, journal) -> RunResult:
    """The order exists: open its page (it needs no sign-in) and send its QR once."""
    amount = previous.get("paid_total")
    browser.open_url(previous["order_url"])
    if not browser.qr_visible() or not amount:
        chat.say("Your order was placed before I stopped, but I can't open its payment page now. "
                 "Please check with FreshCart; I won't pay again.")
        return RunResult(outcome="payment_unknown", order_url=previous["order_url"], error="order page not readable")
    chat.say(f"Your order for ₹{amount} was placed before I stopped. Here is the UPI QR to pay.")
    chat.send_payment_qr(browser.qr_png(), amount)
    journal.save(qr_sent=True)
    return RunResult(outcome="paid", order_url=previous["order_url"], paid_total_inr=amount)


if __name__ == "__main__":
    terminal = TerminalChat()
    run(terminal.ask("Hi! What can I do for you?"), terminal, SHOP_URL)
