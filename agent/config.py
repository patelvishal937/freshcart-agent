"""Settings from the environment (.env is loaded if present). The API key lives only here and in the client."""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    api_key: str | None
    model: str
    rpm: int  # requests per minute, shared across agent processes on this machine
    max_model_calls: int  # per run; a correct run with combined failures stays well under it
    max_pay_attempts: int
    max_checkout_returns: int  # sign in again / navigate back to checkout
    max_payment_otps: int
    max_cart_fixes: int
    max_nav_steps: int  # per navigation goal
    payment_otp_reuse_seconds: int  # the shop's OTP lives 120 s; keep a margin
    headed: bool
    slow_mo_ms: int
    log_dir: Path
    rate_file: Path
    resume_runs: bool  # crash recovery is opt-in: RESUME_RUNS=1
    journal_dir: Path


def _int(name, default):
    return int(os.environ.get(name, default))


def load_settings() -> Settings:
    load_dotenv(ROOT / ".env")  # never overrides variables already set
    headed = os.environ.get("HEADED", "0").strip().lower() in {"1", "true", "yes"}
    return Settings(
        api_key=os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"),
        model=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        rpm=_int("LLM_RPM", 10),
        max_model_calls=_int("MAX_MODEL_CALLS", 40),
        max_pay_attempts=_int("MAX_PAY_ATTEMPTS", 4),
        max_checkout_returns=_int("MAX_CHECKOUT_RETURNS", 3),
        max_payment_otps=_int("MAX_PAYMENT_OTPS", 3),
        max_cart_fixes=2,
        max_nav_steps=_int("MAX_NAV_STEPS", 12),
        payment_otp_reuse_seconds=100,
        headed=headed,
        slow_mo_ms=_int("SLOW_MO_MS", 300) if headed else 0,
        log_dir=ROOT / "logs",
        rate_file=ROOT / ".cache" / "llm_calls.json",
        resume_runs=os.environ.get("RESUME_RUNS", "0").strip().lower() in {"1", "true", "yes"},
        journal_dir=ROOT / ".cache" / "runs",
    )
