"""Your agent starts here. Keep `run`'s signature: the eval runner calls it.

One run does the whole job: understand -> (price check | fill cart -> verify cart -> reach checkout ->
payment state machine). Approval happens inside the payment state machine, so a yes pays in this run.
"""

import sys
import traceback
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent import log, planner  # noqa: E402
from agent.approval import read_reply  # noqa: E402
from agent.browser import Browser  # noqa: E402
from agent.config import load_settings  # noqa: E402
from agent.llm import BudgetExceeded, GeminiModel, LLMError, RateLimited  # noqa: E402
from agent.navigator import Navigator  # noqa: E402
from agent.payment import Limits, PaymentFlow  # noqa: E402
from agent.schemas import CartLineSeen, ItemRequest, RunRequest, RunResult  # noqa: E402
from agent.site_profile import FRESHCART  # noqa: E402
from chat import SHOP_URL, TerminalChat  # noqa: E402


def run(message, chat, shop_url):
    """Handle one user message end to end: plan, browse, ask, pay. Return when the task is done.

    message:  what the user typed, e.g. "Order 1 L milk".
    chat:     talk to the user only through chat.say / ask / request_otp / request_approval / send_payment_qr.
              chat.profile holds what you already know about the user (name, phone).
    shop_url: the shop's base URL. Never call its /mock/* endpoints from the agent.
    """
    settings = load_settings()
    log_file = log.setup(settings.log_dir)
    log.step("START", f"message: {log.short(message, 100)!r}" + (f"  (log: {log_file})" if log_file else ""))
    if not (message or "").strip():
        chat.say("I didn't get a message. Tell me what to buy or price on FreshCart.")
        return
    model = None
    try:
        model = GeminiModel(settings)
        result = _run(message, chat, shop_url, settings, model)
    except (RateLimited, BudgetExceeded) as error:
        log.step("END", f"RATE_LIMIT/BUDGET, not a logic failure: {error}")
        chat.say("I hit my AI usage limit before finishing, so I stopped. Nothing was paid.")
        return
    except LLMError as error:
        log.step("END", f"model unavailable: {error}")
        chat.say("I can't reach my AI model right now, so I stopped. Nothing was paid.")
        return
    except Exception:
        log.step("CRASH", traceback.format_exc().replace("\n", " | "))
        chat.say("Something went wrong on my side, so I stopped. Nothing was paid.")
        return
    approvals = [f"₹{a.amount_inr}:{a.status}" for a in result.approvals]
    log.step("END", f"outcome={result.outcome} paid={result.paid_total_inr} approvals={approvals} "
                    f"otps={result.otps_requested} model_calls={model.calls}"
             + (f" error={result.error}" if result.error else ""))


def _run(message, chat, shop_url, settings, model) -> RunResult:
    brief = planner.understand(model, message)
    items = ", ".join(f"{i.quantity}× {i.description} [{i.search_term}]" for i in brief.items)
    log.step("PLAN", f"intent={brief.intent} items=[{items}] ({log.short(brief.reason, 60)})")
    phone = str(chat.profile.get("phone", ""))
    request = RunRequest.from_brief(brief, shop_url, phone, settings.max_model_calls)

    if brief.intent not in ("purchase", "price_check"):
        chat.say("I can help you buy groceries on FreshCart or check their prices. "
                 "Could you tell me what you'd like to buy or price?")
        return RunResult(outcome="not_a_task")

    with Browser(shop_url, FRESHCART, headed=settings.headed, slow_mo_ms=settings.slow_mo_ms) as browser:
        browser.values["{PHONE}"] = phone
        nav = Navigator(model, browser, chat, phone, settings.max_nav_steps)
        browser.goto("/")
        if not request.may_pay:
            return _price_check(nav, chat, brief.items)
        return _purchase(request, nav, browser, chat, model, settings)


def _price_check(nav, chat, items) -> RunResult:
    outcome = nav.run("FIND_PRICES", items)
    decision = outcome.decision
    if decision is None:
        chat.say(f"I couldn't look that up on FreshCart ({outcome.detail}).")
        return RunResult(outcome="failed", error=outcome.detail, otps_requested=nav.otps_requested)
    lines = [f"{p.product_name}: ₹{p.price_inr}" for p in decision.prices_seen or []]
    missing = [items[i].description for i in decision.not_sold if 0 <= i < len(items)]
    text = "Here's what I found on FreshCart (I haven't bought anything):\n" + "\n".join(lines) if lines else ""
    if missing:
        text += ("\n" if text else "") + f"FreshCart doesn't seem to sell: {', '.join(missing)}."
    chat.say(text or "I couldn't find those items on FreshCart.")
    return RunResult(outcome="price_reported" if lines else "item_not_found", otps_requested=nav.otps_requested)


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


def _purchase(request, nav, browser, chat, model, settings) -> RunResult:
    items = request.brief.items
    outcome = nav.run("FILL_CART", items)
    for attempt in range(settings.max_cart_fixes + 1):
        if outcome.status == "not_sold":
            missing = [items[i].description for i in outcome.decision.not_sold if 0 <= i < len(items)]
            what = ", ".join(missing) or "one of those items"
            chat.say(f"FreshCart doesn't seem to sell {what}, so I haven't ordered anything.")
            return RunResult(outcome="item_not_found", otps_requested=nav.otps_requested)
        if outcome.status != "reached":
            chat.say(f"I couldn't fill the cart ({outcome.detail or outcome.status}). Nothing was ordered.")
            return RunResult(outcome="failed", error=outcome.detail, otps_requested=nav.otps_requested)
        problem = cart_problem(items, outcome.decision.cart_seen)
        if problem is None:
            log.step("CART", "cart matches the request")
            break
        log.step("CART", f"mismatch: {problem}")
        if attempt == settings.max_cart_fixes:
            chat.say("I couldn't get the cart to match what you asked for, so I stopped. Nothing was ordered.")
            return RunResult(outcome="failed", error=f"cart mismatch: {problem}", otps_requested=nav.otps_requested)
        outcome = nav.run("FIX_CART", items, problem)

    cart = outcome.decision.cart_seen
    summary = "FreshCart order: " + ", ".join(f"{line.name} × {line.quantity}" for line in cart) + "."

    reached = nav.run("REACH_CHECKOUT", items)
    if reached.status != "reached":
        chat.say(f"I couldn't get to the payment page ({reached.detail or reached.status}). Nothing was paid.")
        return RunResult(outcome="failed", error=reached.detail, otps_requested=nav.otps_requested)

    flow = PaymentFlow(
        request, browser, chat,
        read_reply=lambda reply, amount, text: read_reply(model, reply, amount, summary, text),
        reach_checkout=lambda: nav.run("REACH_CHECKOUT", items).status == "reached",
        summary=summary, checkout_path=FRESHCART.checkout_path,
        limits=Limits(settings.max_pay_attempts, settings.max_checkout_returns, settings.max_payment_otps,
                      settings.payment_otp_reuse_seconds),
    )
    result = flow.run()
    result.otps_requested += nav.otps_requested
    return result


if __name__ == "__main__":
    terminal = TerminalChat()
    run(terminal.ask("Hi! What can I do for you?"), terminal, SHOP_URL)
