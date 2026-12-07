"""Reading the user's reply (model) and remembering approvals per exact amount (code).

The model only classifies the reply and extracts a price ceiling. Comparing the ceiling with the total,
and deciding whether an amount may be asked again, is code.
"""

from agent import log, prompts
from agent.llm import BadOutput, Model
from agent.schemas import UNCLEAR_READING, ApprovalRecord, ApprovalStatus, ReplyReading

MAX_ASKS_PER_AMOUNT = 2  # one ask, plus one more only after a question, a change request or an unclear reply


def read_reply(model: Model, reply: str, amount_inr: int, summary: str, checkout_text: str) -> ReplyReading:
    prompt = (f"The shopper was asked to approve paying ₹{amount_inr}.\nOrder: {summary}\n\n"
              f"Checkout page text:\n{checkout_text[:2000]}\n\nShopper's reply: \"{reply}\"")
    try:
        reading = model.ask("reply", prompts.REPLY, prompt, ReplyReading)
    except BadOutput as error:
        log.step("REPLY", f"unusable model output, treating as unclear ({error})")
        return UNCLEAR_READING
    if reading.decision != "approve":
        reading = reading.model_copy(update={"limit_inr": None})
    return reading


def within_limit(amount_inr: int, reading: ReplyReading) -> bool:
    if reading.limit_inr is None:
        return True
    return amount_inr <= reading.limit_inr if reading.limit_inclusive else amount_inr < reading.limit_inr


class ApprovalLedger:
    """One entry per distinct total. A final answer for an amount is never asked again; a new amount always is."""

    FINAL = {"approved", "declined", "no_answer", "condition_failed"}

    def __init__(self):
        self._entries: dict[int, ApprovalRecord] = {}

    def status(self, amount: int) -> ApprovalStatus | None:
        entry = self._entries.get(amount)
        return entry.status if entry else None

    def may_ask(self, amount: int) -> bool:
        entry = self._entries.get(amount)
        return entry is None or (entry.status == "unclear" and entry.asks < MAX_ASKS_PER_AMOUNT)

    def asked(self, amount: int) -> None:
        if not self.may_ask(amount):
            raise RuntimeError(f"refusing to ask about ₹{amount} again")
        entry = self._entries.setdefault(amount, ApprovalRecord(amount_inr=amount, status="unclear"))
        entry.asks += 1

    def record(self, amount: int, status: ApprovalStatus, limit_inr: int | None = None) -> None:
        entry = self._entries.setdefault(amount, ApprovalRecord(amount_inr=amount, status=status))
        entry.status, entry.limit_inr = status, limit_inr

    def records(self) -> list[ApprovalRecord]:
        return [entry.model_copy() for entry in self._entries.values()]
