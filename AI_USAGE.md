# AI usage report

## What I used

- **Claude Code** (desktop app, Claude Opus 5.5): to understand the starter repo, compare design options,
  plan the architecture, write the code and tests, run the evals, and draft the docs.
- **Gemini 3.5 Flash-Lite** (free tier): this is the agent's model at runtime. It reads intent, navigates
  the shop and reads the user's replies. I didn't use it to write anything.
- **Playwright and pytest** for the browser and tests. No agent libraries.

## How I worked

I didn't let it write everything in one go. I split the work into steps and checked each one before
moving on:

1. Read the repo and explain how the shop works, including the traps.
2. For each big decision, give me 2–3 options with pros and cons. I picked.
3. Architecture: schemas, payment state machine, test plan.
4. Build file by file, with tests. Three checkpoints: all offline tests green before any model call,
   then `buy_milk`, then all 12 evals.
5. Docs.

In my first prompt I fixed the rules it must follow: keep `run()` as it is, use only the chat functions,
never call `/mock/*`, use a model for intent and replies (no keyword lists), only code can pay and only
for the exact approved total, a fresh browser per run, the key only in `.env`, and pacing for the free
tier.

I first built the core flow and got all evals passing. Then I added change requests, crash recovery,
the screenshot fallback, the delivery note and the CAPTCHA pause, because I didn't want to leave them
in a "skipped" list.

The chat history is shared along with this submission.

## Where I changed its proposal

| Topic | It proposed | I went with | Why |
|---|---|---|---|
| Checking the total before paying | Compare four readings (data attribute, visible text, button label, hidden field) | Only `data-amount == expected_total` | Parsing labels breaks easily, and a small format difference would stop a good run |
| Change requests ("make it 2") | Change the cart, then ask for the new total | Same, but approvals are keyed by amount **and** cart version | If the cart changed, the user must be asked again, even for the same amount |
| Cart doesn't match the request | Stop and tell the user | Let the model fix it and check again, max 2 times | A double click shouldn't kill the whole run |
| Crash recovery | Save a journal and resume automatically | Resume only when `RESUME_RUNS=1`, mark the journal done on every exit, reuse a yes only for the same amount and cart within 10 minutes | The evals reuse the same message, so an old journal must never leak into a normal run |
| Screenshots | Send them with the text | Only when the model says it's stuck, once per goal | Keeps normal steps cheap on the free tier |
| CAPTCHA | (I asked) | Ask the user to solve it in the browser; stop if headless | The agent should never solve a CAPTCHA itself |
| Limits | 25 model calls, 3 pay attempts | 40 and 4 | Hidden tests may combine failures; a correct run shouldn't fail on a limit |
| Price change message | Just ask for the new amount | Say "The total changed from ₹93 to ₹103" first | The user should notice the change before saying yes |

I agreed with the rest: code controls the payment phases and the model only navigates, a text snapshot
instead of screenshots, a network guard on the Pay request, an approval ledger per amount, and "the
model extracts the limit, code compares it".

## What it got wrong

- Its test helper had three bugs: it clicked the search box instead of the Search button, counted each
  cart line twice, and assumed Remove takes away one unit (this shop removes the whole line). The
  agent's own cart check refused to continue in two of these, which is how we found them.
- Snapshot labels had nested double quotes, which made them confusing. Changed to single quotes.
- A guard test flagged the starter's docstring just for mentioning `/mock/*`. Fixed it to check only code.
- It assumed the agent would always search, but the home page already lists every product, so the
  model often adds from there. Not a bug, but its call estimate was off.
- After a price change, the first re-ask didn't mention the change. The evals don't check this, but I
  asked for the fix.
- It wrote numbers in the design note that we never measured (a token saving and a line count). I
  removed them.

## What I checked myself

For any eval failure, I wanted to know first whether it was a logic bug, a model mistake or a rate limit,
before fixing anything. In the end nothing failed: 12/12 public and 9/9 extra scenarios, with no rate
limits. I read the logs and the messages the fake user got for each scenario, not just the PASS lines.
