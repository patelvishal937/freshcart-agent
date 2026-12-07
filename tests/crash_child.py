"""Runs agent.main.run() in its own process with the scripted model, and dies at a named checkpoint.

    python tests/crash_child.py <spec.json>

spec: shop_url, journal_dir, log_dir, events_file, crash_point ("" for none), crash_mode ("kill" | "term"),
      readings (reply decisions in order), resume (bool), message.
"kill" uses os._exit: no finally blocks, no journal update, exactly like SIGKILL or a power cut.
"term" sends SIGTERM to itself: the agent's handler unwinds and marks the journal done.
"raise" raises an ordinary exception (a bug): the agent catches it and marks the journal done.
"""

import json
import os
import signal
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import journal, main  # noqa: E402
from agent.config import load_settings  # noqa: E402
from tests.helpers import ShopChat, scripted_model  # noqa: E402


def main_child(spec_path):
    spec = json.loads(Path(spec_path).read_text())
    settings = replace(load_settings(), resume_runs=spec["resume"], journal_dir=Path(spec["journal_dir"]),
                       log_dir=Path(spec["log_dir"]), rate_file=Path(spec["log_dir"]) / "rate.json",
                       headed=False, slow_mo_ms=0)
    model = scripted_model("purchase", spec["readings"])
    main.load_settings = lambda: settings
    main.GeminiModel = lambda _settings: model

    def hook(name):
        if name == spec["crash_point"]:
            if spec["crash_mode"] == "kill":
                os._exit(137)
            if spec["crash_mode"] == "raise":
                raise RuntimeError("simulated bug")
            os.kill(os.getpid(), signal.SIGTERM)

    journal.CRASH_HOOK = hook
    chat = ShopChat(spec["shop_url"], ["reply"] * len(spec["readings"]), events_file=spec["events_file"])
    main.run(spec["message"], chat, spec["shop_url"])


if __name__ == "__main__":
    main_child(sys.argv[1])
