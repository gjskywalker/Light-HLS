"""Run policy code outside the host interpreter, filesystem and network."""

import json
import math
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from ._worker import ALLOWED as ALLOWED_IMPORTS
from .privacy import sanitize_text

__all__ = ["ALLOWED_IMPORTS", "SandboxResult", "run_policy"]


@dataclass
class SandboxResult:
    ok: bool
    output: object
    error_kind: str | None
    error_message: str | None
    runtime_seconds: float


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
                err.seek(0)
                message = err.read(2048).decode(errors="replace").strip()
                prefix, _, reason = message.partition(": ")
                if prefix in ("ast", "runtime", "serialization"):
                    kind, detail = prefix, reason
                else:
                    kind, detail = "sandbox", message or f"worker exited {run.returncode}"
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
