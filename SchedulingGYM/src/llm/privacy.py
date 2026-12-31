"""Fail closed on host identifiers in outbound prompts. Redact untrusted diagnostics."""

import re

_SENSITIVE = re.compile(
    r"""(?ix)
    -----BEGIN\s+[\w ]*PRIVATE\s+KEY-----.*?-----END\s+[\w ]*PRIVATE\s+KEY-----
    |\b(?:bearer\s+|(?:[\w-]+[_-])?(?:access[_-]?token|refresh[_-]?token|id_token|
        api[_-]?key|password|secret|authorization|cookie)["']?\s*[:=]\s*["']?
        (?:(?:bearer|basic)\s+)?)[^\s"',;]+
    |\b(?:sk-|gh[pousr]_|github_pat_|AIza|AKIA)[\w-]{8,}
    |\beyJ[\w-]+\.[\w-]+\.[\w-]+
    |[\w.+-]+@[\w.-]+\.[a-z]{2,}
    |(?:https?|socks5?)://[^\s"']+
    |(?<![\w/])(?:[a-z]:[\\/]|~?/|\.\./)(?![ /\s])[^\s"',)}\]]+
    |\b(?:[\w.-]+/)+[\w.-]+\.(?:py|json|cpp|ll|toml|yaml|txt|md|pem|key)\b
    |\b(?:SchedulingGYM|Light[_-]HLS|model_adapters\.py|registry\.py|auth\.json)\b
    """,
    re.DOTALL,
)


def sanitize_text(text: str) -> str:
    return _SENSITIVE.sub("[redacted]", text)


def assert_clean(text: str) -> str:
    if sanitize_text(text) != text:
        raise ValueError("potential secret, host path or repository identifier in prompt")
    return text
