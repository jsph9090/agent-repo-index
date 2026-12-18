"""Manual smoke check of the jev backend: at most 3 live calls with made-up text; prints latency only.

Needs TYPESAFE_API_KEY. Not part of the test suite.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from repo_index import jev  # noqa: E402

GOAL = "Goal: fix the config loader\nCandidate files:\n[0] src/config.py: def load_config(root)"
CALLS = [
    ("noul", {"file_0": {"type": "noul", "instructions": "Is [0] needed to accomplish the goal?"}}),
    ("choice", {"worker": {"type": "choice", "instructions": "Select the cheapest reliable worker.",
                           "criteria": {"c0": "small model", "c1": "large model"}}}),
    ("noul+choice", {"file_0": {"type": "noul", "instructions": "Is [0] needed?"},
                     "worker": {"type": "choice", "instructions": "Select one.",
                                "criteria": {"c0": "small model", "c1": "large model"}}}),
]


def main() -> int:
    key = jev.api_key()
    if not key:
        print("TYPESAFE_API_KEY is not set: skipped")
        return 0
    failed = 0
    for label, questions in CALLS:
        started = time.perf_counter()
        try:
            answers = jev.ask(GOAL, questions, key=key, timeout=15)
            good = all(
                jev.probability(answers.get(q, {}).get("noul")) is not None if spec["type"] == "noul"
                else answers.get(q, {}).get("choice") in spec["criteria"]
                for q, spec in questions.items())
            status = "ok" if good else "unexpected_shape"
        except jev.JevError as exc:
            status = exc.reason
        failed += status != "ok"
        print(f"{label}: {status} {1000 * (time.perf_counter() - started):.0f} ms")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
