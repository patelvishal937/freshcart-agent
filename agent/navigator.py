"""Model-driven navigation toward one goal at a time. The model picks clicks and fills; code runs them.

Code decides when REACH_CHECKOUT is done (the total is on the page), and goal_reached only ends a
navigation goal, never the run. OTPs are fetched by code the moment the page asks for one, with no
model call in between, and the model only ever sees the {OTP} placeholder.

Two fallbacks:
- stuck: once per goal, the model is asked again with a screenshot of the page;
- captcha: never solved by the agent. In a visible browser the shopper is asked to solve it (at most twice);
  in a headless run there is no window to solve it in, so navigation stops.
"""

from dataclasses import dataclass, field
from typing import Literal

from agent import log, prompts
from agent.llm import BadOutput, Model
from agent.schemas import ItemRequest, NavDecision

Goal = Literal["FIND_PRICES", "FILL_CART", "FIX_CART", "REACH_CHECKOUT"]
HISTORY_LINES = 8
MAX_CAPTCHA_ASKS = 2
MAX_SIGNIN_RESTARTS = 2  # a rejected or vanished code: reopen sign-in at most this often, then stop


@dataclass
class NavOutcome:
    status: Literal["reached", "not_sold", "stuck", "captcha", "step_limit"]
    decision: NavDecision | None = None
    detail: str = ""
    seen_text: list[str] = field(default_factory=list)  # page texts seen during this goal (for checking claims)


class Navigator:
    def __init__(self, model: Model, browser, chat, phone: str, max_steps: int, headed: bool = False):
        self.model, self.browser, self.chat, self.phone = model, browser, chat, phone
        self.max_steps, self.headed = max_steps, headed
        self.otps_requested = 0
        self.captcha_asks = 0
        self.signin_restarts = 0
        self.phone_filled = False
        self.phone_submitted = False  # an OTP can only be waiting after the phone number was sent

    def run(self, goal: Goal, items: list[ItemRequest], problem: str | None = None) -> NavOutcome:
        history: list[str] = []
        seen: list[str] = []
        screenshot_used = False
        log.step("NAV", f"goal {goal}" + (f" (fix: {log.short(problem, 70)})" if problem else ""))
        for step in range(1, self.max_steps + 1):
            if goal == "REACH_CHECKOUT" and self.browser.at_checkout():
                log.step("NAV", "at checkout (total is on the page)")
                return NavOutcome("reached", seen_text=seen)
            snap = self.browser.snapshot()
            seen.append(snap.text)
            prompt = self._prompt(goal, items, problem, history, snap.render())
            decision = self._decide(prompt)
            log.step("NAV", f"step {step} {decision.status}: {log.short(decision.note, 80)}")

            if decision.status == "stuck" and not screenshot_used:
                screenshot_used = True
                log.step("NAV", "stuck: asking once more with a screenshot of the page")
                retry = (f"{prompt}\n\nYou said you were stuck: \"{decision.note}\". A screenshot of the current page "
                         "is attached. Look at it and try again.")
                decision = self._decide(retry, images=[("image/jpeg", self.browser.screenshot())])
                log.step("NAV", f"step {step} (with screenshot) {decision.status}: {log.short(decision.note, 70)}")

            if decision.status == "captcha":
                if not self._captcha_solved_by_user():
                    return NavOutcome("captcha", decision, "the shop showed a CAPTCHA", seen)
                history.append(f"step {step}: a CAPTCHA was shown; the shopper says they handled it")
                continue
            if decision.status == "goal_reached":
                if goal == "REACH_CHECKOUT":
                    history.append(f"step {step}: you said goal_reached, but this is not the payment summary page")
                    continue
                return NavOutcome("reached", decision, seen_text=seen)
            if decision.status == "item_not_sold":
                return NavOutcome("not_sold", decision, seen_text=seen)
            if decision.status == "stuck":
                return NavOutcome("stuck", decision, decision.note, seen)

            results = self._act(decision)
            for line in results:
                log.step("ACT", line)
            if self.signin_restarts > MAX_SIGNIN_RESTARTS:
                return NavOutcome("stuck", decision, "the sign-in code kept failing", seen)
            history.append(f"step {step}: " + ("; ".join(results) if results else "no actions were given"))
        return NavOutcome("step_limit", None, f"{goal} not done in {self.max_steps} steps", seen)

    def _prompt(self, goal, items, problem, history, page) -> str:
        lines = [f"Goal: {goal}", "Requested items:"]
        lines += [f"  {i}: {item.description} (search: \"{item.search_term}\"), quantity {item.quantity}"
                  for i, item in enumerate(items)]
        if problem:
            lines.append(f"Problem to fix: {problem}")
        lines.append("What happened so far:")
        lines += [f"  {h}" for h in history[-HISTORY_LINES:]] or ["  (nothing yet)"]
        lines += ["", "Current page:", page]
        return "\n".join(lines)

    def _decide(self, prompt, images=None) -> NavDecision:
        try:
            return self.model.ask("navigate", prompts.NAVIGATOR, prompt, NavDecision, images=images)
        except BadOutput as error:
            return NavDecision(status="stuck", note=f"unusable model output: {error}")

    def _captcha_solved_by_user(self) -> bool:
        """Never solves a CAPTCHA. Asks the shopper to do it in the visible browser window."""
        if not self.headed:
            log.step("NAV", "CAPTCHA shown and the browser is headless: nobody can solve it, stopping")
            return False
        if self.captcha_asks >= MAX_CAPTCHA_ASKS:
            log.step("NAV", "CAPTCHA still shown after asking twice, stopping")
            return False
        self.captcha_asks += 1
        log.step("NAV", f"CAPTCHA: asking the shopper to solve it (#{self.captcha_asks})")
        reply = self.chat.ask("The shop is showing a CAPTCHA (a check that a person is using the browser). I won't "
                              "try to solve it. Please solve it in the browser window, then reply here.")
        return reply is not None

    def _act(self, decision: NavDecision) -> list[str]:
        actions = decision.actions
        uses_phone = any("{PHONE}" in (a.text or "") for a in actions)
        if decision.status == "need_otp" or any("{OTP}" in (a.text or "") for a in actions):
            first_otp = next((i for i, a in enumerate(actions) if "{OTP}" in (a.text or "")), len(actions))
            results = self.browser.run_actions(actions[:first_otp]) if first_otp else []
            if results and results[-1].startswith("page changed"):
                return results  # the page moved on before the code box; look again
            if not self.phone_submitted:
                # No live code: the last one was used up (rejected, expired or wiped). The code page has no
                # resend link, so code reopens checkout; signed out, the shop shows the phone form again.
                self.signin_restarts += 1
                if self.signin_restarts > MAX_SIGNIN_RESTARTS:
                    return results + ["the sign-in code kept failing; stopping"]
                self.browser.goto(self.browser.profile.checkout_path)
                return results + ["the last code was not accepted or has expired, so I reopened sign-in: "
                                  "fill {PHONE} and send it to get a new code"]
            code = self._get_otp()
            if not code:
                return results + ["the user did not give an OTP"]
            return results + self.browser.run_actions(actions[first_otp:])
        results = self.browser.run_actions(actions)
        self.phone_filled = self.phone_filled or uses_phone
        if self.phone_filled and results and results[-1].startswith("page changed"):
            self.phone_submitted, self.phone_filled = True, False  # the number was sent (this turn or the last)
        return results

    def _get_otp(self) -> str | None:
        self.otps_requested += 1
        log.step("OTP", "asking the user for the sign-in OTP")
        code = self.chat.request_otp(self.phone)
        code = str(code).strip() if code else None
        log.secret(code)
        if code:
            self.browser.values["{OTP}"] = code
        self.phone_submitted = False  # this code is used up; a new one needs a new send
        return code
