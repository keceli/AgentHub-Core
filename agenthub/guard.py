"""Guardrails (design 6.7). Secret matching is a safety net, not a control."""
from __future__ import annotations

import re

MAX_FILE = 1024 * 1024
MAX_FOLDER = 20 * 1024 * 1024

SECRET_PATTERNS = [
    ("GitHub token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("AWS access key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("OpenAI/Anthropic key", re.compile(r"\bsk-(ant-)?[A-Za-z0-9_-]{20,}")),
    ("Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("password assignment", re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key)\s*[:=]\s*['\"]?[^\s'\"]{8,}")),
]


def find_secret(text: str) -> str | None:
    for name, pat in SECRET_PATTERNS:
        if pat.search(text):
            return name
    return None


def one_line(text: str, maxlen: int = 300) -> str:
    s = " ".join(text.split())
    return s if len(s) <= maxlen else s[: maxlen - 1] + "…"
