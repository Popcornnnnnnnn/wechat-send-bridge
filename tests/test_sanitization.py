from __future__ import annotations

import os
import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SENSITIVE_RE = re.compile(
    r"wxid_[a-z0-9]{8,}"
    r"|[A-Z0-9]{10}\.com"
    r"|/Users/[a-zA-Z0-9._-]+/"
    r"|sk-[A-Za-z0-9]{16,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|github_" r"pat_"
    r"|gho" r"_"
    r"|AK" r"IA"
    r"|BEGIN (?:RSA |EC |OPENSSH )?PRIVATE " r"KEY"
    r"|Bearer [A-Za-z0-9._-]{16,}"
)

PROHIBITED_TRACKED_RE = re.compile(
    r"\.(app|dylib|p12|pem|key|mobileprovision|provisionprofile)$|^version_bin/",
    re.IGNORECASE,
)


class TestSanitization(unittest.TestCase):
    def test_no_sensitive_patterns_in_workspace(self) -> None:
        matches: list[str] = []
        for root, dirs, files in os.walk(REPO_ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for name in files:
                path = Path(root) / name
                rel = path.relative_to(REPO_ROOT)
                if rel.as_posix() in ("wxsend", "wxsend.exe", ".git"):
                    continue
                if path.suffix in (".sqlite", ".sqlite-wal", ".sqlite-shm", ".pyc"):
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for lineno, line in enumerate(text.splitlines(), 1):
                    if SENSITIVE_RE.search(line):
                        matches.append(f"{rel.as_posix()}:{lineno}")
        self.assertEqual(matches, [], f"Sensitive pattern matched: {matches}")

    def test_no_prohibited_tracked_files(self) -> None:
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        bad = [
            line
            for line in proc.stdout.splitlines()
            if line and PROHIBITED_TRACKED_RE.search(line)
        ]
        self.assertEqual(bad, [], f"Prohibited tracked files: {bad}")

    def test_no_absolute_safety_claims(self) -> None:
        hits: list[str] = []
        for root, dirs, files in os.walk(REPO_ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for name in files:
                path = Path(root) / name
                rel = path.relative_to(REPO_ROOT)
                if path.suffix not in (".md", ".py", ".m", ".json"):
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
                for lineno, line in enumerate(text.splitlines(), 1):
                    low = line.lower()
                    if "100% safe" in low or "\u7edd\u5bf9\u4e0d\u5c01\u53f7" in line:
                        # Allow the explicit prohibition line in SAFETY.md and this check itself.
                        if rel.as_posix() == "SAFETY.md" and "claim" in low:
                            continue
                        if rel.as_posix() == "tests/test_sanitization.py":
                            continue
                        hits.append(f"{rel.as_posix()}:{lineno}")
        self.assertEqual(hits, [], f"Absolute safety claim found: {hits}")

    def test_sensitive_regex_catches_broadened_patterns(self) -> None:
        samples = [
            "/Us" + "ers/alice.smith-1/file",
            "-----" + "BEGIN RSA PRIVATE " + "KEY-----",
            "-----" + "BEGIN OPENSSH PRIVATE " + "KEY-----",
            "github_" + "pat_abc123",
            "gho" + "_abc123",
            "AK" + "IA1234567890",
        ]
        for sample in samples:
            self.assertIsNotNone(SENSITIVE_RE.search(sample), msg=f"missed {sample!r}")


if __name__ == "__main__":
    unittest.main()
