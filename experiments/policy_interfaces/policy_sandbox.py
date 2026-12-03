"""Execute a structural Python policy in a fresh, offline, single-CPU namespace."""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RUN = ROOT / "runs/wp2a_policy_interfaces_20261203"
ALLOWED_BUILTINS = "abs all any bool dict enumerate float int len list max min range reversed round set sorted sum tuple zip".split()
METHODS = set("add append clear copy count discard extend get index items keys pop remove reverse setdefault sort update values".split())
FORBIDDEN = (ast.Import, ast.ImportFrom, ast.ClassDef, ast.AsyncFunctionDef, ast.Global, ast.Nonlocal,
             ast.With, ast.Try, ast.Raise, ast.JoinedStr, ast.Match, ast.Yield, ast.YieldFrom)
DENIED_NAMES = set("open eval exec compile getattr setattr delattr vars globals locals input print breakpoint help dir type object super os sys subprocess pathlib socket".split())


def digest_text(s):
    return hashlib.sha256(s.encode()).hexdigest()


def space():
    RUN.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage("/").free
    with (RUN / "space.tsv").open("a") as log:
        log.write(f"{time.time():.3f}\t{free}\n")
    if free < 18 * 2**30:
        raise RuntimeError("root disk reserve reached")
    return free


def validate(source, entry):
    if len(source.encode()) > 65536:
        raise ValueError("policy exceeds 64 KiB")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"invalid policy syntax on line {exc.lineno}") from exc
    if not tree.body or any(not isinstance(n, ast.FunctionDef) for n in tree.body):
        raise ValueError("expected function definitions")
    if [n.name for n in tree.body].count(entry) != 1:
        raise ValueError("missing or duplicated policy entry")
    for n in ast.walk(tree):
        if isinstance(n, FORBIDDEN):
            raise ValueError(f"unsupported syntax {type(n).__name__}")
        if isinstance(n, ast.Attribute) and (n.attr not in METHODS or not isinstance(n.ctx, ast.Load)):
            raise ValueError("unsupported attribute")
        if isinstance(n, ast.Name) and (n.id.startswith("_") or n.id in DENIED_NAMES):
            raise ValueError("unsupported name")
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and (
            n.value == "program_id" or re.search(r"\b(?:dyn_(?:dev|eval)_\d+|vericert24_\w+)", n.value)
        ):
            raise ValueError("program identifiers are unavailable to policies")
        if isinstance(n, ast.FunctionDef) and (n.decorator_list or n.name.startswith("_")):
            raise ValueError("unsupported function definition")


WORKER = '''
import builtins, json, os, resource, sys
resource.setrlimit(resource.RLIMIT_AS,(256<<20,256<<20))
resource.setrlimit(resource.RLIMIT_CPU,(3,4))
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
source, entry, graph, names = json.load(sys.stdin)
if len(os.sched_getaffinity(0)) != 1: raise RuntimeError("CPU affinity")
def audit(event, args):
    if event == "open" or event.startswith(("os.", "socket.", "subprocess.", "ctypes.")):
        raise PermissionError("policy I/O is disabled")
sys.addaudithook(audit)
scope = {"__builtins__": {n: getattr(builtins,n) for n in names}}
exec(compile(source,"<policy>","exec"),scope)
out = json.dumps(scope[entry](graph), allow_nan=False, separators=(",",":"))
if len(out) > 2<<20: raise ValueError("oversized policy result")
sys.stdout.write(out)
'''


def infer(source, entry, graph):
    validate(source, entry)
    # Anonymous accounting IDs and all filesystem metadata stay with the evaluator.
    graph = {k: v for k, v in graph.items() if k != "program_id"}
    cmd = ["taskset", "-c", str(min(os.sched_getaffinity(0))), "bwrap", "--unshare-all", "--die-with-parent",
           "--new-session", "--clearenv", "--setenv", "PYTHONHASHSEED", "0",
           "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
           "--symlink", "usr/lib64", "/lib64", "--chdir", "/", "/usr/bin/python3", "-s", "-S", "-B", "-c", WORKER]
    p = subprocess.run(cmd, input=json.dumps([source, entry, graph, ALLOWED_BUILTINS]), capture_output=True,
                       text=True, timeout=7)
    if p.returncode:
        raise ValueError("sandbox rejected policy: " + p.stderr[-500:])
    return json.loads(p.stdout)


def graph_arguments(parser):
    parser.add_argument("--graph", type=Path, help="infer directly on a frozen graph without compiling")
    parser.add_argument("--decisions", type=Path, help="write the graph-only result here (default stdout)")


def graph_only(parser, args, entry):
    if args.decisions and not args.graph:
        parser.error("--decisions requires --graph")
    if not args.graph:
        return False
    if not args.policy:
        parser.error("--graph requires --policy")
    result = infer(args.policy.read_text(), entry, json.loads(args.graph.read_text()))
    output = json.dumps(result, allow_nan=False) + "\n"
    if args.decisions:
        args.decisions.write_text(output)
    else:
        sys.stdout.write(output)
    return True


def setup():
    sys.dont_write_bytecode = True
    space()
    tmp = RUN / "tmp"
    tmp.mkdir(exist_ok=True)
    os.environ.update(TMPDIR=str(tmp), PYTHONDONTWRITEBYTECODE="1")
