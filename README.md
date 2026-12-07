# FreshCart agent: one approval, one run

An agent that buys groceries on FreshCart (a local test shop) with a real Chromium browser. It signs in
with an OTP, finds the items, reaches checkout, asks you to approve the exact total, and on a yes pays
in the same run. A price check can never pay. During approval you can change the cart ("make it 2",
"remove the bread"); it updates the cart and asks again for the new exact total. Design and answers to the five questions:
[DESIGN_NOTE.md](DESIGN_NOTE.md). How AI was used: [AI_USAGE.md](AI_USAGE.md).

## Run it (Python 3.11+, tested on 3.13, macOS or Linux)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt && playwright install chromium
cp .env.example .env        # then put your GEMINI_API_KEY in .env
pytest                      # 124 offline tests, no model calls
python -m evals.run         # the 12 public scenarios -> eval_results.json
```

**Watch it and play the user yourself** (two terminals):

```bash
python -m shop.app                    # terminal 1: the shop on http://127.0.0.1:5050
HEADED=1 python -m agent.main         # terminal 2: visible browser with slow-mo; you type the replies
```

The OTP is in http://127.0.0.1:5050/mock/sms (you read it like an SMS; the agent never calls `/mock/*`).
To try a failure, turn on a chaos switch first, for example
`curl -X POST localhost:5050/mock/chaos -H 'Content-Type: application/json' -d '{"price_bump": true}'`.

Extra scenarios with new wording and combined failures: `python -m evals.run --scenarios evals/scenarios_extra.json --out logs/eval_extra.json`
(nine scenarios, three of them change requests).
Live prompt regression (about 24 model calls): `pytest -m live`.

## Settings (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | (none) | Required. Never logged, never in the repo (`.env` is git-ignored). |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | The model for all three prompts. |
| `LLM_RPM` | `10` | Calls per minute, shared by every agent process (free-tier pacing). |
| `HEADED` / `SLOW_MO_MS` | `0` / `300` | Show the browser and slow it down. |
| `MAX_MODEL_CALLS`, `MAX_PAY_ATTEMPTS` | `40`, `4` | Per-run limits. |
| `RESUME_RUNS` | `0` | `1` turns on crash recovery: an unfinished run for the same message (< 15 min old) is resumed from `.cache/runs/`. Off, a leftover journal is never read. |

## Reading the log

One line per step, on stderr and in `logs/run-<time>.log`:

```
10:10:23 NAV    step 3 need_otp: Filling OTP to sign in and reach checkout.
10:10:23 OTP    asking the user for the sign-in OTP
10:10:23 PAY    → ASK                no final answer for ₹93 yet
10:10:28 LLM    #8/40 reply ok 0.7s
10:10:28 PAY    → PREPARE_PAY        ₹93 already approved
10:10:28 PAY    attempt 1 ₹93 → order_created (HTTP 302)
10:10:28 END    outcome=paid paid=93 approvals=['₹93:approved'] otps=1 model_calls=8
```

`LLM ... RATE_LIMIT` lines mean the free-tier quota, not a logic problem.

## Code map

| File | What it does |
|---|---|
| `agent/main.py` | `run(message, chat, shop_url)`: understand → price check, or fill cart → check cart → checkout → payment |
| `agent/planner.py` | Message → `TaskBrief` (model). Code sets `may_pay` from the intent |
| `agent/navigator.py` | Model-driven clicks and fills toward one goal; fetches OTPs the moment the page asks |
| `agent/snapshot.py` | Page → text plus numbered controls, with money controls and hidden inputs removed |
| `agent/browser.py` | Fresh Playwright context; runs actions; money reads; the network pay guard |
| `agent/site_profile.py` | FreshCart's money selectors and how a pay response is read |
| `agent/payment.py` | The payment state machine (approval per exact amount, retries, sign-in again, QR once) |
| `agent/approval.py` | Model reads the reply; code compares limits; the ledger per (amount, cart version) |
| `agent/journal.py` | Opt-in crash-recovery journal (atomic writes, no secrets, marked done on every exit) |
| `agent/llm.py` | Gemini client: structured output, pacing, 429 backoff, call budget |
| `agent/prompts.py` | The three prompts |
| `agent/schemas.py` | All Pydantic schemas |
| `evals/scenarios_extra.json` | Nine extra scenarios (ours, not the public set) |

The starter's shop, chat and eval runner (`shop/`, `chat.py`, `evals/run.py`) are unchanged.
