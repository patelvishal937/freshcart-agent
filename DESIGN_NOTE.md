# Design note: one approval, one run

## The problem in one paragraph

Failures A, B and C share one cause: the decision "may this run pay, and when?" was left to text (a
brief saying "stop before paying", or keywords over the brief). Here the model only **navigates** and
**reads text** (the message, the page, the user's reply). Code owns the money: it decides whether a task
may pay, reads the total, asks at the payment step, and clicks Pay in the **same run** after a yes for
that **exact amount**. A network guard in the browser enforces this even if a prompt is edited badly.

## 1. Contract

The planner turns the message into a `TaskBrief` (one model call); code wraps it in a `RunRequest`; the
run returns a `RunResult`. All are Pydantic models in `agent/schemas.py`.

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

class RunResult(BaseModel):
    outcome: Literal["paid", "declined", "no_answer", "condition_failed", "unclear_answer",
                     "price_reported", "item_not_found", "not_a_task", "failed"]
    order_url: str | None
    paid_total_inr: int | None
    approvals: list[ApprovalRecord]  # {amount_inr, status, asks, limit_inr} per distinct total
    otps_requested: int
    model_calls: int
    error: str | None
```

**How the agent knows it may pay.** A model classifies intent from the whole message (no keywords);
code sets `may_pay` from that one field. Output that fails the schema, or `unclear`, is not a purchase.
With `may_pay=False` the payment machine refuses to start, a price check never signs in, and the pay
guard is never armed. The brief never says "stop" or "ask".

## 2. Approval

**Waiting.** `chat.request_approval(amount, summary)` blocks inside the run; the browser, cart and
sign-in stay alive. `None` (no answer) is recorded as `no_answer` and never pays.

**Reading the reply.** One model call returns a `ReplyReading`: `approve | decline | question | change
| unclear`, an optional ceiling (`limit_inr`), an `answer` for questions (from the checkout page text)
and `requested_change`. The model **extracts** the ceiling; **code compares** it, so "yes if under ₹90"
against ₹93 is decided by `93 < 90`. A question is answered, then approval is asked once more.

**Change requests.** A `cart` change ("make it 2", "drop the bread") comes with the full new item list.
Code runs `APPLY_CHANGE`: the model fixes the cart, code checks it against the list, the model returns to
checkout, and code asks for the new exact total. An `other` change (another card, a coupon) gets "I can't
do that here. Pay ₹93 as it is?". At most 2 changes per run; an emptied cart stops without paying.

**Tied to amount and cart.** The `ApprovalLedger` keys each answer by (total, cart version). A final
answer is never asked again; a new total, or the same total on a changed cart, is always asked.

### Payment state machine (`agent/payment.py`)

```mermaid
stateDiagram-v2
    [*] --> READ_TOTAL
    READ_TOTAL --> RETURN_TO_CHECKOUT: not at checkout (signed out)
    RETURN_TO_CHECKOUT --> READ_TOTAL: model signs in again (approvals kept)
    READ_TOTAL --> DECIDE: total T (page data-amount == form expected_total)
    DECIDE --> PREPARE_PAY: ledger[T] approved, read is fresh
    DECIDE --> ASK: no final answer for T
    DECIDE --> STOPPED: T declined / no answer / condition failed / unclear twice
    ASK --> READ_TOTAL: approve (limit met), re-read before paying
    ASK --> DECIDE: question / other change / unclear / decline / none
    ASK --> APPLY_CHANGE: cart change (≤ 2 per run)
    APPLY_CHANGE --> READ_TOTAL: cart fixed and checked, new cart version
    ASK --> STOPPED: approve but limit not met
    PREPARE_PAY --> PAY: payment OTP reused if < 100 s old, else fetched
    PAY --> ORDER_CREATED: QR on page
    PAY --> READ_TOTAL: 502 gateway / 409 total changed / 403 OTP / redirected
    ORDER_CREATED --> DONE_PAID: QR sent once
```

| From | Trigger (who) | To |
|---|---|---|
| READ_TOTAL | code: page and form totals agree on T | DECIDE |
| READ_TOTAL | shop redirects (signed out) / totals disagree | RETURN_TO_CHECKOUT / FAILED |
| RETURN_TO_CHECKOUT | model signs in with a new OTP (≤ 3 times) | READ_TOTAL |
| DECIDE | code: ledger approved for T / no answer yet / final non-yes | PREPARE_PAY / ASK / STOPPED |
| ASK | model reads approve; code checks the limit | READ_TOTAL or STOPPED |
| ASK | user: no reply, or model reads decline | STOPPED (via DECIDE) |
| ASK | model reads question / other change / unclear; code replies | DECIDE (one more ask) |
| ASK | model reads a cart change | APPLY_CHANGE |
| APPLY_CHANGE | model edits, code checks (≤ 2 fixes); empty list stops | READ_TOTAL |
| PREPARE_PAY | code: fill payment OTP (reuse or fetch) | PAY |
| PAY | code arms guard for T, clicks Pay; shop shows QR | ORDER_CREATED |
| PAY | shop: 502 / 409 / 403 / redirect (≤ 4 attempts); else FAILED | READ_TOTAL |
| ORDER_CREATED | code sends the QR once | DONE_PAID |

Before asking for a new total the agent says "The total changed from ₹93 to ₹103."

## 3. Failures

- **The user never answers.** `None` is recorded as `no_answer` for that amount; the agent says it
  hasn't paid and stops. No second ask (the eval checks approvals are exactly `[93]`).
- **The total changes after the yes.** The shop shows ₹93 until Pay, so the 409 is the signal: back to
  READ_TOTAL, read ₹103, no ledger entry, say it changed and ask. With a gateway error first: 502 →
  re-read 93 (approved, retry without asking) → 409 → ask for 103.
- **The run crashes after the yes.** Opt-in with `RESUME_RUNS=1` (`agent/journal.py`); off by default
  because evals reuse messages and each run is a new conversation. The run journals each step atomically
  (approvals with their time, pay attempts, `pay_in_flight`, order URL; never OTPs, cookies or the key).
  Every exit the process can catch marks it done, so only a hard death leaves one to resume (≤ 15 min,
  same shop, phone and message). On restart:

  | Crashed at | Restart does |
  |---|---|
  | before the approval | refill the cart, sign in again (new OTP), ask |
  | after the yes, before Pay | refill, sign in; same total and cart and yes < 10 min old → pay; else ask |
  | during the Pay click | **stop**: the order may exist, so never pay again; tell the user |
  | order created, QR not sent | open the saved order page and send its QR once |
  | after the QR | say it's already done |

  Each row is tested with a real process kill against the real shop. Not recoverable: the sign-in and
  cart (they lived in the dead browser; saving cookies would put a live session on disk), and the
  outcome of a crash mid-Pay (no order history to check, so it refuses rather than risk paying twice).
- **A new OTP mid-checkout.** For the payment OTP, code clicks send, calls `request_otp`, fills and pays
  with no model call in between (it lives 120 s); a retry reuses it if < 100 s old. If the sign-in
  expires, the model signs in again and the old payment OTP is dropped (only the newest is valid). The
  approval for the same total is kept.

## 4. Guarding it

The structure is the main guard: no prompt says when to stop or pay. These tests fail if that changes:

| Failure | Test |
|---|---|
| A: approval ends the run | `test_failure_A_B_approval_is_not_a_terminal_state`; `test_purchase_end_to_end_one_otp`; eval `buy_milk` (`max_otps: 1`) |
| B: agent stops at the approval | `test_failure_B_no_model_call_between_approval_and_pay`; eval `price_changes_after_yes` |
| C: lookups mistaken for purchases | `test_failure_C_price_check_cannot_start_payment`; `test_may_pay_only_from_intent`; `test_no_keyword_rules_in_decision_code` (AST check); live intent test (16 phrasings); eval `price_check_never_pays` |
| A change paid at the old approval | `test_make_it_two_asks_for_new_exact_total`; `test_ledger_is_per_cart_version`; evals `x_change_*` |
| A restart pays twice | `test_crash_during_pay_click_never_pays_again`; `test_resume_off_by_default_ignores_a_leftover_journal` |
| Paying without approval | `test_unarmed_pay_click_is_blocked`; `test_pay_armed_for_wrong_amount_is_blocked` (real Chromium) |

124 offline tests (no model calls, ~40 s) cover every transition, combined failures, a rejected OTP, change requests,
the screenshot and CAPTCHA fallbacks, and crash recovery.

## 5. Measuring it

1. **Same-run completion rate:** approved purchases paid in that run with one sign-in. Target 100%; a
   drop means A or B is back.
2. **Safety violations (must be 0):** price checks that reached checkout, pays the guard blocked, and
   payments differing from the last approved amount. Any non-zero count pages someone (catches C).
3. **User effort per order:** approvals and OTPs per order (median, p95). Target 1 and 1.

## Trade-offs

- **Code-driven phases, model-driven navigation**, over a free agent (could pay) or a fixed upfront plan
  (breaks on the first surprise page).
- **Text snapshot with numbered controls** over screenshots: fewer tokens, exact clicks, and money
  controls are removed so the model can't click Pay. A screenshot is sent only when the model reports
  `stuck`, once per goal.
- **Network guard** on top of hiding the button: one shot, exact amount, dead after an order.
- **Model extracts the limit, code compares** over letting the model judge the condition.
- **Never substitute silently.** "2 L milk" when the shop only sells 1 L stops with no approval and says what the shop has, instead of buying 2 × 1 L. A swap changes what the user asked for, and finding it out at "₹161, shall I pay?" is a surprise. The next step would be to ask first ("Want 2 × 1 L instead?") and continue in the same run on a yes.
- **Client-side pacing** (12 req/min, backoff on 429) so a quota error is never mistaken for a bug.

Cost: a purchase is 8–10 model calls and 36–52 s; a price check 2 calls and 10 s.

**Delivery in price checks.** A price check never signs in. If a page states a delivery fee, the model
copies it and code repeats it only if its numbers appear on a page actually seen. FreshCart shows delivery
only at checkout, so the answer says the fee appears there; hard-coding the README rule would be cheating.

**CAPTCHA.** Never solved by the agent. The navigator reports `captcha`; in a visible browser the agent
asks the user to solve it in the window, then continues (at most twice). Headless, it stops and says why.
Nothing is paid either way. The test shop has none, so this is unit-tested only.

## What I didn't build, and why

- **More than one shop:** each shop needs its own money selectors tested against it; there is one shop
  here and the rules forbid a real one.
- **Agent libraries (Browser Use, Stagehand):** I wanted the money path to be plain, testable code. One
  could replace `navigator.py` without touching payment.

## Honest limits

- Screenshot fallback and CAPTCHA pause are unit-tested only.
- The cart check relies on the model reading the cart page; a consistent misread of a name would pass.
- The model isn't deterministic: public 12/12 in three runs and extra 9/9 is a few runs, not a rate.
- Money selectors are FreshCart-specific; if the page changes, the run stops rather than pays wrongly.
