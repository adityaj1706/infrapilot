"""A small, conservative check for obvious secrets in a prompt.

Prompts are sent to an external LLM, so a prompt that looks like it carries a
credential is refused before it is stored. The patterns only match shapes that
are almost never innocent: an AWS access key ID, a private key block, a GitHub
token, or "password"/"secret" followed by = or : and a value. A prompt that
merely mentions "password policy" or "secret management" passes.

This is a guard against accidents, not a scanner: it does not catch secrets
in other shapes. The caller reports the kind found, never the matched text.
"""
from __future__ import annotations

import re

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS access key ID", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"\b(?:ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,})\b")),
    # "db_password = hunter22", "client_secret: 'abc123'"; the value is 4+ non-space characters.
    ("password or secret value",
     re.compile(r"(?i)(?:password|passwd|secret)\w*\s*[:=]\s*[\"']?[^\s\"']{4,}")),
)


def find_secret(text: str) -> str | None:
    """Return the kind of the first obvious secret in `text`, or None."""
    for kind, pattern in _PATTERNS:
        if pattern.search(text):
            return kind
    return None


def secret_message(kind: str) -> str:
    return (f"the prompt looks like it contains a secret ({kind}); remove it and try again "
            "(prompts are sent to an external LLM)")
