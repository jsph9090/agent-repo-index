"""Make `src/` importable (here and in subprocesses) without installing the package."""
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = str(REPO / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
ENV = {**os.environ, "PYTHONPATH": SRC + os.pathsep + os.environ.get("PYTHONPATH", ""), "PYTHONUTF8": "1"}
ENV.pop("REPO_INDEX_ROOT", None)
ENV.pop("REPO_INDEX_READ_GUARD", None)
