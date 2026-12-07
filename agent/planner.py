"""The planner: the user's message -> TaskBrief (one model call). Code then derives may_pay from the intent."""

from agent import log, prompts
from agent.llm import BadOutput, Model
from agent.schemas import UNCLEAR_BRIEF, TaskBrief


def understand(model: Model, message: str) -> TaskBrief:
    try:
        brief = model.ask("understand", prompts.PLANNER, f"Shopper's message: \"{message}\"", TaskBrief)
    except BadOutput as error:
        log.step("PLAN", f"unusable model output, treating as unclear ({error})")
        return UNCLEAR_BRIEF
    if brief.intent in ("purchase", "price_check") and not brief.items:
        log.step("PLAN", f"{brief.intent} without items, treating as unclear")
        return UNCLEAR_BRIEF
    return brief
