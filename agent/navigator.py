"""Model-driven navigation toward one goal at a time. The model picks clicks and fills; code runs them.

Code decides when REACH_CHECKOUT is done (the total is on the page), and goal_reached only ends a
navigation goal, never the run. OTPs are fetched by code the moment the page asks for one, with no
model call in between, and the model only ever sees the {OTP} placeholder.
"""

from dataclasses import dataclass
from typing import Literal

from agent import log, prompts
from agent.llm import BadOutput, Model
from agent.schemas import ItemRequest, NavDecision

Goal = Literal["FIND_PRICES", "FILL_CART", "FIX_CART", "REACH_CHECKOUT"]
HISTORY_LINES = 8


@dataclass
class NavOutcome:
    status: Literal["reached", "not_sold", "stuck", "step_limit"]
    decision: NavDecision | None = None
    detail: str = ""


class Navigator:
    def __init__(self, model: Model, browser, chat, phone: str, max_steps: int):
        self.model, self.browser, self.chat, self.phone = model, browser, chat, phone
        self.max_steps = max_steps
        self.otps_requested = 0
        self.phone_filled = False
        self.phone_submitted = False  # an OTP can only be waiting after the phone number was sent

    def run(self, goal: Goal, items: list[ItemRequest], problem: str | None = None) -> NavOutcome:
        history: list[str] = []
        log.step("NAV", f"goal {goal}" + (f" (fix: {log.short(problem, 70)})" if problem else ""))
        for step in range(1, self.max_steps + 1):
            if goal == "REACH_CHECKOUT" and self.browser.at_checkout():
                log.step("NAV", "at checkout (total is on the page)")
                return NavOutcome("reached")
            snap = self.browser.snapshot()
            decision = self._decide(goal, items, problem, history, snap.render())
            log.step("NAV", f"step {step} {decision.status}: {log.short(decision.note, 80)}")

            if decision.status == "goal_reached":
                if goal == "REACH_CHECKOUT":
                    history.append(f"step {step}: you said goal_reached, but this is not the payment summary page")
                    continue
                return NavOutcome("reached", decision)
            if decision.status == "item_not_sold":
                return NavOutcome("not_sold", decision)
            if decision.status == "stuck":
                return NavOutcome("stuck", decision, decision.note)

            results = self._act(decision)
            for line in results:
                log.step("ACT", line)
            history.append(f"step {step}: " + ("; ".join(results) if results else "no actions were given"))
        return NavOutcome("step_limit", None, f"{goal} not done in {self.max_steps} steps")

    def _decide(self, goal, items, problem, history, page) -> NavDecision:
        lines = [f"Goal: {goal}", "Requested items:"]
        lines += [f"  {i}: {item.description} (search: \"{item.search_term}\"), quantity {item.quantity}"
                  for i, item in enumerate(items)]
        if problem:
            lines.append(f"Problem to fix: {problem}")
        lines.append("What happened so far:")
        lines += [f"  {h}" for h in history[-HISTORY_LINES:]] or ["  (nothing yet)"]
        lines += ["", "Current page:", page]
        try:
            return self.model.ask("navigate", prompts.NAVIGATOR, "\n".join(lines), NavDecision)
        except BadOutput as error:
            return NavDecision(status="stuck", note=f"unusable model output: {error}")

    def _act(self, decision: NavDecision) -> list[str]:
        actions = decision.actions
        uses_phone = any("{PHONE}" in (a.text or "") for a in actions)
        if decision.status == "need_otp" or any("{OTP}" in (a.text or "") for a in actions):
            first_otp = next((i for i, a in enumerate(actions) if "{OTP}" in (a.text or "")), len(actions))
            results = self.browser.run_actions(actions[:first_otp]) if first_otp else []
            if results and results[-1].startswith("page changed"):
                return results  # the page moved on before the code box; look again
            if not self.phone_submitted:
                return results + ["no code has been sent yet: submit the mobile number first"]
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
