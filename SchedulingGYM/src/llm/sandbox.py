"""Run policy code outside the host interpreter, filesystem and network."""

import json
import math
import subprocess
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from ._rpc import exchange, remaining, solver_host
from ._worker import ALLOWED as ALLOWED_IMPORTS
from .privacy import sanitize_text

__all__ = ["ALLOWED_IMPORTS", "SandboxResult", "run_policy", "run_schedule_policy"]


@dataclass
class SandboxResult:
    ok: bool
    output: object
    error_kind: str | None
    error_message: str | None
    runtime_seconds: float
    solver_calls: int = 0


def _command() -> list[str]:
    python = "/usr/bin/python3"
    return [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--tmpfs",
        "/tmp",
        "--chdir",
        "/tmp",
        "--ro-bind",
        "/usr/lib",
        "/usr/lib",
        "--ro-bind-try",
        "/usr/lib64",
        "/usr/lib64",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--ro-bind",
        python,
        python,
        "--ro-bind",
        str(Path(__file__).with_name("_worker.py").resolve()),
        "/worker.py",
        python,
        "-ISB",
        "/worker.py",
    ]


def _failure(err, code: int) -> tuple[str, str]:
    err.seek(0)
    message = err.read(2048).decode(errors="replace").strip()
    prefix, _, reason = message.partition(": ")
    if prefix in ("ast", "runtime", "serialization"):
        return prefix, reason
    return "sandbox", message or f"worker exited {code}"


def run_policy(policy: str, cdfg: dict, timeout: float = 15) -> SandboxResult:
    """No host fallback. The worker checks the AST before executing the source."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("sandbox timeout must be finite and positive")
    started = time.monotonic()
    output = kind = detail = None
    try:
        payload = json.dumps({"policy": policy, "cdfg": cdfg}, allow_nan=False).encode()
        # Regular files let RLIMIT_FSIZE cap even a runaway worker's output.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            run = subprocess.run(
                _command(),
                input=payload,
                stdout=out,
                stderr=err,
                env={},
                timeout=timeout,
            )
            if run.returncode:
                kind, detail = _failure(err, run.returncode)
            else:
                out.seek(0)
                output = json.load(out)
    except subprocess.TimeoutExpired:
        kind, detail = "timeout", f"policy exceeded {timeout:g}s"
    except (ValueError, OSError, RecursionError) as exc:
        kind, detail = "sandbox", str(exc)
    return SandboxResult(
        kind is None,
        output,
        kind,
        sanitize_text(detail) if detail else None,
        round(time.monotonic() - started, 4),
    )


def run_schedule_policy(
    policy: str,
    hyperblock: dict,
    device: dict,
    cdfg: dict,
    *,
    timeout: float = 20,
    max_solver_calls: int = 200,
    solver_timeout: float = 5.0,
) -> SandboxResult:
    """Broker only solve requests. The wall clock covers worker I/O and all host work."""
    if not all(math.isfinite(t) and t > 0 for t in (timeout, solver_timeout)):
        raise ValueError("timeouts must be finite and positive")
    if type(max_solver_calls) is not int or max_solver_calls < 0:
        raise ValueError("max_solver_calls must be a nonnegative integer")
    started = time.monotonic()
    deadline = started + timeout
    calls = 0
    output = kind = detail = host = None
    request = dict(mode="stage2", policy=policy, hyperblock=hyperblock, device=device, cdfg=cdfg)
    try:
        with ExitStack() as stack:
            err = stack.enter_context(tempfile.TemporaryFile())
            proc = stack.enter_context(
                subprocess.Popen(
                    _command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, env={}
                )
            )
            stack.callback(proc.kill)
            while True:
                try:
                    message = exchange(proc, request, deadline)
                except (EOFError, BrokenPipeError):
                    kind, detail = _failure(err, proc.wait(timeout=remaining(deadline)))
                    break
                if "done" in message:
                    code = proc.wait(timeout=min(0.5, remaining(deadline)))
                    if code:
                        kind, detail = _failure(err, code)
                    else:
                        output = message["done"]
                    break
                if message.get("rpc") != "solve":
                    raise ValueError("unknown sandbox RPC")
                calls += 1
                if calls > max_solver_calls:
                    kind, detail = "runtime", "solver call limit exceeded"
                    break
                if host is None:
                    host = stack.enter_context(solver_host())
                message.update(limit=solver_timeout, deadline=deadline)
                request = exchange(host, message, deadline)
            remaining(deadline)
    except (TimeoutError, subprocess.TimeoutExpired):
        output, kind, detail = None, "timeout", f"policy exceeded {timeout:g}s"
    except (ValueError, TypeError, OSError, EOFError, RecursionError, OverflowError) as exc:
        output, kind, detail = None, "sandbox", str(exc)
    return SandboxResult(
        kind is None,
        output,
        kind,
        sanitize_text(detail) if detail else None,
        round(time.monotonic() - started, 4),
        solver_calls=calls,
    )
