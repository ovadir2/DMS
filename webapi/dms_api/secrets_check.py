"""Is there a secret in the repository? Asked before every build is qualified (SQA-R7).

A key, a certificate or a password in git is the one mistake that cannot be undone by a later commit, so
it is looked for mechanically. What is looked for is a secret with a *value*: the word DMS_API_KEYS in a
comment, an example with 9f3c... in it, or a placeholder in angle brackets are how the settings are
documented, and a check that shouts at those is a check people learn to ignore.

    py -m dms_api.secrets_check
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Each one is a secret that has been written down, not the name of a setting.
PATTERNS = (
    ("an application key with a value", re.compile(r"DMS_API_KEYS\s*=\s*\S*[A-Za-z0-9]{8,}\S*:", re.I)),
    ("a private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----")),
    ("a client secret", re.compile(r"client_secret\s*[=:]\s*[\"']?[A-Za-z0-9~._-]{10,}", re.I)),
    ("a password", re.compile(r"password\s*[=:]\s*[\"'][^\"'<$%{][^\"']{5,}[\"']", re.I)),
    ("a certificate thumbprint with a value", re.compile(r"CERT_THUMBPRINT\s*=\s*[A-Fa-f0-9]{20,}")),
)
# What is documentation rather than a secret: a placeholder, an example cut short, an obvious sample.
NOT_A_SECRET = re.compile(r"<[^>]*>|\.\.\.|xxxx|example|placeholder|your[-_ ]?key", re.I)
SKIP = (".md", ".png", ".jpg", ".ico", ".xlsx", ".pdf", ".docx")


def tracked() -> list[str]:
    out = subprocess.run(["git", "-C", ROOT, "ls-files"], capture_output=True, text=True, timeout=60)
    return [f for f in out.stdout.splitlines() if f and not f.lower().endswith(SKIP)]


def findings() -> list[str]:
    """Every line that holds what looks like a real secret, as 'file:line: why'."""
    out = []
    for rel in tracked():
        path = os.path.join(ROOT, *rel.split("/"))
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines, 1):
            if NOT_A_SECRET.search(line) or line.lstrip().startswith(("#", "//", "*")):
                continue
            for why, pattern in PATTERNS:
                if pattern.search(line):
                    out.append(f"{rel}:{i}: {why}")
                    break
    return out


if __name__ == "__main__":   # pragma: no cover - the command
    found = findings()
    for one in found:
        print(one)
    print(f"{len(found)} line(s) that look like a secret" if found else "no secret in the repository")
    sys.exit(1 if found else 0)
