"""Stateless JSON providers and independent, allow-listed feedback views."""
import fcntl
import hashlib
import json
import re
import uuid
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from registry import HERE, LEGACY_RUN, PHASE3, assert_clean, read, save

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


TOKEN_KEYS = ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens", "total_tokens")
TRANSIENT = {"rate_limited", "usage_limit", "authentication_error", "connection_error"}
SCHEMA_POLICY = {"policy": {"type": "string"}}


def parse_response(text):
    try:
        return json.loads(text), "direct"
    except json.JSONDecodeError:
        m = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n\s*```\s*", text, re.S | re.I)
        if not m:
            raise
        return json.loads(m[1]), "fenced"


def sandbox(provider, work, state):
    """Mount the CLI and an ephemeral credential profile in a fresh process namespace."""
    binary = Path(shutil.which(provider)).resolve()
    if provider == "codex" and binary.suffix == ".js":
        binary, = binary.parents[1].glob("node_modules/@openai/codex-*/vendor/*/bin/codex")
    args = ["bwrap", "--die-with-parent", "--unshare-all", "--share-net", "--new-session",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--bind", work, work, "--bind", state, "/profile", "--ro-bind", binary, "/cli/"+provider,
            "--chdir", work, "--clearenv", "--setenv", "HOME", "/profile", "--setenv", "LANG", "C.UTF-8",
            "--setenv", "PATH", "/cli:/usr/bin:/bin", "--setenv", "CODEX_HOME", "/profile/.codex"]
    for key in ("http_proxy","https_proxy","no_proxy","HTTP_PROXY","HTTPS_PROXY","NO_PROXY"):
        if os.environ.get(key):
            args += ["--setenv", key, os.environ[key]]
    for path in ("/etc/ssl", "/etc/hosts", "/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/passwd",
                 "/etc/group", "/etc/localtime", "/etc/ca-certificates"):
        if Path(path).exists():
            args += ["--ro-bind", str(Path(path).resolve()), path]
    credentials = {
        "codex": [(".codex/auth.json", Path(os.environ.get("CODEX_HOME", Path.home()/".codex"))/"auth.json")],
        "agy": [(s, Path.home()/s) for s in (".gemini/antigravity-cli/antigravity-oauth-token",
                ".gemini/antigravity-cli/installation_id", ".config/antigravity/credential-user-scope")],
        "claude": [(".claude/.credentials.json",Path.home()/".claude/.credentials.json")]}
    for dest, src in credentials[provider]:
        if src.is_file():
            (state/dest).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, state/dest)
            (state/dest).chmod(0o600)
    return list(map(str, args)) + ["/cli/"+provider]


def error_status(detail):
    detail = detail.lower()
    for label, needles in (
        ("rate_limited", ("rate limit","rate_limit","429","resource_exhausted")),
        ("usage_limit", ("usage limit","quota","out of credits","usage_limit")),
        ("authentication_error", ("not logged","authenticat","not signed in","unauthorized","401","403","login required")),
        ("connection_error", ("connection","network","timed out connecting","503","502","stream disconnected")),
        ("timeout", ("deadline exceeded","print timeout","timed out"))):
        if any(n in detail for n in needles):
            return label
    return "provider_error"


def safe_event(line):
    try:
        return json.loads(line)
    except ValueError:
        return None


def quota_reset_time(message, observed):
    if "individual quota reached" not in message.lower():
        return None
    match=re.search(r"resets in\s+((?:\d+\s*[hms]\s*)+)",message,re.I)
    if not match:
        return None
    seconds=sum(int(n)*{"h":3600,"m":60,"s":1}[unit.lower()]
                for n,unit in re.findall(r"(\d+)\s*([hms])",match[1],re.I))
    return observed+seconds+3


def wait_for_admission(provider,model):
    path=PHASE3/"r1_agy_quota.json"
    if provider=="agy" and model and model.endswith("-low"):
        while path.is_file():
            delay=read(path)["resume_epoch"]-time.time()
            if delay<=0:
                break
            time.sleep(min(60,delay))


def record_quota_reset(epoch,attempt_id):
    path=PHASE3/"r1_agy_quota.json"
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if not path.is_file() or read(path)["resume_epoch"]<epoch:
            save(path,dict(resume_epoch=epoch,source_attempt=attempt_id))


def attempt(provider, model, prompt, schema, timeout, effort, agy_schema=False):
    started = time.monotonic()
    info = dict.fromkeys(TOKEN_KEYS)
    info.update(status="unavailable", conversation_id=None, num_turns=None, tool_turn_detected=False,
                attempt_id=uuid.uuid4().hex, timeout_seconds=timeout)
    answer = None
    out = err = ""
    with tempfile.TemporaryDirectory(dir="/tmp",prefix="bench-session-") as work, tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        system = assert_clean(SYSTEM+" Do not call any tools or read files.")
        message = json.dumps(assert_clean(prompt),ensure_ascii=False)
        info.update(prompt_sha256=hashlib.sha256(message.encode()).hexdigest())
        (state/"schema.json").write_text(json.dumps(schema))
        (state/"instructions.txt").write_text(system)
        cmd = sandbox(provider, work, state)
        if provider == "codex":
            cmd += ["exec","--ephemeral","--skip-git-repo-check","--ignore-user-config","--ignore-rules",
                    "--json","--sandbox","read-only","--disable","shell_tool","--disable","plugins",
                    "--disable","multi_agent","--disable","code_mode","--disable","unified_exec",
                    "--enable","skip_host_skill_discovery","-c","project_doc_max_bytes=0","-c",'web_search="disabled"',
                    "-c",'model_instructions_file="/profile/instructions.txt"',"-c","model_reasoning_effort="+json.dumps(effort),
                    "--output-schema","/profile/schema.json"]
        elif provider == "agy":
            cmd += ["-p",system+"\n"+message,"--output-format","json","--disable-slash-commands",
                    "--sandbox","--print-timeout",f"{timeout}s"]
            if agy_schema:
                cmd += ["--json-schema","/profile/schema.json"]
        elif provider == "claude":
            cmd += ["-p","--no-session-persistence","--output-format","json","--tools","","--strict-mcp-config",
                    "--mcp-config",'{"mcpServers":{}}',"--disable-slash-commands","--setting-sources","",
                    "--system-prompt",system,"--effort",effort]
        else:
            raise ValueError("unknown provider")
        if model:
            cmd += ["--model",model]
        process = subprocess.Popen(cmd,cwd=work,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE,text=True,start_new_session=True)
        try:
            out,err = process.communicate(message if provider!="agy" else "",timeout=timeout+3)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid,signal.SIGKILL)
            out,err = process.communicate()
            info["status"]="timeout"
        info["exit_code"]=process.returncode
        result = ""
        try:
            if provider == "codex":
                turns = []
                for line in out.splitlines():
                    event=json.loads(line)
                    if event.get("thread_id"):
                        info["conversation_id"]=event["thread_id"]
                    if event["type"]=="turn.completed":
                        turns.append(event["usage"])
                    item=event.get("item",{})
                    if item.get("type")=="agent_message":
                        result=item["text"]
                    elif item.get("type") not in (None,"reasoning","error"):
                        info["tool_turn_detected"]=True
                info["num_turns"]=len(turns)
                if turns:
                    for k,field in zip(TOKEN_KEYS,("input_tokens","output_tokens","reasoning_output_tokens","cached_input_tokens","total_tokens")):
                        values=[u.get(field,u.get(k)) for u in turns]
                        info[k]=sum(values) if all(isinstance(v,int) for v in values) else None
                    if info["total_tokens"] is None and all(info[k] is not None for k in TOKEN_KEYS[:2]):
                        info["total_tokens"]=info["input_tokens"]+info["output_tokens"]
            else:
                data=json.loads(out)
                usage=data.get("usage",{})
                for k in TOKEN_KEYS:
                    info[k]=usage.get("thinking_tokens" if k=="reasoning_tokens" else k)
                if provider=="claude":
                    info["reported_model"]=next(iter(data.get("modelUsage",{})),model)
                    if "input_tokens" in usage:
                        info["input_tokens"]=sum(usage.get(k,0) for k in ("input_tokens","cache_creation_input_tokens","cache_read_input_tokens"))
                info.update(num_turns=data.get("num_turns"),conversation_id=data.get("conversation_id",data.get("session_id")),
                            provider_status=data.get("status"),duration_seconds=data.get("duration_seconds"))
                result=data.get("response" if provider=="agy" else "result","")
            if info["status"] != "timeout":
                if process.returncode or (provider!="codex" and (data.get("is_error") or str(data.get("status","")).lower() in ("error","failed","failure","timeout","cancelled"))):
                    info["status"]=error_status(out+" "+err)
                else:
                    answer,info["parse_method"]=parse_response(result)
                    info["status"]="ok" if isinstance(answer,dict) and all(
                        type(answer.get(k)) is (bool if v["type"]=="boolean" else str) for k,v in schema["properties"].items()
                    ) and set(answer)==set(schema["properties"]) and all(
                        answer[k] in v["enum"] for k,v in schema["properties"].items() if "enum" in v) else "invalid_schema"
                    if info["status"]!="ok":
                        answer=None
        except (ValueError,TypeError,KeyError,AttributeError) as exc:
            if info["status"]!="timeout":
                info["status"]=error_status(out+" "+err) if process.returncode else "invalid_json"
            info["parse_error"]=type(exc).__name__
        if provider=="codex":
            info["cli_events"]=[e for line in out.splitlines() if line.startswith("{")
                                for e in [safe_event(line)] if e and (e.get("type") in ("error","turn.failed") or
                                e.get("item",{}).get("type")=="error")]
        info["tool_turn_detected"] |= (info.get("num_turns") or 0)>1
        if provider=="agy":
            local=state/".gemini/antigravity-cli"
            sessions=list((local/"conversations").glob("*.db"))
            if not info.get("conversation_id") and len(sessions)==1:
                info.update(conversation_id=sessions[0].stem,conversation_id_source="local_session_filename")
            logfile=local/"cli.log"
            if logfile.is_file():
                original=logfile.read_bytes()
                info["cli_log_sha256"]=hashlib.sha256(original).hexdigest()
                log=original.decode(errors="replace")
                # Retain diagnostic lines with credential and account identifiers removed.
                log=re.sub(r"[\w.+-]+@[\w.-]+","[account]",log)
                log=re.sub(r"(?i)(bearer\s+|access_token[=:\s]+|refresh_token[=:\s]+)[^\s,]+",r"\1[redacted]",log)
                target=PHASE3/"provider_logs"/(info["attempt_id"]+".log")
                target.parent.mkdir(parents=True,exist_ok=True)
                target.write_text(log)
                info["cli_retry_lines"]=sum(bool(re.search(r"\bretry(?:ing)?\b",l,re.I)) for l in log.splitlines())
        if provider=="agy" and model.endswith("-low") and info["status"]=="rate_limited":
            reset=quota_reset_time(err+" "+out,time.time())
            if reset:
                info["quota_resume_epoch"]=reset
                record_quota_reset(reset,info["attempt_id"])
        info["wall_seconds"]=round(time.monotonic()-started,4)
        save(PHASE3/"provider_attempts"/(info["attempt_id"]+".json"),
             dict(receipt=info, stdout=out,stderr=err,prompt=prompt,schema=schema,
                  flags=["<prompt>" if token==system+"\n"+message else token for token in
                         cmd[cmd.index("/cli/"+provider,cmd.index("--clearenv"))+1:]]))
    return answer,info


def call(provider, model, prompt, *, probe=False, timeout=180, effort="medium", agy_schema=False):
    properties = {"ok":{"type":"boolean"}} if probe else dict(SCHEMA_POLICY)
    if isinstance(prompt,dict) and "query_options" in prompt:
        properties["query"]={"type":"string","enum":list(QUERIES)}
    schema=dict(type="object",properties=properties,required=list(properties),additionalProperties=False)
    attempts=[]
    start=time.monotonic()
    delays=iter((0,3,8,20))
    delay=next(delays)
    while True:
        wait_for_admission(provider,model)
        time.sleep(delay)
        if not shutil.which(provider):
            row=dict.fromkeys(TOKEN_KEYS)
            row.update(status="unavailable",num_turns=None,conversation_id=None,tool_turn_detected=False)
            reply=None
        else:
            reply,row=attempt(provider,model,prompt,schema,timeout,effort,agy_schema)
        attempts.append(dict(row,backoff_seconds=delay))
        if row.get("quota_resume_epoch"):
            delay=0
            continue
        delay=next(delays,None)
        if row["status"] not in TRANSIENT or delay is None:
            break
    ledger={k:(sum(r[k] for r in attempts) if all(r.get(k) is not None for r in attempts) else None) for k in TOKEN_KEYS}
    actual_effort=(model.rsplit("-",1)[-1] if provider=="agy" and model and model.rsplit("-",1)[-1]
                   in ("low","medium","high","xhigh","max") else effort)
    return reply,dict(row,**ledger,provider=provider,model=row.get("reported_model") or model,requested_model=model,
                      reasoning_effort=actual_effort,requested_effort=effort,
                      retries=len(attempts)-1,attempts=attempts,wall_seconds=time.monotonic()-start)


def inspect_providers():
    PHASE3.mkdir(parents=True,exist_ok=True)
    path=PHASE3/"provider_probe.json"
    with (PHASE3/"probe.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        result=read(path) if path.exists() else (read(LEGACY_RUN/"provider_probe.json")
                                                  if (LEGACY_RUN/"provider_probe.json").exists() else {})
        if not result and (HERE/"wp2b_baselines_20261203.json").exists():
            result.update(read(HERE/"wp2b_baselines_20261203.json").get("provider_probe",{}))
        for provider in ("codex","claude","agy"):
            if provider in result:
                continue
            row=result[provider]=dict(installed=bool(shutil.which(provider)),inference_calls=0)
            if row["installed"]:
                row["version"]=subprocess.check_output([provider,"--version"],text=True,timeout=15).strip()
                if provider in ("codex","agy"):
                    p=subprocess.run([provider,*(["debug","models"] if provider=="codex" else ["models"])],
                                     capture_output=True,text=True,timeout=45)
                    row.update(catalog_status="ok" if p.returncode==0 else "error",catalog_error=p.stderr if p.returncode else None,
                               model_ids=([m["slug"] for m in json.loads(p.stdout)["models"]] if provider=="codex" else
                                          [l.split()[0] for l in p.stdout.splitlines() if "\t" in l]) if not p.returncode else [])
                if provider=="agy":
                    reply,info=call(provider,"gemini-4-neon-medium",'Return {"ok":true}. Do not use tools.',probe=True,timeout=45,agy_schema=True)
                    row.update(probe_status=info["status"],reply_matches=reply=={"ok":True},usage=info,inference_calls=len(info["attempts"]))
        save(path,result)
        compat=PHASE3/"agy_compatibility.json"
        if result.get("agy",{}).get("installed") and not compat.exists():
            reply,info=call("agy","gemini-4-neon-medium",'Return {"ok":true}. Do not use tools.',probe=True,timeout=45)
            save(compat,dict(reply=reply,receipt=info))
        return result
