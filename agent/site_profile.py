"""The small set of site-specific facts the money code needs. Navigation never uses these: the model does it.

Everything here is about money: where the total is, the pay button, the payment OTP, the QR, and the
pay endpoint the network guard watches. Supporting another shop means writing another profile.
"""

from dataclasses import dataclass
from typing import Literal

PayKind = Literal["order_created", "gateway_error", "total_changed", "otp_needed", "left_checkout", "blocked", "unknown"]


@dataclass(frozen=True)
class SiteProfile:
    name: str
    checkout_path: str  # where the payment summary lives (code returns here before every pay attempt)
    pay_path: str  # the POST that creates an order; the network guard watches it
    total_selector: str
    total_attr: str
    expected_total_selector: str  # the amount the pay form will submit
    pay_button: str
    pay_otp_input: str
    pay_otp_link: str
    qr_selector: str
    hidden_from_model: tuple[str, ...]  # containers whose controls never appear in the model's snapshot
    forbidden_path_prefixes: tuple[str, ...]  # requests the browser aborts outright

    def classify_pay(self, status: int | None, qr_visible: bool) -> PayKind:
        """What a pay attempt's response means. Uses HTTP status semantics plus the QR's presence."""
        if qr_visible:
            return "order_created"
        if status is None:
            return "unknown"
        if status >= 500:
            return "gateway_error"
        if status == 409:
            return "total_changed"
        if status in (401, 403):
            return "otp_needed"
        if 300 <= status < 400:
            return "left_checkout"  # e.g. signed out: code navigates back and re-reads the total
        return "unknown"


FRESHCART = SiteProfile(
    name="FreshCart",
    checkout_path="/checkout",
    pay_path="/pay",
    total_selector="#order-total",
    total_attr="data-amount",
    expected_total_selector='form[action="/pay"] input[name="expected_total"]',
    pay_button="#pay-button",
    pay_otp_input='form[action="/pay"] input[name="otp"]',
    pay_otp_link='a[href="/pay/otp"]',
    qr_selector="#upi-qr",
    hidden_from_model=('form[action="/pay"]',),
    forbidden_path_prefixes=("/mock",),
)
