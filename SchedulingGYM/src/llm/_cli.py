"""Run a networked provider CLI with a disposable home and no project mount."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def _executable(provider: str) -> Path:
    found = shutil.which(provider)
    if not found:
        raise FileNotFoundError(f"{provider} is not installed")
    binary = Path(found).resolve()
    if provider == "codex" and binary.suffix == ".js":
        root = binary.parents[1]
        for base in (root / "node_modules/@openai", root.parent):
            for match in base.glob("codex-*/vendor/*/bin/codex"):
                return match
        raise FileNotFoundError("native Codex binary not found")
    return binary


def _profile(provider: str, home: Path) -> None:
    if provider == "codex":
        source = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        files = {".codex/auth.json": source / "auth.json"}
    else:
        files = {
            name: Path.home() / name
            for name in (
                ".gemini/antigravity-cli/antigravity-oauth-token",
                ".gemini/antigravity-cli/installation_id",
                ".config/antigravity/credential-user-scope",
            )
        }
    for name, source in files.items():
        if source.is_file():
            dest = home / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(source.read_bytes())
            dest.chmod(0o600)


def _isolate(provider: str, home: Path) -> list[str]:
    # Only the provider needs the network. The policy worker has a separate mount list.
    cmd = [
        "bwrap",
        "--die-with-parent",
        "--unshare-all",
        "--share-net",
        "--new-session",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/work",
        "--chdir",
        "/work",
        "--bind",
        str(home),
        "/profile",
        "--ro-bind",
        str(_executable(provider)),
        "/cli/" + provider,
        "--setenv",
        "HOME",
        "/profile",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "PATH",
        "/cli:/usr/bin:/bin",
        "--setenv",
        "CODEX_HOME",
        "/profile/.codex",
    ]
    for name in (
        "ssl",
        "hosts",
        "resolv.conf",
        "nsswitch.conf",
        "passwd",
        "group",
        "localtime",
        "ca-certificates",
    ):
        path = Path("/etc") / name
        if path.exists():
            cmd.extend(["--ro-bind", str(path.resolve()), str(path)])
    return cmd + ["/cli/" + provider]


def invoke(
    provider: str,
    model: str | None,
    system: str,
    prompt: str,
    schema: dict,
    effort: str,
    timeout: float,
    agy_schema: bool,
) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="gym-llm-") as tmp:
        home = Path(tmp)
        _profile(provider, home)
        (home / "schema.json").write_text(json.dumps(schema))
        cmd = _isolate(provider, home)
        if provider == "codex":
            (home / "instructions.txt").write_text(system)
            cmd += [
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-user-config",
                "--ignore-rules",
                "--json",
                "--sandbox",
                "read-only",
            ]
            for feature in (
                "shell_tool",
                "unified_exec",
                "plugins",
                "multi_agent",
                "multi_agent_v2",
                "code_mode",
                "enable_mcp_apps",
                "image_generation",
                "view_image",
                "sleep_tool",
                "skill_search",
            ):
                cmd += ["--disable", feature]
            cmd += [
                "--enable",
                "skip_host_skill_discovery",
                "-c",
                "project_doc_max_bytes=0",
                "-c",
                'web_search="disabled"',
                "-c",
                "mcp_servers={}",
                "-c",
                'model_instructions_file="/profile/instructions.txt"',
                "-c",
                f'model_reasoning_effort="{effort}"',
                "--output-schema",
                "/profile/schema.json",
            ]
        else:
            cmd += [
                "-p",
                system + "\n" + prompt,
                "--output-format",
                "json",
                "--sandbox",
                "--disable-slash-commands",
                "--print-timeout",
                f"{timeout:g}s",
            ]
            if agy_schema:
                cmd += ["--json-schema", "/profile/schema.json"]
        if model:
            cmd += ["--model", model]
        proxies = {
            k: v
            for k, v in os.environ.items()
            if k.lower() in {"http_proxy", "https_proxy", "no_proxy"}
        }
        return subprocess.run(
            cmd,
            env=proxies,
            input=prompt if provider == "codex" else "",
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            cwd=tmp,
        )
