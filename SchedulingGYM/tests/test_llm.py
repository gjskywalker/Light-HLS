"""Offline tests of provider receipts, disclosure checks and isolation options."""

import json
import subprocess
from pathlib import Path

import pytest

from llm import _cli
from llm.adapter import call_provider
from llm.privacy import assert_clean, sanitize_text
from stage1_eval.prompts import Proposal

POLICY = "def build_hyperblock(cdfg): return {}"


@pytest.mark.parametrize("provider", ["codex", "agy"])
def test_cli_parsing(monkeypatch, provider):
    response = json.dumps(dict(policy=POLICY, rationale="ok"))
    usage = dict(input_tokens=7, output_tokens=5, cached_input_tokens=2)
    if provider == "codex":
        usage["reasoning_output_tokens"] = 3
        output = "\n".join(
            map(
                json.dumps,
                [
                    dict(type="item.completed", item=dict(type="agent_message", text=response)),
                    dict(type="turn.completed", usage=usage),
                ],
            )
        )
    else:
        usage["thinking_tokens"] = 3
        output = json.dumps(dict(response=response, usage=usage))
    monkeypatch.setattr(_cli, "invoke", lambda *a: subprocess.CompletedProcess([], 0, output, ""))
    result = call_provider(provider, "system", "prompt", response_model=Proposal)
    assert result.status == "ok" and result.answer["policy"] == POLICY
    assert result.tokens == dict(
        input_tokens=7, output_tokens=5, cache_read_tokens=2, reasoning_tokens=3, total_tokens=12
    )


def test_clean_and_schema():
    for value in ("/home/alice/file", "/tmp/file", "Bearer abc123", "sk-testexamplekey"):
        with pytest.raises(ValueError):
            assert_clean(value)
        assert value not in sanitize_text(value)
    result = call_provider(
        "mock", "system", "prompt", response_model=Proposal, mock=[{"policy": 2}]
    )
    assert result.status == "invalid_schema" and result.answer is None


@pytest.mark.parametrize(
    "detail, expected",
    [
        ("out of credits", "usage_limit"),
        ("HTTP 429", "rate_limited"),
        ("unauthorized", "authentication_error"),
        ("network error", "connection_error"),
        ("deadline exceeded", "timeout"),
        ("unknown failure", "provider_error"),
    ],
)
def test_error_classification(detail, expected, monkeypatch):
    failed = subprocess.CompletedProcess([], 1, "", detail + " OPENAI_API_KEY=private-value")
    monkeypatch.setattr(_cli, "invoke", lambda *a: failed)
    result = call_provider("codex", "sys", "graph", response_model=Proposal)
    assert result.status == expected and result.answer is None
    assert "private-value" not in result.raw_error


def test_invalid_json_and_tool_detection(monkeypatch):
    run = subprocess.CompletedProcess([], 0, "unstructured response", "")
    monkeypatch.setattr(_cli, "invoke", lambda *a: run)
    assert call_provider("codex", "sys", "graph", response_model=Proposal).status == "invalid_json"
    run.stdout = json.dumps({"type": "item.completed", "item": {"type": "command_execution"}})
    result = call_provider("codex", "sys", "graph", response_model=Proposal)
    assert result.status == "provider_error" and result.tool_turn_detected and result.answer is None


@pytest.mark.parametrize("provider", ["agy", "codex"])
def test_ephemeral_profile(tmp_path, monkeypatch, provider):
    home = tmp_path / "host"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("TEST_SECRET", "not-for-provider")
    (home / "auth.json").write_text("fixture")
    (home / "config.toml").write_text("private")
    monkeypatch.setattr(_cli, "_executable", lambda _: Path("/usr/bin/true"))
    seen = []

    def fake_run(cmd, **kwargs):
        profile = Path(kwargs["cwd"])
        seen.append(profile)
        assert "TEST_SECRET" not in kwargs["env"] and str(home) not in cmd
        assert "--unshare-all" in cmd and "--share-net" in cmd and "--model" in cmd
        assert not (profile / ".codex/config.toml").exists()
        if provider == "codex":
            auth = profile / ".codex/auth.json"
            assert auth.read_text() == "fixture" and auth.stat().st_mode & 0o777 == 0o600
            assert {"--json", "--ephemeral", "--output-schema", "shell_tool", "plugins"} <= set(cmd)
            assert 'web_search="disabled"' in cmd and kwargs["input"] == "graph"
        else:
            assert not (profile / ".codex/auth.json").exists()
            assert {"-p", "--sandbox", "--json-schema", "--output-format"} <= set(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    _cli.invoke(provider, "model", "sys", "graph", {}, "medium", 10, True)
    assert not seen[0].exists() and (home / "auth.json").read_text() == "fixture"
