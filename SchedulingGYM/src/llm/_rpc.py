"""Deadline-bound JSON lines between the sandbox, broker and trusted host solver."""

import json
import math
import os
import selectors
import signal
import subprocess
import sys
from contextlib import contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from time import monotonic

from .privacy import sanitize_text

MAX_LINE = 16 << 20


def remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _ready(selector, deadline):
    if not selector.select(remaining(deadline)):
        raise TimeoutError


def exchange(proc: subprocess.Popen, request: dict, deadline: float) -> dict:
    """One outstanding request at a time. Neither partial lines nor full pipes can block."""
    data = json.dumps(request, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    pending = memoryview(data)
    with selectors.DefaultSelector() as selector:
        os.set_blocking(proc.stdin.fileno(), False)
        selector.register(proc.stdin, selectors.EVENT_WRITE)
        while pending:
            _ready(selector, deadline)
            pending = pending[os.write(proc.stdin.fileno(), pending) :]
        selector.unregister(proc.stdin)
        os.set_blocking(proc.stdout.fileno(), False)
        selector.register(proc.stdout, selectors.EVENT_READ)
        line = bytearray()
        while True:
            _ready(selector, deadline)
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                raise EOFError("worker exited without a complete response")
            line.extend(chunk)
            if len(line) > MAX_LINE:
                raise ValueError("RPC response exceeds 16 MiB")
            if b"\n" in chunk:
                break
    if line.count(b"\n") != 1 or not line.endswith(b"\n"):
        raise ValueError("unexpected extra RPC data")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ValueError("expected an RPC object")
    remaining(deadline)
    return message


@contextmanager
def solver_host():
    # Keep even formulation parsing and Z3 startup interruptible. No policy source,
    # credentials or host handles are forwarded to this process.
    with subprocess.Popen(
        [sys.executable, "-B", "-P", "-m", "llm._rpc"],
        env={"PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as proc:
        try:
            yield proc
        finally:
            # Also reap any in-flight Z3 process when the total budget expires.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)


def _solve(message: dict) -> dict:
    from sdc_sched.solver import SDCSATSolver

    budget = min(message["limit"], max(0.05, remaining(message["deadline"])))
    requested = message.get("timeout_s")
    if requested is not None:
        if type(requested) not in (int, float) or not math.isfinite(requested) or requested <= 0:
            return {"error": "timeout_s must be finite and positive"}
        budget = min(budget, requested)
    if not isinstance(message.get("formulation"), dict):
        return {"error": "expected a formulation object"}
    result = SDCSATSolver().solve(message["formulation"], timeout_s=budget)
    if result.error:
        result.error = sanitize_text(result.error)
    return {"result": asdict(result)}


if __name__ == "__main__":
    for line in sys.stdin:
        try:
            response = _solve(json.loads(line))
        except (ValueError, OverflowError, RecursionError, TimeoutError) as exc:
            response = {"error": sanitize_text(str(exc)) or "solver timeout"}
        print(json.dumps(response, allow_nan=False, separators=(",", ":")), flush=True)
