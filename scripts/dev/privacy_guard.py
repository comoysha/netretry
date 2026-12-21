#!/usr/bin/env python3
"""Static privacy and hygiene guard for tracked repository files.

Exits non-zero if any forbidden filename, hardcoded personal path, email address,
internal infrastructure marker, or secret/token pattern is detected.
Never prints the matched secret value itself.
"""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]

ALLOWED_USER_PLACEHOLDERS = {
    "username",
    "user",
    "name",
    "you",
    "yourname",
    "example",
    "alice",
    "bob",
    "runner",
}

ALLOWED_EMAIL_DOMAINS = (
    "example.com",
    "example.org",
    "example.test",
    "users.noreply.github.com",
)

FORBIDDEN_BASENAMES = {
    ".env",
    "config.env",
    "id_rsa",
    "id_ed25519",
}
FORBIDDEN_SUFFIXES = (".pem", ".key")

# Build sensitive patterns from fragments so this guard passes its own scan cleanly.
RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE " + r"KEY-----"),
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh" + r"[pousr]_[A-Za-z0-9]{20,}|github_" + r"pat_[A-Za-z0-9_]{20,})\b"),
    ),
    (
        "aws_access_key",
        re.compile(r"\bAK" + r"IA[0-9A-Z]{16}\b"),
    ),
    (
        "api_secret_token",
        re.compile(r"\bs" + r"k-[A-Za-z0-9]{24,}\b"),
    ),
    (
        "internal_ticket_id",
        re.compile(r"\bM" + r"U-\d+\b"),
    ),
    (
        "internal_tool_path",
        re.compile(r"dev-plat" + r"form/tools/gh" + r"net"),
    ),
    (
        "internal_machine_pair",
        re.compile(r"\bM" + r"4\s*/\s*M" + r"2\b"),
    ),
    (
        "personal_cloud_marker",
        re.compile(r"\biCl" + r"oud\b", re.IGNORECASE),
    ),
)

USER_PATH_RE = re.compile(r"/" + r"Users/([A-Za-z0-9._-]+)")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")


def tracked_files(root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        check=True,
    )
    items = [entry.decode("utf-8", "replace") for entry in proc.stdout.split(b"\0") if entry]
    # Also include unstaged new files inside the working tree? Wait: CI runs on tracked files.
    # For local pre-commit hygiene, scan tracked files only (spec requirement).
    return sorted(items)


def scan_file(root: Path, rel_path: str) -> list[str]:
    findings: list[str] = []
    name = Path(rel_path).name
    if name in FORBIDDEN_BASENAMES or name.endswith(FORBIDDEN_SUFFIXES):
        findings.append(f"{rel_path}: forbidden_filename ({name})")
        return findings

    full_path = root / rel_path
    if full_path.is_symlink() or not full_path.is_file():
        return findings

    try:
        raw = full_path.read_bytes()
    except OSError:
        return findings
    if b"\0" in raw:
        return findings

    text = raw.decode("utf-8", "replace")
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in USER_PATH_RE.finditer(line):
            user = match.group(1)
            if user.startswith("<") or user.lower() in ALLOWED_USER_PLACEHOLDERS:
                continue
            findings.append(f"{rel_path}:{lineno}: hardcoded_user_path")
        for match in EMAIL_RE.finditer(line):
            domain = match.group(1).lower()
            if domain in ALLOWED_EMAIL_DOMAINS or domain.endswith(".example"):
                continue
            token = line[match.start() : match.end()]
            # Ignore git SSH/SCP syntax like git@github.com:org/repo.git or Permission denied messages.
            if token.startswith("git@") and line[match.end() : match.end() + 1] == ":":
                continue
            # Ignore URL userinfo syntax like https://user:secret@github.com/path.
            prefix = line[: match.start()]
            if re.search(r"https?://[^/\s:@]+:$", prefix):
                continue
            findings.append(f"{rel_path}:{lineno}: email_address")
        for rule_name, pattern in RULES:
            if pattern.search(line):
                findings.append(f"{rel_path}:{lineno}: {rule_name}")
    return findings


def main() -> int:
    files = tracked_files(ROOT)
    violations: list[str] = []
    for rel_path in files:
        violations.extend(scan_file(ROOT, rel_path))
    if violations:
        print("Privacy guard failed:", file=sys.stderr)
        for item in violations:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(f"Privacy guard passed ({len(files)} tracked files scanned, 0 violations).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
