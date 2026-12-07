"""A real Chromium with a fresh context per run, plus the network guard that is the hard "only code can pay" line.

Two kinds of method live here:
- run_actions(): what the model asked for (click/fill by snapshot ref). Stops a batch when the page changes.
- money methods (read_total, pay, qr_png, payment OTP): called only by payment.py, using the site profile.
"""

from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

from agent import log, snapshot
from agent.schemas import NavAction, PageSnapshot
from agent.site_profile import PayKind, SiteProfile

PLACEHOLDERS = ("{PHONE}", "{OTP}")


@dataclass
class TotalReading:
    at_checkout: bool
    amount: int | None = None  # set only when the page total and the form's expected_total agree
    detail: str = ""


@dataclass
class PayResult:
    kind: PayKind
    status: int | None
    url: str


class PayGuard:
    """Lets one POST to the pay endpoint through, only for the amount code armed it with, and never after an order."""

    def __init__(self):
        self.armed_amount: int | None = None
        self.spent = False
        self.last_blocked: str | None = None

    def arm(self, amount: int) -> None:
        if self.spent:
            raise RuntimeError("an order already exists; refusing to arm the pay guard again")
        self.armed_amount, self.last_blocked = amount, None

    def allows(self, form_body: str) -> bool:
        submitted = parse_qs(form_body or "").get("expected_total", [None])[0]
        if self.spent:
            self.last_blocked = "an order already exists"
        elif self.armed_amount is None:
            self.last_blocked = "not armed by payment code"
        elif submitted != str(self.armed_amount):
            self.last_blocked = f"form total {submitted} != approved {self.armed_amount}"
        else:
            self.armed_amount = None  # one shot
            return True
        return False

    def order_created(self) -> None:
        self.spent, self.armed_amount = True, None


class Browser:
    def __init__(self, shop_url: str, profile: SiteProfile, headed: bool = False, slow_mo_ms: int = 0):
        self.shop_url = shop_url.rstrip("/")
        self.profile = profile
        self.guard = PayGuard()
        self.values: dict[str, str] = {}  # placeholder -> real value ({PHONE}, {OTP}); never sent to the model
        self._navigations = 0
        self._last: PageSnapshot | None = None
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=not headed, slow_mo=slow_mo_ms)
            self.context = self._browser.new_context()  # fresh cookies, cart and sign-in for every run
            self.context.route(lambda url: self._path(url) == profile.pay_path, self._guard_route)
            self.context.route(lambda url: self._path(url).startswith(profile.forbidden_path_prefixes), self._forbid)
            self.page = self.context.new_page()
            self.page.on("framenavigated", self._on_navigated)
        except Exception:
            self._pw.stop()
            raise

    # ── lifecycle ──

    def close(self) -> None:
        for close in (self.context.close, self._browser.close, self._pw.stop):
            try:
                close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ── routes ──

    @staticmethod
    def _path(url: str) -> str:
        return urlparse(url).path

    def _guard_route(self, route, request):
        if request.method != "POST":
            route.continue_()
        elif self.guard.allows(request.post_data or ""):
            route.continue_()
        else:
            log.step("GUARD", f"blocked a pay request: {self.guard.last_blocked}")
            route.abort("blockedbyclient")

    def _forbid(self, route, request):
        log.step("GUARD", f"blocked a forbidden request to {self._path(request.url)}")
        route.abort("blockedbyclient")

    def _on_navigated(self, frame):
        if frame == self.page.main_frame:
            self._navigations += 1

    def _settle(self):
        try:
            self.page.wait_for_load_state("load", timeout=10_000)
        except PlaywrightTimeout:
            pass

    # ── shared ──

    def goto(self, path: str) -> None:
        self.page.goto(urljoin(self.shop_url + "/", path.lstrip("/")))
        self._settle()

    def snapshot(self) -> PageSnapshot:
        self._last = snapshot.take(self.page, self.profile.hidden_from_model)
        return self._last

    def screenshot(self) -> bytes:
        """For the navigator's stuck fallback. JPEG keeps the image small for the free tier."""
        return self.page.screenshot(type="jpeg", quality=60)

    def page_text(self) -> str:
        return self.page.inner_text("body")

    @property
    def url(self) -> str:
        return self.page.url

    # ── what the model asked for ──

    def describe(self, ref: int) -> str:
        for element in (self._last.elements if self._last else []):
            if element.ref == ref:
                where = f" in \"{log.short(element.context, 50)}\"" if element.context else ""
                return f"[{ref}] {element.role} \"{element.label}\"{where}"
        return f"[{ref}]"

    def _fill_text(self, template: str) -> str:
        text = template
        for placeholder in PLACEHOLDERS:
            if placeholder in text:
                if placeholder not in self.values:
                    raise ValueError(f"no value for {placeholder} yet")
                text = text.replace(placeholder, self.values[placeholder])
        return text

    def run_actions(self, actions: list[NavAction]) -> list[str]:
        """Runs actions in order. Stops as soon as the page navigates: later refs belong to the old page."""
        results = []
        start_url, start_navs = self.page.url, self._navigations
        for index, action in enumerate(actions):
            target = self.page.locator(f'[data-agent-ref="{action.ref}"]')
            what = self.describe(action.ref)
            try:
                if target.count() != 1:
                    results.append(f"{action.kind} {what}: element not found (stale ref?)")
                    break
                if action.kind == "fill":
                    target.fill(self._fill_text(action.text or ""), timeout=5_000)
                    results.append(f"filled {what} with \"{action.text}\"")  # template only, never the secret
                else:
                    target.click(timeout=5_000)
                    results.append(f"clicked {what}")
            except (PlaywrightError, ValueError) as error:
                results.append(f"{action.kind} {what} failed: {log.short(str(error).splitlines()[0], 80)}")
                break
            self._settle()
            changed = self.page.url != start_url or self._navigations != start_navs
            if changed:
                skipped = len(actions) - index - 1
                results.append("page changed" + (f"; skipped {skipped} remaining action(s)" if skipped else ""))
                break
        return results

    # ── money: called only by payment.py ──

    def at_checkout(self) -> bool:
        return self.page.locator(self.profile.total_selector).count() > 0

    def read_total(self) -> TotalReading:
        if not self.at_checkout():
            return TotalReading(at_checkout=False, detail=f"not at checkout ({self._path(self.page.url)})")
        shown = self.page.get_attribute(self.profile.total_selector, self.profile.total_attr)
        form = self.page.locator(self.profile.expected_total_selector)
        submitted = form.get_attribute("value") if form.count() == 1 else None
        if shown is None or submitted is None or not shown.strip().isdigit() or shown.strip() != submitted.strip():
            return TotalReading(at_checkout=True, detail=f"total unreadable: page={shown!r} form={submitted!r}")
        return TotalReading(at_checkout=True, amount=int(shown.strip()))

    def payment_otp_needed(self) -> bool:
        return self.page.locator(self.profile.pay_otp_input).count() > 0

    def send_payment_otp(self) -> None:
        self.page.click(self.profile.pay_otp_link)
        self._settle()

    def fill_payment_otp(self, code: str) -> None:
        self.page.fill(self.profile.pay_otp_input, code)

    def pay(self, amount: int) -> PayResult:
        """Arms the guard for exactly `amount`, clicks Pay, and classifies what the shop answered."""
        self.guard.arm(amount)
        is_pay = lambda request: self._path(request.url) == self.profile.pay_path and request.method == "POST"  # noqa: E731
        try:
            with self.page.expect_request(is_pay, timeout=10_000) as request_info:
                self.page.click(self.profile.pay_button, timeout=5_000)
            response = request_info.value.response()
        except (PlaywrightTimeout, PlaywrightError) as error:
            log.step("PAY", f"pay click failed: {log.short(str(error).splitlines()[0])}")
            response = None
        finally:
            self.guard.armed_amount = None  # never leave the guard armed
        if self.guard.last_blocked:
            return PayResult("blocked", None, self.page.url)
        self._settle()
        status = response.status if response else None
        qr_visible = self.page.locator(self.profile.qr_selector).count() > 0
        kind = self.profile.classify_pay(status, qr_visible)
        if kind == "order_created":
            self.guard.order_created()
        return PayResult(kind, status, self.page.url)

    def open_url(self, url: str) -> None:
        """Opens a URL this run saved earlier (the order page after a restart). Same origin only."""
        if urlparse(url).netloc != urlparse(self.shop_url).netloc:
            raise ValueError("refusing to open a URL outside the shop")
        self.page.goto(url)
        self._settle()

    def qr_visible(self) -> bool:
        return self.page.locator(self.profile.qr_selector).count() > 0

    def qr_png(self) -> bytes:
        return self.page.locator(self.profile.qr_selector).screenshot()

