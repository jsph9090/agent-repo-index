"""Leak gate: the tree carries no private brand, person, account, path or internal ticket identifiers.

Private words are stored as hashes so that this file does not disclose them.
"""
import getpass
import hashlib
import re
import subprocess
import unittest

from _path import REPO

# sha256[:16] of lower-cased words; INSIDE words also match inside longer strings, WHOLE words only alone
INSIDE = {  # length -> hashes
    7: {"b79e4d8c6668ef8d"},
    8: {"516584071d628a04", "951fc80d6ca21219", "98a4b57afbf9958b"},
    9: {"1c4478fb09f618bf"},
}
WHOLE = {"b34eca93e96b8570"}
PATTERNS = {
    "email": re.compile(r"[A-Za-z0-9._%+-]+@(?!example\.com\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "long id": re.compile(r"(?<![\w.])\d{10,18}(?![\w.])"),
    "account id": re.compile(r"\bact_\d{6,}"),
    "user path": re.compile(r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)\w|/(?:home|Users)/[a-z]\w+/"),
    "ticket id": re.compile(r"\b(?:T-\d{8}-\d{3}|TKT-\d+|T-\d{3}|LSN-\d+)\b"),
    "source project": re.compile(r"\bmac[_]os\b|\.[/]mac\b|\bMAC[_][A-Z]|brand[-]os"),
}


def _hash(word: str) -> str:
    return hashlib.sha256(word.encode("utf-8")).hexdigest()[:16]


def tree_files():
    proc = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=REPO,
                          capture_output=True, timeout=30)
    if proc.returncode == 0:
        return [REPO / p for p in proc.stdout.decode("utf-8").split("\0") if p]
    skip = {".git", ".repo-index", "__pycache__", ".venv", "dist", "build", "local"}
    return [p for p in REPO.rglob("*") if p.is_file() and not skip & set(p.relative_to(REPO).parts)]


def leaks(text: str, user: str = "") -> list:
    found = [label for label, rx in PATTERNS.items() if rx.search(text)]
    low = text.lower()
    for word in set(re.findall(r"[a-z]+", low)):
        if _hash(word) in WHOLE or any(
            _hash(word[i : i + size]) in hashes
            for size, hashes in INSIDE.items() for i in range(len(word) - size + 1)
        ):
            found.append("private word")
            break
    if len(user) >= 4 and user.lower() in low:
        found.append("local user name")
    return found


class NoLeakTests(unittest.TestCase):
    def test_tree_is_clean(self):
        user = getpass.getuser()
        if user.lower() in {"root", "user", "admin", "runner"}:
            user = ""
        bad = []
        for path in tree_files():
            if not path.is_file():
                continue
            rel = path.relative_to(REPO).as_posix()
            for n, line in enumerate([rel, *path.read_text(encoding="utf-8", errors="ignore").splitlines()]):
                bad += [f"{rel}:{n}: {label}" for label in leaks(line, user)]
        self.assertEqual(bad, [])

    def test_detector_catches_patterns(self):
        samples = ["a" + "@" + "corp.test", "1234" * 3, "act_" + "123456", "C:" + "\\Users\\bob",
                   "T-" + "20260101-001", "./" + "mac"]
        for sample in samples:
            self.assertTrue(leaks(sample), sample)


if __name__ == "__main__":
    unittest.main()
