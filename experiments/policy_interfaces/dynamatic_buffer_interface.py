"""Dynamatic L3/L4 programmable Handshake buffer placement on frozen integer graphs."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import fcntl
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from subprocess import TimeoutExpired

sys.dont_write_bytecode = True
if __package__:
    from .policy_sandbox import HERE, ROOT, RUN, digest_text, graph_arguments, graph_only, infer, setup, space
else:
    from policy_sandbox import HERE, ROOT, RUN, digest_text, graph_arguments, graph_only, infer, setup, space

sys.path.insert(0, str(HERE.parent / "dynamatic_benchmark"))
import run_dynamatic_baselines as base
import run_dynamatic_physical as physical

BASE = base.RUN
ARCHIVE = base.read(base.ARCHIVE)
PROGRAMS = {name: f"dyn_{label}_{i:02d}" for split, label in (("dev", "dev"), ("holdout", "eval"))
            for i, name in enumerate(ARCHIVE["split"][split], 1)}
DYN = base.DYN
OPT = DYN / "bin/dynamatic-opt"
FIXED = BASE / "compiler-work"
TYPES = {"oehb": (0, 1), "one_slot_break_dv": (0, 1), "tehb": (1, 0),
         "one_slot_break_r": (1, 0), "fifo": (2, 0)}
MERGES = {"merge", "control_merge", "mux", "init"}
MEMORY = {"load", "store", "mem_controller", "lsq"}
SSA = r"%[\w.$-]+(?:#\d+)?"
OP = re.compile(r'^    (?:(%\w+)(?::(\d+))? = )?"handshake\.(\w+)"\(([^)]*)\)')
BOUNDS = re.compile(r'"(\d+)": \[(\d+),(\d+|inf)\], \[(\d+),(\d+|inf)\]')
RULE_A = '''def place_buffers(graph):
    out = []
    for c in graph["channels"]:
        merge = c["src_is_merge_like"] and c["src_port"] == 0
        if c["min_opaque"] or (merge and c["max_opaque"] != 0):
            out.append({"channel_id": c["channel_id"], "slots": 1, "type": "oehb"})
        if c["min_transparent"] or (merge and c["max_transparent"] != 0):
            out.append({"channel_id": c["channel_id"], "slots": 1, "type": "tehb"})
    return out
'''
RULE_B = RULE_A.replace('    return out', '''        if (c["in_cycle"] and c["src_op"] == "fork" and
            c["max_transparent"] is None and not c["is_memory_edge"]):
            out.append({"channel_id": c["channel_id"], "slots": 4, "type": "fifo"})
    return out''')
RULES = dict(A=RULE_A, B=RULE_B, null="def place_buffers(graph):\n    return []\n")


def environment(job):
    # The original frontend embeds __FILE__. Reuse its logical path inside
    # a private mount namespace while writing solely into this work package.
    return ["bwrap", "--unshare-user", "--unshare-net", "--uid", "0", "--gid", "0", "--die-with-parent",
            "--ro-bind", base.SETUP / "build/noble", "/", "--proc", "/proc", "--dev", "/dev",
            "--ro-bind", ROOT, ROOT, "--bind", RUN, RUN, "--bind", job, FIXED,
            "--bind", RUN / "tmp", "/tmp", "--chdir", job, "--clearenv", "--setenv", "LANG", "C.UTF-8",
            "--setenv", "PATH", str(DYN / "bin")+":/usr/local/bin:/usr/bin:/bin",
            "--setenv", "HOME", str(job), "--setenv", "TMPDIR", "/tmp"]


def run(job, log, cmd, output=None):
    argv = [*environment(job), *cmd]
    if output is None:
        base.command(argv, job, job / log, 240)
    else:
        with output.open("w") as stream:
            base.command(argv, job, job / log, 240, stdout=stream)


def width(ty):
    if ty == "!handshake.control<>":
        return 0
    if ty.startswith("memref<"):
        return None
    match = re.fullmatch(r"!handshake.channel<i(\d+)>", ty)
    if not match:
        raise ValueError("unsupported channel type " + ty)
    return int(match[1])


def parse_graph(text, program_id):
    """Read dynamatic-opt's typed generic form, retaining exact operand spans."""
    nodes, lines, values, ops = [], text.splitlines(), {}, []
    for i, line in enumerate(lines):
        if line.startswith("  ^bb0("):
            for name, ty in re.findall(r"(%arg\d+): ([^,)]+)", line):
                idx = len(nodes)
                nodes.append(dict(id=idx, op="argument", bb=None, bit_width=width(ty), result_widths=[width(ty)]))
                values[name] = (idx, 0, ty)
            continue
        if not line.startswith("    "):
            continue
        m = OP.match(line)
        if not m:
            raise ValueError(f"unrecognized generic op at line {i+1}")
        name, count, op, _ = m.groups()
        bb = re.search(r"handshake.bb = (\d+) : ui32", line)
        outputs = line.rsplit(" -> ", 1)[1].strip("()").split(", ") if name else []
        if len(outputs) != (int(count or 1) if name else 0):
            raise ValueError("SSA result arity")
        idx = len(nodes)
        widths = [width(ty) for ty in outputs]
        interface = re.search(r"handshake.mem_interface = #handshake.mem_interface<(MC|LSQ)", line)
        nodes.append(dict(id=idx, op=op, bb=int(bb[1]) if bb else None, memory_interface=interface[1] if interface else None,
                          bit_width=widths[0] if widths else None, result_widths=widths))
        for port, ty in enumerate(outputs):
            values[name + (f"#{port}" if count else "")] = idx, port, ty
        ops.append((idx, i, m))
    channels, locations, adj, use_count = [], [], defaultdict(set), Counter()
    for dst, i, m in ops:
        sink = nodes[dst]
        bounds = {int(port): [None if v=="inf" else int(v) for v in terms]
                  for port, *terms in BOUNDS.findall(lines[i])}
        for port, token in enumerate(re.finditer(SSA, m[4])):
            name = token[0]
            src, src_port, ty = values[name]
            bits = width(ty)
            if bits is None:
                continue
            origin = nodes[src]
            cid = len(channels)
            tr_min, tr_max, op_min, op_max = bounds.get(port, [0, None, 0, None])
            channels.append(dict(channel_id=cid, src=src, dst=dst, src_port=src_port, dst_port=port,
                                 src_op=origin["op"], dst_op=sink["op"], src_bb=origin["bb"], dst_bb=sink["bb"],
                                 bit_width=bits, is_control=bits==0, src_is_merge_like=origin["op"] in MERGES,
                                 dst_is_merge_like=sink["op"] in MERGES, src_is_branch_like=origin["op"] in {"br","cond_br"},
                                 is_memory_edge=origin["op"] in MEMORY or sink["op"] in MEMORY,
                                 min_transparent=tr_min, max_transparent=tr_max, min_opaque=op_min, max_opaque=op_max))
            locations.append((i, m.start(4)+token.start(), m.start(4)+token.end(), name, ty))
            use_count[name] += 1
            adj[src].add(dst)
    reachable = {}
    for edge, loc in zip(channels, locations):
        dst = edge["dst"]
        if dst not in reachable:
            seen, stack = {dst}, [dst]
            while stack:
                new = adj[stack.pop()] - seen
                seen.update(new)
                stack.extend(new)
            reachable[dst] = seen
        edge.update(in_cycle=edge["src"] in reachable[dst], fanout=use_count[loc[3]])
    return dict(program_id=program_id, nodes=nodes, channels=channels), locations


def inject(text, graph, locations, decisions):
    if type(decisions) is not list:
        raise ValueError("expected buffer list")
    chains = defaultdict(list)
    for spec in decisions:
        if type(spec) is not dict or set(spec) != {"channel_id","slots","type"}:
            raise ValueError("expected channel_id, slots, type")
        cid, slots, kind = spec["channel_id"], spec["slots"], spec["type"]
        if type(cid) is not int or not 0 <= cid < len(locations):
            raise ValueError("unknown channel_id")
        if type(kind) is not str or kind not in TYPES or type(slots) is not int or not 1 <= slots <= 64:
            raise ValueError("unsupported type or slots outside [1,64]")
        if kind != "fifo" and slots != 1:
            raise ValueError("one-slot buffer requires slots=1")
        chains[cid].append((kind, slots))
    lines, pre, edits = text.splitlines(), defaultdict(list), defaultdict(list)
    for cid, chain in sorted(chains.items()):
        ch = graph["channels"][cid]
        total = Counter()
        line, a, b, value, ty = locations[cid]
        for order, (kind, slots) in enumerate(chain):
            enum, latency = TYPES[kind]
            group = "opaque" if latency else "transparent"
            total[group] += slots
            limit = ch["max_"+group]
            if total[group] > 64 or (limit is not None and total[group] > limit):
                raise ValueError("channel slot bound exceeded")
            name = f"wpbuf{cid}_{order}"
            bb = "" if ch["dst_bb"] is None else f'handshake.bb = {ch["dst_bb"]} : ui32, '
            pre[line].append(f'    %{name} = "handshake.buffer"({value}) <{{bufferType = {enum} : i64, '
                             f'dvLatency = {latency} : i64, numSlots = {slots} : i64}}> '
                             f'{{{bb}handshake.name = "{name}"}} : ({ty}) -> {ty}')
            value = "%"+name
        edits[line].append((a,b,value))
    out = []
    for i, line in enumerate(lines):
        for a,b,value in sorted(edits[i], reverse=True):
            line = line[:a]+value+line[b:]
        out.extend(pre[i])
        out.append(line)
    return "\n".join(out)+"\n"


def source_files(k, job):
    case = ARCHIVE["kernels"][k]
    for filename, sha in case["sha256"].items():
        src = (ROOT / case["source"]).with_name(filename)
        if base.digest(src) != sha:
            raise ValueError("frontend source changed")
        shutil.copyfile(src, job / filename)


def prepare(k, mode, root):
    case = ARCHIVE["kernels"][k]
    if mode == "preferred":
        mode = "auto" if "on_merges_auto" in case["valid_configs"] else "mc"
    ref = case["configurations"]["on_merges_"+mode]
    job = Path(tempfile.mkdtemp(prefix="frontend-", dir=root))
    source_files(k, job)
    # Execute precisely the upstream prefix, ending before speculation/placement.
    script = DYN / "tools/dynamatic/scripts/compile.sh"
    prefix, marker, _ = script.read_text().partition("# Speculation (pre-buffer)")
    if not marker:
        raise ValueError("upstream frontend boundary changed")
    (job / "frontend.sh").write_text(prefix)
    run(job, "frontend.log", ["bash", job/"frontend.sh", DYN, FIXED, FIXED/"build", k, "on-merges", "10.000",
                              "0","flopoco","0","0",str(int(mode=="mc")),"0","cbc","0","0","0","0","0","0","0"])
    comp = job / "build/comp"
    before = comp / "handshake_transformed.mlir"
    sha = base.digest(before)
    if sha != ref["handshake_transformed_sha256"] or base.digest(comp/"cf_consumed_pragmarkers.mlir") != ref["cf_consumed_pragmarkers_sha256"]:
        raise ValueError("fresh frontend disagrees with WP-1A")
    generic = comp / "handshake_generic.mlir"
    run(job, "generic.log", [OPT, before, f"--handshake-set-unit-impl-attr=target-period=10 timing-models={DYN}/data/components.json impl=flopoco",
                             "--handshake-set-buffering-properties=version=fpga20","--mlir-print-op-generic"], generic)
    text = generic.read_text()
    graph, locations = parse_graph(text, PROGRAMS[k])
    base.put(job / "handshake_graph.json", graph)
    return text, graph, locations, dict(program_id=PROGRAMS[k], memory=mode, frontend=base.rel(job),
                handshake_transformed_sha256=sha, reference_sha256=ref["handshake_transformed_sha256"],
                graph_sha256=base.digest(job/"handshake_graph.json"), nodes=len(graph["nodes"]),
                channels=len(locations), reference_cycles=ref["cycles"])


def simulate(k, row, limit):
    compiled = dict(row)
    base.simulate(k, row, 240, limit, "xsim")
    logs = row.get("logs", [])
    if row["status"] != "xsim_failure" or not logs or not logs[-1].endswith("-xelab.log"):
        return
    if "[XSIM 43-3316] Signal SIGSEGV" not in (ROOT/logs[-1]).read_text(errors="replace"):
        return
    # No design snapshot ran. Retry this specific tool abort once in a
    # fresh simulation directory, preserving the original comparison/log.
    failed = dict(status=row["status"], log=logs[-1], comparison=row["sim_dir"]+"/comparison.json",
                  tb_sha256=row["tb_sha256"], rtl_sha256=row["rtl_sha256"])
    base.simulate(k, compiled, 240, limit, "xsim")
    if compiled["tb_sha256"] != failed["tb_sha256"] or compiled["rtl_sha256"] != failed["rtl_sha256"]:
        raise ValueError("elaboration retry inputs changed")
    row.clear()
    row.update(compiled, elaboration_retry=failed)


def null_completed(row):
    if row["status"] == "passed":
        return row["matched_words"] == row["checked_words"] and row["non_zero_output_words"] > 0
    return (row["status"] in {"simulation_cycle_limit", "xsim_wall_timeout"} and row["timed_out"]
            and row["cycles"] is None and row["logs"][-1].endswith("-xsim.log"))


def evaluate(k, parent, label, source, text, graph, locations, limit):
    job = Path(tempfile.mkdtemp(prefix=label+"-", dir=parent))
    start = time.monotonic()
    row = dict(job=base.rel(job), policy_sha256=digest_text(source), cycles=None, rtl_sha256=None)
    stage = "policy_rejected"
    try:
        decisions = infer(source, "place_buffers", graph)
        base.put(job / "decisions.json", decisions)
        row.update(inference_s=round(time.monotonic()-start, 4), decisions_sha256=base.digest(job/"decisions.json"))
        stage = "mlir_rejected"
        comp = job / "build/comp"
        comp.mkdir(parents=True)
        candidate = comp / "candidate.mlir"
        candidate.write_text(inject(text, graph, locations, decisions))
        buffered = comp / "handshake_buffered.mlir"
        run(job, "verify.log", [OPT, candidate], buffered)
        row.update(buffers=len(decisions), handshake_buffered_sha256=base.digest(buffered))
        stage = "lowering_failed"
        export = comp / "handshake_export.mlir"
        run(job, "materialize.log", [OPT, buffered, "--handshake-spec-post-buffer","--handshake-materialize",
                                     "--handshake-canonicalize","--handshake-hoist-ext-instances"], export)
        run(job, "lowering.log", [OPT, export, "--lower-handshake-to-hw=instrument-ii=0"], comp/"hw.mlir")
        stage = "hdl_failed"
        run(job, "hdl.log", ["bash", DYN/"tools/dynamatic/scripts/write-hdl.sh", DYN, job/"build", k, "verilog"])
        files = base.rtl_files(job/"build/hdl")
        (job/"rtl.sha256").write_text(base.manifest(files))
        row.update(rtl_sha256=base.digest(job/"rtl.sha256"))
        source_files(k, job)
        stage = "simulation_failed"
        simulate(k, row, limit)
    except (TimeoutError, TimeoutExpired, ValueError, TypeError, RuntimeError, OSError) as exc:
        row.update(status=stage, reason=str(exc))
    row["elapsed_s"] = round(time.monotonic()-start, 3)
    base.put(job / "result.json", row)
    base.put(parent / (label+".json"), row)
    print(k, label, row["status"], row["cycles"], flush=True)
    return row


def case(k, mode, policies, root, ooc, controls):
    d = root / k
    d.mkdir(parents=True, exist_ok=True)
    text, graph, loc, row = prepare(k, mode, d)
    row["policies"] = {}
    for label, source in policies.items():
        r = evaluate(k, d, label, source, text, graph, loc, 500000)
        row["policies"][label] = r
        if label in {"B","custom"} and k in ooc and r["status"]=="passed":
            physical.implement(k, label, 1800)
            row["ooc"] = base.read(d/("physical_"+label+".json"))
    if controls:
        row["negative"] = {}
        for label, decision in [("illegal_channel", dict(channel_id=len(loc), slots=1, type="oehb")),
                                ("negative_slots", dict(channel_id=0, slots=-1, type="fifo"))]:
            source = "def place_buffers(graph):\n    return ["+repr(decision)+"]"
            row["negative"][label] = evaluate(k, d, label, source, text, graph, loc, 500000)
    base.put(d/"case.json", row)
    return row


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--memory", choices=["preferred","mc","auto"], default="preferred")
    p.add_argument("--program", choices=PROGRAMS, nargs="+", default=list(PROGRAMS))
    p.add_argument("--policy", type=Path)
    p.add_argument("--jobs", type=int, default=6)
    p.add_argument("--ooc", nargs="*", choices=PROGRAMS, default=[])
    graph_arguments(p)
    args = p.parse_args()
    if graph_only(p, args, "place_buffers"):
        return 0
    setup()
    rules = {"custom":args.policy.read_text()} if args.policy else RULES
    root = RUN/"dynamic"/args.memory/("custom-"+digest_text(rules["custom"]) if args.policy else "acceptance")
    root.mkdir(parents=True, exist_ok=True)
    base.RUN = physical.RUN = root
    base.space = space
    # The native XSim runner locates its input via RUN/<kernel>/golden.json.
    for k in args.program:
        d = root/k
        d.mkdir(exist_ok=True)
        base.put(d/"golden.json", ARCHIVE["kernels"][k]["golden"])
    def run_case(k):
        with (root/k/".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return case(k, args.memory, rules, root, args.ooc, not args.policy)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        rows = list(pool.map(run_case, args.program))
    base.put(root/"results.json", dict(zip(args.program,rows)))
    return int(any(r["status"]!="passed" for row in rows for k,r in row["policies"].items() if k!="null") or
               (not args.policy and any(not null_completed(row["policies"]["null"]) for row in rows)) or
               any(r["status"]!="mlir_rejected" for row in rows for r in row.get("negative",{}).values()) or
               any(row.get("ooc",{}).get("status")!="routed" for k,row in zip(args.program,rows) if k in args.ooc))


if __name__ == "__main__":
    sys.exit(main())
