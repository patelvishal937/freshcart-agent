"""Every structured thing that crosses a boundary: planner -> browser agent, model -> code, run -> caller.

Model outputs (TaskBrief, NavDecision, ReplyReading) are validated here. Anything that fails
validation falls back to a safe value chosen by the caller: never "purchase", never "approve".
"""

from typing import Literal

from pydantic import BaseModel, Field

# ── Contract: planner -> browser agent (problem statement, question 1) ──


class ItemRequest(BaseModel):
    search_term: str = Field(description="One or two plain words the shop search will match inside product names")
    description: str = Field(description="What the user asked for, in their terms")
    quantity: int = Field(1, ge=1, le=10, description="How many units of the product to put in the cart")


class TaskBrief(BaseModel):
    """Model output: what the user wants. Code, not the model, turns this into may_pay."""

    intent: Literal["purchase", "price_check", "unsupported", "unclear"]
    items: list[ItemRequest] = Field(default_factory=list, max_length=10)
    reason: str = Field("", description="One short line explaining the intent, for the logs")


UNCLEAR_BRIEF = TaskBrief(intent="unclear", items=[], reason="model output unusable")


class RunRequest(BaseModel):
    """Built by code only. may_pay is derived from intent and is the single switch that lets payment start."""

    brief: TaskBrief
    may_pay: bool
    shop_url: str
    user_phone: str
    max_model_calls: int = 40

    @classmethod
    def from_brief(cls, brief: TaskBrief, shop_url: str, user_phone: str, max_model_calls: int) -> "RunRequest":
        return cls(brief=brief, may_pay=brief.intent == "purchase", shop_url=shop_url,
                   user_phone=user_phone, max_model_calls=max_model_calls)


# ── Contract: what comes back ──


ApprovalStatus = Literal["approved", "declined", "no_answer", "condition_failed", "unclear", "changed"]


class ApprovalRecord(BaseModel):
    amount_inr: int
    cart_version: int = 0  # goes up by one with every applied change request: approval is per amount AND cart
    status: ApprovalStatus
    asks: int = 0
    limit_inr: int | None = None
    approved_at: float | None = None  # wall-clock time of the yes (a resumed run reuses it for 10 minutes)


class RunResult(BaseModel):
    outcome: Literal["paid", "declined", "no_answer", "condition_failed", "unclear_answer", "price_reported",
                     "item_not_found", "not_a_task", "cancelled", "captcha", "payment_unknown", "failed"]
    order_url: str | None = None
    paid_total_inr: int | None = None
    approvals: list[ApprovalRecord] = Field(default_factory=list)
    otps_requested: int = 0
    model_calls: int = 0
    error: str | None = None


# ── Navigation ──


class Element(BaseModel):
    ref: int
    role: str
    label: str
    context: str = ""


class PageSnapshot(BaseModel):
    url: str
    title: str
    text: str
    elements: list[Element]

    def render(self) -> str:
        lines = [f"URL: {self.url}", f"Title: {self.title}", "Visible text:", self.text, "", "Controls:"]
        for e in self.elements:
            context = f"  (in: {e.context})" if e.context else ""
            lines.append(f"[{e.ref}] {e.role} \"{e.label}\"{context}")
        if not self.elements:
            lines.append("(none)")
        return "\n".join(lines)


class NavAction(BaseModel):
    kind: Literal["click", "fill"]
    ref: int
    text: str | None = Field(None, description="For fill only. Use {PHONE} or {OTP} placeholders for those values")


class CartLineSeen(BaseModel):
    name: str
    quantity: int
    item_index: int | None = Field(None, description="Index of the requested item this line is, or null if not requested")


class PriceSeen(BaseModel):
    item_index: int
    product_name: str
    price_inr: int


class NavDecision(BaseModel):
    status: Literal["continue", "need_otp", "goal_reached", "item_not_sold", "captcha", "stuck"]
    actions: list[NavAction] = Field(default_factory=list, max_length=4)
    cart_seen: list[CartLineSeen] | None = None
    prices_seen: list[PriceSeen] | None = None
    not_sold: list[int] = Field(default_factory=list)
    delivery_note: str | None = Field(None, description="FIND_PRICES only: a delivery fee or free-delivery rule "
                                                       "copied from a page you saw, else null")
    note: str = ""


# ── Approval ──


class ReplyReading(BaseModel):
    decision: Literal["approve", "decline", "question", "change", "unclear"]
    limit_inr: int | None = Field(None, description="Only with approve: a price ceiling the user set, in rupees")
    limit_inclusive: bool = Field(True, description="True for 'up to / at most', false for 'under / less than'")
    answer: str | None = Field(None, description="Only with question: the answer, using only the checkout page text")
    requested_change: str | None = Field(None, description="Only with change: what the user wants changed")
    change_kind: Literal["cart", "other"] | None = Field(
        None, description="Only with change: cart = only items or quantities change; other = anything else")
    new_items: list[ItemRequest] | None = Field(
        None, max_length=10, description="Only with change_kind cart: the full item list after the change")


UNCLEAR_READING = ReplyReading(decision="unclear")
