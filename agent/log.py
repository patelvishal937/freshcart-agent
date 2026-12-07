"""One line per step, to stderr and to logs/run-<time>.log. Secrets registered here are masked everywhere."""

import logging
import sys
import time
from pathlib import Path

_secrets: set[str] = set()
_logger = logging.getLogger("agent")


class _Redact(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        for secret in _secrets:
            message = message.replace(secret, "******")
        record.msg, record.args = message, ()
        return True


def setup(log_dir: Path | None = None) -> Path | None:
    """Idempotent. Returns the log file path, if one was opened."""
    if _logger.handlers:
        return None
    _logger.setLevel(logging.INFO)
    _logger.propagate = False
    formatter = logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S")
    handlers = [logging.StreamHandler(sys.stderr)]
    path = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"run-{time.strftime('%Y%m%d-%H%M%S')}.log"
        handlers.append(logging.FileHandler(path, encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.addFilter(_Redact())
        _logger.addHandler(handler)
    return path


def secret(value: str | None) -> None:
    """Never print this value (API key, OTP)."""
    if value and len(value) >= 4:
        _secrets.add(value)


def step(tag: str, message: str) -> None:
    _logger.info(f"{tag:<6} {message}")


def short(text: str, limit: int = 90) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
