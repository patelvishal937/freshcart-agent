"""Reading the user's reply (model) and remembering approvals per exact amount and cart (code).

The model only classifies the reply, extracts a price ceiling, and (for a cart change) writes the new
item list. Comparing the ceiling with the total, deciding whether an amount may be asked again, and
applying a change are code.
"""

import time

from agent import log, prompts
from agent.llm import BadOutput, Model
from agent.schemas import UNCLEAR_READING, ApprovalRecord, ApprovalStatus, ItemRequest, ReplyReading

MAX_ASKS_PER_AMOUNT = 2  # one ask, plus one more only after a question, a refused change or an unclear reply
RESUME_APPROVAL_SECONDS = 600  # after a restart, a yes is reused only if it is younger than this


def read_reply(model: Model, reply: str, amount_inr: int, summary: str, checkout_text: str,
               items: list[ItemRequest]) -> ReplyReading:
    current = "\n".join(f"  {i}: {it.description} (search_term \"{it.search_term}\"), quantity {it.quantity}"
                        for i, it in enumerate(items))
    prompt = (f"The shopper was asked to approve paying ₹{amount_inr}.\nOrder: {summary}\n"
              f"Current order items:\n{current}\n\n"
              f"Checkout page text:\n{checkout_text[:2000]}\n\nShopper's reply: \"{reply}\"")
    try:
        reading = model.ask("reply", prompts.REPLY, prompt, ReplyReading)
    except BadOutput as error:
        log.step("REPLY", f"unusable model output, treating as unclear ({error})")
        return UNCLEAR_READING
    if reading.decision != "approve":
        reading = reading.model_copy(update={"limit_inr": None})
    if reading.decision == "change" and reading.change_kind == "cart" and reading.new_items is None:
        reading = reading.model_copy(update={"change_kind": "other"})  # a cart change we can't apply
    return reading


def within_limit(amount_inr: int, reading: ReplyReading) -> bool:
    if reading.limit_inr is None:
        return True
    return amount_inr <= reading.limit_inr if reading.limit_inclusive else amount_inr < reading.limit_inr


class ApprovalLedger:
    """One entry per (total, cart version). A final answer is never asked again; a new total or cart always is."""

    FINAL = {"approved", "declined", "no_answer", "condition_failed"}

    def __init__(self, records: list[ApprovalRecord] | None = None, cart_version: int = 0, now=time.time):
        self.cart_version = cart_version
        self.now = now
        self._entries: dict[tuple[int, int], ApprovalRecord] = {}
        for record in records or []:
            self._entries[(record.amount_inr, record.cart_version)] = record.model_copy()

    @classmethod
    def restored(cls, records: list[ApprovalRecord], cart_version: int, now=time.time) -> "ApprovalLedger":
        """For a resumed run: every answer is kept except a yes older than RESUME_APPROVAL_SECONDS."""
        kept = [r for r in records
                if not (r.status == "approved" and (r.approved_at is None
                                                    or now() - r.approved_at > RESUME_APPROVAL_SECONDS))]
        for dropped in (r for r in records if r not in kept):
            log.step("ASK", f"earlier yes for ₹{dropped.amount_inr} is too old to reuse; will ask again")
        return cls(kept, cart_version, now)

    def _key(self, amount: int) -> tuple[int, int]:
        return amount, self.cart_version

    def new_cart(self) -> None:
        self.cart_version += 1

    def status(self, amount: int) -> ApprovalStatus | None:
        entry = self._entries.get(self._key(amount))
        return entry.status if entry else None

    def may_ask(self, amount: int) -> bool:
        entry = self._entries.get(self._key(amount))
        return entry is None or (entry.status == "unclear" and entry.asks < MAX_ASKS_PER_AMOUNT)

    def asked(self, amount: int) -> None:
        if not self.may_ask(amount):
            raise RuntimeError(f"refusing to ask about ₹{amount} again")
        entry = self._entries.setdefault(self._key(amount), ApprovalRecord(
            amount_inr=amount, cart_version=self.cart_version, status="unclear"))
        entry.asks += 1

    def record(self, amount: int, status: ApprovalStatus, limit_inr: int | None = None) -> None:
        entry = self._entries.setdefault(self._key(amount), ApprovalRecord(
            amount_inr=amount, cart_version=self.cart_version, status=status))
        entry.status, entry.limit_inr = status, limit_inr
        entry.approved_at = self.now() if status == "approved" else None

    def records(self) -> list[ApprovalRecord]:
        return [entry.model_copy() for entry in self._entries.values()]
