"""A single structured proposal per call, with explicit accounting and no conversation state."""

import hashlib
import json
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from . import _cli
from .privacy import assert_clean, sanitize_text

Response = dict[str, Any]
MockSource = Callable[[str], Response | str] | Sequence[Response | str]
TOKEN_FIELDS = {
    "input_tokens": ("input_tokens", "prompt_tokens"),
    "output_tokens": ("output_tokens", "completion_tokens"),
    "reasoning_tokens": ("reasoning_tokens", "reasoning_output_tokens", "thinking_tokens"),
    "cache_read_tokens": ("cache_read_tokens", "cached_input_tokens", "cached_tokens"),
    "total_tokens": ("total_tokens",),
}


@dataclass
class ProviderResult:
    status: str
    answer: Response | None
    tokens: dict[str, int | None]
    latency_seconds: float
    raw_error: str | None
    prompt_sha256: str
    parse_method: str | None
    tool_turn_detected: bool


def _usage(turns: list[dict]) -> dict[str, int | None]:
    result = {}
    for field, names in TOKEN_FIELDS.items():
        values = [next((t[n] for n in names if type(t.get(n)) is int), None) for t in turns]
        result[field] = sum(values) if values and None not in values else None
    if result["total_tokens"] is None:
        i, o = result["input_tokens"], result["output_tokens"]
        if i is not None and o is not None:
            result["total_tokens"] = i + o
    return result


def _error_status(detail: str) -> str:
    for status, pattern in (
        ("usage_limit", r"usage[ _-]limit|quota|out of credits"),
        ("rate_limited", r"rate[ _-]limit|\b429\b|resource_exhausted"),
        (
            "authentication_error",
            r"not logged|authenticat|not signed in|unauthorized|\b40[13]\b|login required",
        ),
        ("connection_error", r"connect|network|\b50[23]\b|stream disconnected|dns"),
        ("timeout", r"deadline exceeded|time[ -]?out|timed out"),
    ):
        if re.search(pattern, detail, re.I):
            return status
    return "provider_error"


def _parse_cli(provider: str, run: subprocess.CompletedProcess, result: ProviderResult) -> str:
    if provider == "agy":
        data = json.loads(run.stdout)
        result.tokens = _usage([data.get("usage") or {}])
        result.tool_turn_detected = bool(data.get("tool_calls")) or (data.get("num_turns") or 0) > 1
        failed = data.get("is_error") or str(data.get("status")).lower() in {
            "error",
            "failed",
            "failure",
            "timeout",
            "cancelled",
        }
        if failed:
            raise RuntimeError(str(data.get("error") or data.get("response") or data["status"]))
        response = data.get("response")
        return response if isinstance(response, str) else json.dumps(response)

    turns, errors, message = [], [], ""
    for line in run.stdout.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        kind, item = event.get("type"), event.get("item") or {}
        if kind == "turn.completed":
            turns.append(event.get("usage") or {})
        if kind in ("error", "turn.failed") or item.get("type") == "error":
            errors.append(str(event.get("error") or event.get("message") or item))
        if item.get("type") == "agent_message":
            message = item["text"]
        elif item.get("type") not in (None, "reasoning", "error"):
            result.tool_turn_detected = True
    result.tokens = _usage(turns)
    result.tool_turn_detected |= len(turns) > 1
    if errors and not message:
        raise RuntimeError("\n".join(errors))
    return message


def call_provider(
    provider: str,
    system: str,
    prompt: str,
    *,
    response_model: type[BaseModel],
    model: str | None = None,
    effort: str = "medium",
    timeout: float = 120,
    agy_schema: bool = False,
    mock: MockSource | None = None,
    iteration: int = 1,
) -> ProviderResult:
    """Mock callbacks receive the user prompt. A canned sequence uses one-based iteration."""
    if provider not in ("mock", "codex", "agy") or effort not in ("low", "medium", "high"):
        raise ValueError("unknown provider or effort")
    schema = response_model.model_json_schema()
    assert_clean(json.dumps(schema, ensure_ascii=False))
    payload = assert_clean(system) + "\n" + assert_clean(prompt)
    started = time.monotonic()
    result = ProviderResult(
        "ok", None, _usage([]), 0, None, hashlib.sha256(payload.encode()).hexdigest(), None, False
    )
    run = None
    try:
        if provider == "mock":
            if mock is None:
                raise ValueError("mock provider needs a callback or canned policies")
            value = mock(prompt) if callable(mock) else mock[iteration - 1]
            if isinstance(value, str):
                value = {"policy": value, "rationale": "mock"}
            message = json.dumps(value)
            result.tokens = dict.fromkeys(TOKEN_FIELDS, 0)
        else:
            run = _cli.invoke(provider, model, system, prompt, schema, effort, timeout, agy_schema)
            message = _parse_cli(provider, run, result)
            if run.returncode:
                raise RuntimeError(run.stderr or "provider exited unsuccessfully")
            if result.tool_turn_detected:
                raise RuntimeError("tool use or multiple turns detected")
        fenced = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n\s*```\s*", message, re.I | re.S)
        result.parse_method = "fenced" if fenced else "direct"
        value = json.loads(fenced[1] if fenced else message)
        result.answer = response_model.model_validate(value, strict=True).model_dump(mode="json")
    except subprocess.TimeoutExpired:
        result.status, result.raw_error = "timeout", f"provider exceeded {timeout:g}s"
    except ValidationError as exc:
        result.status = "invalid_schema"
        result.raw_error = sanitize_text(str(exc.errors(include_input=False, include_url=False)))[
            :1500
        ]
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        IndexError,
        KeyError,
        AttributeError,
    ) as exc:
        detail = str(exc)
        if run and run.returncode:
            detail = run.stderr + "\n" + run.stdout + "\n" + detail
        if isinstance(exc, json.JSONDecodeError) and not (run and run.returncode):
            result.status = "invalid_json"
        else:
            result.status = _error_status(detail)
        result.raw_error = sanitize_text(detail)[-2000:]
    result.latency_seconds = round(time.monotonic() - started, 4)
    return result
