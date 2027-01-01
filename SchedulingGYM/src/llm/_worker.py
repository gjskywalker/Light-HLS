"""Standalone entry point mounted inside the disconnected policy namespace."""

import ast
import builtins
import json
import resource
import sys
from types import ModuleType

ALLOWED = (
    "collections",
    "copy",
    "dataclasses",
    "functools",
    "graphlib",
    "heapq",
    "itertools",
    "json",
    "math",
    "operator",
    "re",
    "typing",
)
DENIED = {
    "exec",
    "eval",
    "open",
    "compile",
    "input",
    "breakpoint",
    "help",
    "globals",
    "locals",
    "getattr",
    "delattr",
    "setattr",
    "vars",
    "dir",
    "exit",
    "quit",
    "memoryview",
    "os",
    "sys",
    "subprocess",
    "pathlib",
    "socket",
    "importlib",
    "builtins",
}


def check(tree: ast.Module, entry: str = "build_hyperblock") -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED:
                    raise PermissionError(f"forbidden import: {alias.name}")
        if isinstance(node, ast.ImportFrom) and (node.level or node.module not in ALLOWED):
            raise PermissionError(f"forbidden import: {node.module}")
        if isinstance(node, ast.alias):
            if node.name.startswith("_") or node.name in DENIED or node.name == "*":
                raise PermissionError(f"forbidden import: {node.name}")
        if isinstance(node, (ast.Name, ast.Attribute)):
            key = node.id if isinstance(node, ast.Name) else node.attr
            if key.startswith("__") or key in DENIED:
                raise PermissionError(f"forbidden name: {key}")
    if not any(isinstance(n, ast.FunctionDef) and n.name == entry for n in tree.body):
        args = "cdfg" if entry == "build_hyperblock" else "hyperblock, device, cdfg, solver"
        raise ValueError(f"define {entry}({args})")


def restricted_builtins() -> dict:
    # Do not expose incidental imports (e.g. dataclasses.sys) through allowed modules.
    modules = {}
    for name in ALLOWED:
        source = __import__(name)
        public = modules[name] = ModuleType(name)
        for key in getattr(source, "__all__", vars(source)):
            obj = getattr(source, key)
            if not key.startswith("_") and key not in DENIED and not isinstance(obj, ModuleType):
                setattr(public, key, obj)

    def load(name, globals=None, locals=None, fromlist=(), level=0):
        if level or name not in modules:
            raise ImportError("forbidden import")
        return modules[name]

    safe = {k: v for k, v in vars(builtins).items() if k not in DENIED and not k.startswith("_")}
    safe.update(__import__=load, __build_class__=__build_class__)
    safe.pop("print", None)
    return safe


class SolverProxy:
    """Only the host interprets a formulation or runs a solver."""

    __slots__ = ()

    def solve(self, formulation: dict, timeout_s: float | None = None) -> dict:
        message = dict(rpc="solve", formulation=formulation, timeout_s=timeout_s)
        print(json.dumps(message, allow_nan=False, separators=(",", ":")), flush=True)
        reply = json.loads(sys.stdin.readline())
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply["result"]


def main() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (512 << 20, 512 << 20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 << 20, 16 << 20))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    request = json.loads(sys.stdin.readline())
    mode = request.get("mode", "stage1")
    entry = "build_schedule" if mode == "stage2" else "build_hyperblock"
    stage = "ast"
    try:
        tree = ast.parse(request["policy"], filename="<policy>")
        check(tree, entry)
        stage = "runtime"
        namespace = {"__builtins__": restricted_builtins(), "__name__": "__main__"}
        exec(compile(tree, "<policy>", "exec"), namespace)
        if mode == "stage2":
            result = namespace[entry](
                request["hyperblock"], request["device"], request["cdfg"], SolverProxy()
            )
            result = {"done": result}
        else:
            result = namespace[entry](request["cdfg"])
        stage = "serialization"
        print(json.dumps(result, allow_nan=False, separators=(",", ":")), flush=True)
    except BaseException as exc:
        line = ""
        tb = exc.__traceback__
        while tb:
            if tb.tb_frame.f_code.co_filename == "<policy>":
                line = f"line {tb.tb_lineno}: "
            tb = tb.tb_next
        print(f"{stage}: {line}{type(exc).__name__}: {str(exc)[:1500]}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
