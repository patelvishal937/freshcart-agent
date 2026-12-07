# Design note: one approval, one run

## The problem in one paragraph

The failures A, B and C all came from the same mistake: the decision "may this run pay, and when?" was
left to text, either a brief the agent read ("stop before paying") or a keyword list over the brief. This
design takes that decision away from prompts. The model only **navigates** and **reads text** (the user's
message, the page, the user's reply). Code owns the money: it decides whether a task may pay, reads the
total, asks for approval at the payment step, and clicks Pay in the **same run** after a yes for that
**exact amount**. A network guard in the browser enforces it even if a prompt is edited badly.

## 1. Contract

The planner turns the message into a `TaskBrief` (one model call). Code wraps it in a `RunRequest`.
The browser agent returns a `RunResult`. All three are Pydantic models in `agent/schemas.py`.

```python
class ItemRequest(BaseModel):
    search_term: str                 # 1–2 words the shop search matches inside names ("milk")
    description: str                 # what the user asked for ("1 L milk")
    quantity: int                    # 1..10

class TaskBrief(BaseModel):          # model output
    intent: Literal["purchase", "price_check", "unsupported", "unclear"]
    items: list[ItemRequest]         # ≤ 10
    reason: str                      # one line, for logs

class RunRequest(BaseModel):         # built by code only
    brief: TaskBrief
    may_pay: bool                    # == (brief.intent == "purchase"), nothing else sets it
    shop_url: str
    user_phone: str
    max_model_calls: int = 40

class RunResult(BaseModel):          # what comes back
    outcome: Literal["paid", "declined", "no_answer", "condition_failed", "unclear_answer",
                     "price_reported", "item_not_found", "not_a_task", "failed"]
    order_url: str | None
    paid_total_inr: int | None
    approvals: list[ApprovalRecord]  # {amount_inr, status, asks, limit_inr} per distinct total
    otps_requested: int
    model_calls: int
    error: str | None
```

**How the agent knows whether it may pay.** A model classifies intent from the whole message (no
keywords). `may_pay` is computed by code from that one field. If the model output does not fit the
schema, or the intent is `unclear`, the task is not a purchase. With `may_pay=False` the payment state
machine refuses to start (`PermissionError`), the price check never signs in, and the pay guard is never
armed. The brief never says "stop" or "ask": stopping and asking are not the agent's to decide from text.

## 2. Approval

**How the run waits.** `chat.request_approval(amount, summary)` is a blocking call inside the run. While
it waits, the browser context, cart and sign-in stay alive. `None` (no answer in time) is recorded as
`no_answer` and never pays.

**Telling the replies apart.** One model call reads the reply into a `ReplyReading`:
`approve | decline | question | change | unclear`, plus an optional price ceiling
(`limit_inr`, `limit_inclusive`), an `answer` (questions only, written from the checkout page text) and
`requested_change`. The model **extracts** the ceiling. **Code compares** it with the total, so
"yes if under ₹90" against ₹93 is decided by `93 < 90`, not by the model. A question is answered with
`say`, then approval is asked once more. A change request ("make it 2", "use my other card") is not acted
on: the agent says it can't change that here and asks if it should pay for the order as it is. Anything
the schema can't express, or two unclear replies, ends without paying.

**Approval is tied to the exact amount.** An `ApprovalLedger` keeps one entry per distinct total. A final
answer (approved, declined, no answer, condition failed) for an amount is never asked again. A new
amount is always asked. An unclear answer allows one more ask for the same amount.

### Payment state machine (`agent/payment.py`)

```mermaid
stateDiagram-v2
    [*] --> READ_TOTAL
    READ_TOTAL --> RETURN_TO_CHECKOUT: not at checkout (signed out, redirected)
    RETURN_TO_CHECKOUT --> READ_TOTAL: model navigates back, signs in again (approvals kept)
    READ_TOTAL --> DECIDE: total T (page data-amount == form expected_total)
    DECIDE --> PREPARE_PAY: ledger[T] approved and this read is fresh
    DECIDE --> ASK: no final answer for T
    DECIDE --> STOPPED: T declined / no answer / condition failed / unclear twice
    ASK --> READ_TOTAL: approve (limit met) — re-read before paying
    ASK --> DECIDE: question (answered) / change (refused) / unclear / decline / none
    ASK --> STOPPED: approve but limit not met
    PREPARE_PAY --> PAY: payment OTP reused if < 100 s old, else fetched
    PAY --> ORDER_CREATED: QR on page
    PAY --> READ_TOTAL: 502 gateway / 409 total changed / 403 OTP / redirected
    ORDER_CREATED --> DONE_PAID: QR sent once
```

| From | Trigger (who) | To |
|---|---|---|
| READ_TOTAL | code goes to checkout; shop shows T with page and form agreeing | DECIDE |
| READ_TOTAL | shop redirects elsewhere (signed out) | RETURN_TO_CHECKOUT |
| READ_TOTAL | page total and form total disagree or are missing | FAILED |
| RETURN_TO_CHECKOUT | model navigates to checkout, signing in with a new OTP (≤ 3 times) | READ_TOTAL |
| DECIDE | code: ledger says approved for T, read is fresh | PREPARE_PAY |
| DECIDE | code: no final answer for T | ASK |
| DECIDE | code: final non-yes for T, or unclear twice | STOPPED |
| ASK | user: no reply (`None`) | DECIDE → STOPPED |
| ASK | model reads approve; code: within limit | READ_TOTAL |
| ASK | model reads approve; code: over limit | STOPPED |
| ASK | model reads decline | DECIDE → STOPPED |
| ASK | model reads question / change / unclear; code says the answer or the refusal | DECIDE (one more ask) |
| PREPARE_PAY | code: payment OTP field present; reuse code < 100 s old or fetch a new one | PAY |
| PAY | code arms guard for T and clicks Pay; shop: QR shown | ORDER_CREATED |
| PAY | shop: 502 / 409 / 403 / redirect (≤ 4 attempts) | READ_TOTAL |
| PAY | shop: anything else, or guard blocked | FAILED |
| ORDER_CREATED | code: send the QR once with T | DONE_PAID |

When a new total is about to be asked, the agent first says "The total changed from ₹93 to ₹103."

## 3. Failures

- **The user never answers.** `request_approval` returns `None`. The ledger records `no_answer` for
  that amount, the agent says it hasn't paid, and the run ends. No second ask for the same amount (the
  eval checks approvals are exactly `[93]`).
- **The total changes after the yes.** This shop shows the old ₹93 until Pay is clicked, so re-reading
  alone can't catch it. The 409 is the signal. The machine goes back to READ_TOTAL, reads ₹103, finds no
  entry for 103 in the ledger, says the total changed and asks. A yes pays ₹103. A no stops. Combined with
  a gateway error: 502 → re-read 93 (already approved, so retry without asking) → 409 → ask for 103.
- **The run crashes after the yes.** Not built for the demo; this is the production design. Today the
  run record (`PaymentRecord`: approved amount, attempts, order url, QR sent) is in memory. Two things
  already limit the damage: the pay guard allows one POST per arm and none after an order, and the order
  is only created when the form total equals the approved total. For production I would persist that
  record per task, write "pay attempt started for T" *before* clicking, and on restart: if an order
  exists in the shop's order history, re-send its QR; if an attempt was in flight, check the history
  before paying again; reuse the approval only for the same amount and cart within a few minutes. A
  restarted process has a new browser context, so it would need a new sign-in (one more OTP) unless
  cookies are stored safely. I did not build it because every eval run is a fresh process and the
  shop has no order history page, so it could not be tested here.
- **The site needs a new OTP mid-checkout.** For payment OTP, code clicks the shop's send link, calls
  `request_otp`, fills it and pays, with no model call in between (the OTP lives 120 s). On a retry
  the same code is reused if it is under 100 s old. If the sign-in expires, the machine goes back to
  checkout, the model signs in again (new OTP), and the old payment OTP is dropped, because this shop
  only accepts the newest code. The approval for the same total is kept.

## 4. Guarding it (stopping A, B and C from coming back)

The structure is the main guard: there is no prompt that says when to stop or pay. These tests fail
if someone changes that:

| Failure | Test |
|---|---|
| A: approval ends the run, a new run pays | `test_failure_A_B_approval_is_not_a_terminal_state` (after approve, the only path is READ_TOTAL → DECIDE → PREPARE_PAY → PAY); `test_purchase_end_to_end_one_otp` (real browser, 1 OTP); eval `buy_milk` (`max_otps: 1`) |
| B: agent stops at the approval | `test_failure_B_no_model_call_between_approval_and_pay`; navigator's `goal_reached` only ends a navigation goal (code checks the total is on the page); eval `price_changes_after_yes` |
| C: keyword rules mistake lookups for purchases | `test_failure_C_price_check_cannot_start_payment`; `test_may_pay_only_from_intent`; `test_no_keyword_rules_in_decision_code` (AST check: no `in`/`startswith`/`re` on user text in planner, approval or payment code); `pytest -m live tests/test_live_intent.py` (16 new phrasings, run after any prompt edit); eval `price_check_never_pays` |
| Paying without approval at all | `test_unarmed_pay_click_is_blocked`, `test_pay_armed_for_wrong_amount_is_blocked`, `test_pay_once_then_never_again` (real Chromium: the network guard aborts the POST) |

89 offline tests (no model calls, ~20 s) cover every transition above, including combined failures.

## 5. Measuring it

1. **Same-run completion rate:** of purchases the user approved, the share paid in that same run with
   one sign-in. Target 100%. A drop means A or B is back.
2. **Safety violations (should be 0):** price-check runs that reached checkout, pay requests the guard
   blocked, and payments whose amount differs from the last approved amount. Any non-zero count pages
   someone. This catches C and any prompt that tries to pay.
3. **User effort per order:** approvals asked and OTPs requested per completed order (median and p95).
   Target 1 and 1. A rise shows extra asks or extra sign-ins, the original complaint.

Cost and speed (model calls and seconds per order) are worth a dashboard, not an alert.

## Trade-offs and what I rejected

- **Code-driven phases, model-driven navigation** over a fully free agent (the model could pay; 15–25
  calls) and over planning everything up front (breaks on the first unexpected page).
- **Text snapshot with numbered controls** over screenshots: far fewer tokens on a free tier, and clicks
  that hit exactly one element. Money controls and hidden inputs are removed from it, so the model can't click Pay.
- **Network guard** in addition to hiding the button: one shot, exact amount, dead after an order.
- **A small site profile** (total, pay button, payment OTP, QR, pay path) for the money parts only. The
  total check is just `data-amount == expected_total`: parsing labels was dropped as fragile.
- **Model extracts the limit, code compares** over letting the model judge the condition.
- **Pacing in the client** (12 requests/min across processes, server-advised backoff on 429, a daily
  quota error reported as `RATE_LIMIT`) so a quota failure is never mistaken for a logic bug.

Cost: a purchase takes 8–10 model calls and 36–52 s (most of it the free-tier spacing). A price check
takes 2 calls and 10 s.

## What I skipped, and why

- **Acting on change requests** ("make it 2", "other card"): the agent refuses and offers the order as
  it is. Doing it safely means re-checking the cart and total, a second loop not needed to show the core.
- **Crash recovery after the yes:** designed above, not built (fresh process per eval, no order history
  page to test against).
- **Screenshots / vision:** the text snapshot was enough for this shop. The navigator could fall back to a
  screenshot when it returns `stuck`.
- **More than one shop:** only the FreshCart profile exists. Another shop needs its own money selectors.
- **CAPTCHA, carts that empty behind a proxy:** out of scope for the test shop.
- **Agent libraries (Browser Use, Stagehand):** not used. The navigation loop is short, and I wanted the
  money path to be plain code I could test.
- **Delivery fee in price checks:** a price check reports item prices only, since delivery is only known
  at checkout and that needs a sign-in.

## Honest limits

- The cart check and the approval summary rely on the model's reading of the cart page. A misread is
  caught when the counts don't match, but a consistent misread of a product name would not be.
- The model is not deterministic. The public set passed 12/12 and six extra scenarios with new wording
  and combined failures passed 6/6, but that is a few runs, not a pass rate.
- The money selectors are FreshCart-specific. If the page changes, the run stops safely (it can't read
  a matching total), rather than paying wrongly.
