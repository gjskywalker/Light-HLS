"""Stateless JSON providers and independent, allow-listed feedback views."""
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from registry import RUN, assert_clean, read, save

SYSTEM = "Write a single cross-instance Python policy. Use only the structural input. Return exactly one JSON object."
MODES = ("outcome_only", "fixed_diagnostics", "active_query")
QUERIES = ("legality", "redundancy", "cost")
FIELDS = {"legality": ("legality_funnel",), "redundancy": ("rtl_changed_rate", "unique_rtl_count"),
          "cost": ("compile_calls", "sim_calls", "wall_seconds")}


def feedback(report, mode, query=None):
    view = {"valid_count": report["valid_count"], "score": report["deployed_geomean_ratio"]}
    if mode == "fixed_diagnostics":
        view["legality"] = report["legality_funnel"]
    elif mode == "active_query":
        if query is not None and query not in QUERIES:
            raise ValueError("unknown diagnostic query")
        if query:
            values = report.get("cost", {}) if query == "cost" else report
            view[query] = {k: values[k] for k in FIELDS[query]}
    elif mode != "outcome_only":
        raise ValueError("unknown feedback mode")
    return assert_clean(view)


def call(provider, model, prompt, *, probe=False, timeout=120):
    system = "Return only JSON." if probe else SYSTEM
    start = time.monotonic()
    info = dict(provider=provider, model=model, status="unavailable", input_tokens=None,
                output_tokens=None, reasoning_tokens=None, wall_seconds=0)
    if not shutil.which(provider):
        return None, info
    message = json.dumps(assert_clean(prompt), ensure_ascii=False)
    with tempfile.TemporaryDirectory(prefix="bench-session-", dir="/tmp") as work:
        env = {**os.environ, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "DISABLE_TELEMETRY": "1"}
        if provider == "codex":
            # Use only the account credential in the temporary profile; exclude
            # local skills, workspace instructions, MCP configuration and history.
            profile=Path(work)/"profile"
            profile.mkdir()
            auth=Path(os.environ.get("CODEX_HOME",Path.home()/".codex"))/"auth.json"
            if auth.is_file():
                (profile/"auth.json").symlink_to(auth)
            env["CODEX_HOME"]=str(profile)
            model_instructions=Path(work)/"instructions.txt"
            model_instructions.write_text(system)
            args = ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config",
                    "--ignore-rules", "--json", "--sandbox", "read-only", "--disable", "shell_tool",
                    "--disable", "plugins", "--disable", "multi_agent", "--disable", "code_mode",
                    "--disable","unified_exec","--enable","skip_host_skill_discovery","-c","project_doc_max_bytes=0",
                    "-c", "web_search=\"disabled\"", "-c", "model_instructions_file="+json.dumps(str(model_instructions)),
                    "-c", "model_reasoning_effort=\"low\""]
        elif provider == "claude":
            args = ["claude", "-p", "--no-session-persistence", "--output-format", "json", "--tools", "",
                    "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
                    "--setting-sources", "", "--system-prompt", system, "--effort", "low"]
            if probe:
                env.update(CLAUDE_CODE_MAX_OUTPUT_TOKENS="128", MAX_THINKING_TOKENS="0",
                           CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING="1", CLAUDE_CODE_MAX_RETRIES="0")
        else:
            raise ValueError("unknown provider")
        if model:
            args += ["--model", model]
        process = subprocess.Popen(args, cwd=work, env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        answer = None
        try:
            out, err = process.communicate(message, timeout=timeout)
            if provider == "claude":
                data = json.loads(out)
                usage = data.get("usage", {})
                if "input_tokens" in usage:
                    info["input_tokens"] = sum(usage.get(k, 0) for k in
                        ("input_tokens","cache_creation_input_tokens","cache_read_input_tokens"))
                info.update(output_tokens=usage.get("output_tokens"), model=next(iter(data.get("modelUsage", {})), model))
                result = data.get("result", "")
            else:
                events = [json.loads(line) for line in out.splitlines() if line.strip()]
                result = ""
                for event in events:
                    item = event.get("item", {})
                    if item.get("type") == "agent_message":
                        result = item.get("text", "")
                    if "usage" in event:
                        for k in ("input_tokens","output_tokens","reasoning_tokens"):
                            info[k] = event["usage"].get(k)
                        if info["reasoning_tokens"] is None:
                            info["reasoning_tokens"]=event["usage"].get("reasoning_output_tokens")
            if process.returncode or (provider == "claude" and data.get("is_error")):
                detail = (result + err + out).lower()
                info["status"] = next((label for needle,label in (
                    ("not logged", "not_authenticated"), ("authentication", "authentication_error"),
                    ("rate limit", "rate_limited"), ("connection", "connection_error"),
                    ("usage limit", "usage_limit")) if needle in detail), "provider_error")
            else:
                answer = json.loads(result)
                if not isinstance(answer, dict):
                    raise ValueError("expected object")
                info["status"] = "ok"
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            info["status"] = "timeout"
        except (ValueError, TypeError):
            info["status"] = "invalid_json" if process.returncode == 0 else "cli_error"
        info.update(exit_code=process.returncode, wall_seconds=round(time.monotonic()-start, 4))
        return answer, info


def model_catalog():
    try:
        p=subprocess.run(["codex","debug","models"],capture_output=True,text=True,timeout=15)
        payload=json.loads(p.stdout)
        items=payload["models"] if isinstance(payload,dict) else payload
        return dict(catalog_status="ok",model_ids=[m["slug"] for m in items])
    except (OSError,ValueError,KeyError,subprocess.SubprocessError):
        return dict(catalog_status="unavailable",model_ids=[])


def inspect_providers():
    # One inference across both providers. Re-running baselines never sends a prompt.
    import fcntl
    RUN.mkdir(parents=True, exist_ok=True)
    receipt = RUN / "provider_probe.json"
    with (RUN / "probe.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if receipt.exists():
            result=read(receipt)
            if result["codex"].get("installed") and "catalog_status" not in result["codex"]:
                result["codex"].update(model_catalog())
                save(receipt,result)
            return result
        result = {}
        for provider in ("codex", "claude"):
            row = result[provider] = {"installed": bool(shutil.which(provider)), "inference_calls": 0}
            if not row["installed"]:
                continue
            try:
                row["version"] = subprocess.check_output([provider,"--version"], text=True, timeout=8).strip()
                auth = [provider, "login", "status"] if provider=="codex" else [provider,"auth","status","--json"]
                p = subprocess.run(auth, capture_output=True, text=True, timeout=12)
                row["logged_in"] = (p.returncode==0 and "logged in" in (p.stdout+p.stderr).lower()
                                    if provider=="codex" else bool(json.loads(p.stdout).get("loggedIn")))
                if provider == "codex":
                    cache = Path(os.environ.get("CODEX_HOME", Path.home()/".codex"))/"models_cache.json"
                    row["cached_models"] = [m["slug"] for m in read(cache)["models"]] if cache.is_file() else []
                    row["probe_status"] = "local_catalog"
                    row.update(model_catalog())
            except (OSError, ValueError, subprocess.SubprocessError, KeyError):
                row["probe_status"] = "preflight_failed"
        c = result["claude"]
        if c.get("logged_in"):
            c.update(inference_calls=1, probe_status="attempt_reserved")
            save(receipt, result)
            reply, info = call("claude", None, 'Return {"ok":true}.', probe=True, timeout=40)
            c.update(probe_status=info["status"], reply_matches=reply=={"ok":True}, usage=info)
        else:
            c.setdefault("probe_status", "unavailable")
        save(receipt, result)
        return result
