# AI usage report

## Models and tools

| Tool | Used for |
|---|---|
| **Claude Code** (desktop app, model Claude Opus 5.5) | Reading the starter repo, laying out design options, the architecture, all the code and tests, running the tests and evals, and first drafts of these documents |
| **Gemini 3.5 Flash-Lite** (free tier) | The agent's runtime model: intent, navigation, reading approval replies. Not used to write anything |
| Playwright, pytest | The browser and the tests. No agent libraries (Browser Use, Stagehand) |

## How I worked with it

I ran it step by step, with a stop for my OK after each: (1) read the repo and explain it, including
traps; (2) 2–3 options with pros and cons for each big design choice, plus its pick; (3) the
architecture, schemas, state machine and test plan; (4) build file by file with tests, with three
checkpoints (all offline tests green before any model call; `buy_milk`; all 12 evals); (5) docs. My
first prompt set the fixed rules: keep `run()` as is, only the chat functions, no `/mock/*`, a model for
intent and replies, no keyword rules, only code can pay and only for the approved exact total, fresh
browser context, key in `.env`, free-tier pacing. The full conversation is attached as
`ai_chat_history` (exported from Claude Code).

## Main decisions, and where I changed the AI's proposal

| Topic | AI proposed | I decided | Why |
|---|---|---|---|
| Total check before paying | Cross-check four readings (data attribute, visible text, Pay button label, hidden form field) | Only `data-amount == expected_total` | Parsing labels is fragile; a formatting mismatch would stop a good run for nothing |
| Change requests ("make it 2", "other card") | Act on item and quantity changes, then ask for the new total | Round 1: don't act, offer the order as it is. Round 2: built, with the ledger keyed by (amount, cart version) so a changed cart is always asked again | Core first, then the extension once the core passed |
| Cart doesn't match the request | Stop and tell the user | Let the model fix it, then check again, at most 2 times | A double-click shouldn't end the run |
| Run journal | Small JSON file per run, resumed automatically | Round 1: in memory only. Round 2: built, but **opt-in** (`RESUME_RUNS=1`), marked done on every exit (exceptions, SIGTERM/SIGINT too), and a yes reused after a restart only for the same amount and cart within 10 minutes | A leftover journal must never be picked up by a normal run; tested with real process deaths |
| Screenshot fallback | Screenshots alongside text | Only when the navigator says `stuck`, once per goal | Keeps the free-tier cost of normal steps unchanged |
| CAPTCHA | (asked) | Pause and ask the user to solve it in a visible browser; stop if headless; never solve it | Solving it automatically is off limits |
| Limits | 25 model calls, 3 pay attempts | 40 and 4 | Hidden tests may combine failures; a correct run must not fail on a limit |
| Batches of actions | Implicit | Stop the batch as soon as the page changes, take a new snapshot | Old refs are invalid after a navigation |
| Price change on re-ask | Re-ask with the new amount only | Say "The total changed from ₹93 to ₹103" first | The user should notice the change before saying yes |

I agreed with its other picks: code-driven phases with model navigation, a text snapshot instead of
screenshots, a network guard, a per-amount approval ledger, and "model extracts the limit, code
compares".

## What the AI got wrong (caught by tests or by me)

- **Its own test helper had three bugs**: it matched the search textbox when it meant the Search button,
  counted each cart line twice (page text and a button's context), and assumed Remove takes away one
  unit (this shop removes the whole line). In two of these the agent's cart check correctly refused to
  go on, which is how they were found.
- **Snapshot labels used nested double quotes** (`"Search groceries (current value: "milk")"`), which made
  labels ambiguous. Changed to single quotes.
- **A guardrail test flagged the starter's docstring** for mentioning `/mock/*`. Rewritten to check code
  strings only.
- **It assumed the agent would always search.** The home page lists every product, so the model often
  adds straight from there. Harmless, but the call estimate was based on searching.
- **The first approval re-ask after a price change didn't mention the change.** The evals don't check
  this. It flagged it after reading the eval messages, and I asked for the fix.
- It also made claims I had removed from the design note because they weren't measured (a token-saving
  ratio and a line count).

## What I checked myself

Every eval failure would have been classified as logic, model or rate limit before any fix (there were
none: 12/12 public and 6/6 extra in round 1; 12/12 public and 9/9 extra in round 2, no rate limits). I read the logs of each scenario and the messages the fake user got,
not just the PASS lines.
