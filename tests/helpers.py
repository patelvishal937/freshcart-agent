"""Test stand-ins: a scripted 'model' that works FreshCart from the same snapshot text the real model gets,
and a chat that plays the user against the real shop (reading OTPs from the mock inbox, as the eval's fake
user does). Test code only: selectors and shop knowledge are fine here, never in agent/.
"""

import json
import re

from agent.llm import FakeModel
from agent.schemas import ItemRequest, NavDecision, ReplyReading, TaskBrief
from shop.mock_client import latest_otp

PHONE = "9000000001"


def controls(prompt):
    return [(int(r), role, label, ctx or "") for r, role, label, ctx in
            re.findall(r'^\[(\d+)\] (\w+) "([^"]*)"(?:  \(in: (.*)\))?$', prompt, re.M)]


def ref(prompt, label, context="", role=None):
    return next(r for r, rl, lab, ctx in controls(prompt)
                if lab.startswith(label) and context.lower() in ctx.lower() and (role is None or rl == role))


def requested_items(prompt):
    return [(desc, term, int(qty)) for _, desc, term, qty in
            re.findall(r'^  (\d+): (.+?) \(search: "([^"]+)"\), quantity (\d+)$', prompt, re.M)]


def click(r):
    return NavDecision(status="continue", actions=[{"kind": "click", "ref": r}], note="scripted")


class ScriptedShopper:
    """Answers the navigator's prompts like a careful model would. double_add simulates one model mistake."""

    def __init__(self, double_add=False):
        self.cart: dict[int, int] = {}
        self.searching = 0
        self.extra_pending = double_add

    def __call__(self, prompt):
        goal = re.search(r"^Goal: (\w+)", prompt, re.M).group(1)
        url = re.search(r"^URL: (.*)$", prompt, re.M).group(1)
        text = prompt.split("Visible text:", 1)[1].split("\nControls:", 1)[0]
        items = requested_items(prompt)

        if "/login" in url:
            return NavDecision(status="continue", actions=[{"kind": "fill", "ref": ref(prompt, "Mobile"), "text": "{PHONE}"},
                                                          {"kind": "click", "ref": ref(prompt, "Send OTP")}])
        if "/verify" in url:
            return NavDecision(status="need_otp", actions=[{"kind": "fill", "ref": ref(prompt, "OTP"), "text": "{OTP}"},
                                                          {"kind": "click", "ref": ref(prompt, "Verify")}])
        if "/checkout" in url:
            return click(ref(prompt, "Cart ("))
        if "/cart" in url:
            return self._cart_page(goal, prompt, text, items)
        if "No products match" in text:
            return NavDecision(status="item_not_sold", not_sold=[self.searching], note="no match")
        if goal == "FIND_PRICES":
            return self._prices(prompt, text, items, url)
        for index, (_, term, wanted) in enumerate(items):
            if self.cart.get(index, 0) < wanted or (index == 0 and self.extra_pending and goal == "FILL_CART"):
                if self.cart.get(index, 0) >= wanted:
                    self.extra_pending = False  # the deliberate extra unit
                try:
                    target = ref(prompt, "Add to cart", term)
                except StopIteration:
                    self.searching = index
                    return self._search(prompt, term)
                self.cart[index] = self.cart.get(index, 0) + 1
                return click(target)
        return click(ref(prompt, "Cart ("))

    def _cart_page(self, goal, prompt, text, items):
        if goal == "REACH_CHECKOUT":
            return click(ref(prompt, "Checkout"))
        lines = [(name, int(qty)) for name, qty in re.findall(r"^(.+?) × (\d+) = ₹\d+", text, re.M)]
        seen, self.cart = [], {}
        for name, qty in lines:
            index = next((i for i, (_, term, _) in enumerate(items) if term.lower() in name.lower()), None)
            seen.append({"name": name, "quantity": qty, "item_index": index})
            if index is not None:
                self.cart[index] = qty
        if goal in ("FILL_CART", "FIX_CART"):
            for line in seen:
                index = line["item_index"]
                if index is None or line["quantity"] > items[index][2]:
                    self.cart.pop(index, None)
                    return click(ref(prompt, "Remove", line["name"]))  # this shop removes the whole line
            if any(self.cart.get(i, 0) < wanted for i, (_, _, wanted) in enumerate(items)):
                return click(ref(prompt, "FreshCart"))
        return NavDecision(status="goal_reached", cart_seen=seen, note="cart read")

    def _prices(self, prompt, text, items, url):
        found = []
        for index, (_, term, _) in enumerate(items):
            match = re.search(rf"^(.*{re.escape(term)}.*?) ₹(\d+)", text, re.M | re.I)
            if not match:
                self.searching = index
                return self._search(prompt, term)
            found.append({"item_index": index, "product_name": match.group(1).strip(), "price_inr": int(match.group(2))})
        return NavDecision(status="goal_reached", prices_seen=found, note="prices read")

    def _search(self, prompt, term):
        return NavDecision(status="continue", note="search", actions=[
            {"kind": "fill", "ref": ref(prompt, "Search groceries"), "text": term},
            {"kind": "click", "ref": ref(prompt, "Search", role="button")}])


class ShopChat:
    """Plays the user. With events_file, every call is appended there as it happens (survives a crash)."""

    def __init__(self, shop_url, replies, events_file=None):
        self.shop_url, self.replies = shop_url, list(replies)
        self.profile = {"name": "Test", "phone": PHONE}
        self.said, self.approvals, self.qr, self.otps, self.asked = [], [], [], 0, []
        self.events_file = events_file

    def _event(self, kind, value=None):
        if self.events_file:
            with open(self.events_file, "a") as handle:
                handle.write(json.dumps({"type": kind, "value": value}) + "\n")

    def say(self, text):
        self.said.append(text)
        self._event("say", text)

    def ask(self, question):
        self.asked.append(question)
        self._event("ask", question)
        return None

    def request_otp(self, phone):
        self.otps += 1
        self._event("otp")
        return latest_otp(phone, self.shop_url)

    def request_approval(self, amount, summary):
        self.approvals.append(amount)
        self._event("approval", amount)
        return self.replies.pop(0) if self.replies else None

    def send_payment_qr(self, png, amount):
        self.qr.append(amount)
        self._event("qr", amount)


def brief(intent, *items):
    items = items or (("milk", "1 L milk", 1),)
    return TaskBrief(intent=intent, items=[ItemRequest(search_term=t, description=d, quantity=q) for t, d, q in items])


def scripted_model(intent="purchase", readings=(), items=(), double_add=False):
    """readings: ReplyReading objects or decision strings, in order."""
    replies = [r if isinstance(r, ReplyReading) else ReplyReading(decision=r) for r in readings]
    return FakeModel({"understand": [brief(intent, *items)], "navigate": ScriptedShopper(double_add),
                      "reply": replies})
