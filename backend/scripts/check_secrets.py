"""Scan tracked repository files for accidentally committed secrets (SCRUM-520)."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SKIP_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".woff", ".woff2", ".lock"}
)
_SKIP_NAMES = frozenset({"package-lock.json", "uv.lock"})

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("OpenAI project key", re.compile(r"sk-proj-[A-Za-z0-9_-]{20,}")),
    ("OpenAI secret key", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9]{32,}")),
    (
        "Private key block",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PRIVATE )?PRIVATE KEY-----"),
    ),
    ("age private key", re.compile(r"AGE-SECRET-KEY-(?:PQ-)?1[0-9A-Z]{50,}")),
    ("AWS access key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub PAT", re.compile(r"\bghp_[A-Za-z0-9]{36}\b")),
)


def scan_text(rel_path: str, text: str) -> list[str]:
    """Scan text from ``rel_path`` for potential committed secrets."""
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pattern in _PATTERNS:
            for match in pattern.finditer(line):
                token = match.group(0)
                if token.startswith("sk-test-") or "replace_with" in token:
                    continue
                findings.append(f"{rel_path}:{lineno}: potential {label}")
                break
    return findings


def scan_repository(repo_root: Path = _REPO_ROOT) -> list[str]:
    """Return human-readable findings for any tracked file containing a secret."""
    proc = subprocess.run(
        ["git", "ls-files"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    findings: list[str] = []
    for rel_path in proc.stdout.splitlines():
        path = repo_root / rel_path
        if not path.is_file():
            continue
        if path.name in _SKIP_NAMES or path.suffix.lower() in _SKIP_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        findings.extend(scan_text(rel_path, text))
    return findings


def main() -> int:
    findings = scan_repository()
    if findings:
        for item in findings:
            print(f"SECRET SCAN FAILURE: {item}", file=sys.stderr)
        return 1
    print("Secret scan passed: 0 potential secrets found in tracked files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
