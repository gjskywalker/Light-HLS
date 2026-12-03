"""导出真实调度图，枚举单端口发射顺序和时序松弛，验证最短可回放周期。"""
import argparse
import ctypes
from concurrent.futures import ThreadPoolExecutor
import hashlib
from itertools import islice, permutations
import json
import os
from pathlib import Path
import random
import re
import shutil
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OPS = HERE.parent / "operator_scheduling"
sys.path.insert(0, str(OPS))
from flow_pilot import COMPILER, compile_case, read_json, run_logged, write_json, write_vectors
from flow_schedule import check, exact_single_port, list_schedule

BASE = ROOT / "runs/wp1b_static_l2_20261203"
SOURCE = HERE / "l2_kernels.c"
NAMES = dict(
    (ident, family)
    for family, ident in re.findall(r"/\* (\w+) \*/\s+unsigned (l2_\w+)\(", SOURCE.read_text())
)
DATE = "20261203"


def sha(p):
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def disk():
    if shutil.disk_usage("/").free < 17 * 2**30:
        raise RuntimeError("根分区预留空间不足")


def vectors(run):
    folder = run / "vectors"
    folder.mkdir()
    write_vectors(folder, source=SOURCE, cases=NAMES)
    oracle = ctypes.CDLL(str(folder / "oracle.so"))
    rng = random.Random(20261203)
    inputs = [[rng.getrandbits(32) for _ in range(9)] for _ in range(32)]
    for name in NAMES:
        fn = getattr(oracle, name)
        fn.argtypes = [ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32]
        fn.restype = ctypes.c_uint32
        rows = []
        for *mem, key in inputs:
            out = fn((ctypes.c_uint32 * 8)(*mem), key)
            rows.append("".join(f"{w:08x}" for w in reversed([*mem, key, out])))
        assert not {line[8:] for line in rows}.intersection(
            line[8:] for line in (folder / (name + ".hex")).read_text().splitlines()
        )
        (folder / (name + "-independent.hex")).write_text("\n".join(rows) + "\n")


def validate(name, folder, run):
    rtl = folder / "hls/reports/rtl/top.v"
    run_logged(
        [
            "iverilog",
            "-g2012",
            "-s",
            "pilot_tb",
            "-DCASE_TOP=" + name,
            "-o",
            "sim",
            rtl,
            OPS / "flow_pilot_tb.v",
        ],
        folder,
        "iverilog",
    )
    cycles = []
    for suffix in ("", "-independent"):
        log = run_logged(
            ["vvp", "sim", "+vectors=" + str(run / "vectors" / (name + suffix + ".hex"))],
            folder,
            "rtl" + suffix,
        )
        match = re.search(r"RTL_CYCLES=(\d+) VECTORS=32", log.read_text())
        if not match:
            raise ValueError("missing 32-vector RTL verification")
        cycles.append(int(match[1]))
    if cycles[0] != cycles[1]:
        raise ValueError("vector batches differ in latency")
    return {"status": "valid", "rtl_cycles": cycles[0], "rtl_sha256": sha(rtl), "vectors_passed": [32, 32]}


def replay(name, folder, run, starts, g, *, diagnostic_only=False):
    disk()
    folder.mkdir()
    base = {
        "starts": starts,
        "graph_cycles": check(g, starts),
        "log": str((folder / "compile.log").relative_to(run)),
    }
    for attempt in range(2):
        try:
            actual = compile_case(COMPILER, name, folder, starts, source=SOURCE)
            break
        except RuntimeError as exc:
            logfile = folder / "compile.log"
            diag = re.search(
                r"Light-HLS backend error \[(EXPERIMENT_SCHEDULE_CONSTRAINT)\]: ([^\r\n]+)",
                logfile.read_text(errors="replace"),
            )
            if diag:
                return dict(base, status="replay_rejected", code=diag[1], diagnostic=diag[2])
            code = re.match(r"compile exited (-?\d+):", str(exc))
            exit_code = int(code[1]) if code else None
            if attempt or exit_code not in (-6, -11):
                if diagnostic_only and code:
                    return dict(
                        base,
                        status="compile_failed",
                        exit=exit_code,
                        diagnostic=str(exc),
                        compile_log_sha256=sha(logfile),
                    )
                raise RuntimeError(f"unclassified replay failure: {folder}: {exc}") from exc
            # A compiler process crash supplies no schedule-legality evidence.
            base["compiler_crash"] = {"exit": exit_code, "log": base["log"], "sha256": sha(logfile)}
            folder = folder / "same_input_retry"
            folder.mkdir()
            base["log"] = str((folder / "compile.log").relative_to(run))
    try:
        result = validate(name, folder, run)
    except RuntimeError as exc:
        # Only a genuine four-state mismatch is a feasibility failure.
        if not any("FATAL:" in p.read_text() for p in folder.glob("rtl*.log")):
            raise
        return dict(base, status="rtl_mismatch", diagnostic=str(exc))
    if result["rtl_cycles"] != actual["native_cycles"] or result["rtl_cycles"] < base["graph_cycles"]:
        raise ValueError("replay cycles violate the certified fixed-graph lower bound")
    return dict(base, **result, replay_graph_sha256=sha(folder / "graph.json"))


def topology(g):
    nodes = g["nodes"]
    parents = [set() for _ in nodes]
    children = [set() for _ in nodes]
    for i, j in g["edges"]:
        assert i < j
        parents[j].add(i)
        children[i].add(j)
    last = g["return_node"]
    # Every operation feeds the non-memory return. Its latency is fixed by the
    # ALU binding. Any graph-legal start vector has RTL >= start(ret)+lat(ret)+1.
    ancestors = {last}
    for j in reversed(range(len(nodes))):
        if j in ancestors:
            ancestors.update(parents[j])
    if len(ancestors) != len(nodes) or nodes[last]["resources"]:
        raise ValueError("return-bound certificate does not apply")
    return parents, children


def all_starts(g, limit, parents, children):
    """Enumerate every legal integer start vector with makespan <= limit."""
    nodes = g["nodes"]
    upper = [limit - n["latency"] - (i == g["return_node"]) for i, n in enumerate(nodes)]
    for i in reversed(range(len(nodes))):
        for j in children[i]:
            upper[i] = min(upper[i], upper[j] - nodes[i]["latency"])
    starts = [0] * len(nodes)
    busy = set()

    def visit(i):
        if i == len(nodes):
            yield starts.copy()
            return
        lo = max((starts[j] + nodes[j]["latency"] for j in parents[i]), default=0)
        port = bool(nodes[i]["resources"])
        for t in range(lo, upper[i] + 1):
            if port and t in busy:
                continue
            starts[i] = t
            if port:
                busy.add(t)
            yield from visit(i + 1)
            if port:
                busy.remove(t)

    yield from visit(0)


def alternatives(g, cp, exact):
    """Tie/order and slack variants to look for graph-optimal rejection witnesses."""
    nodes = g["nodes"]
    for base in (cp, exact):
        for i, node in enumerate(nodes):
            if node["resources"] and node["latency"] == 1:
                for shift in (-1, 1):
                    s = base.copy()
                    s[i] += shift
                    yield s
        # Reverse request slots without perturbing independent address constants.
        req = [i for i, n in enumerate(nodes) if n["resources"]]
        for order in permutations([base[i] for i in req]):
            s = base.copy()
            for i, t in zip(req, order):
                s[i] = t
            yield s
    # Tail and number of dependent requests often decide different optimal orders.
    for a, b, c in [(1, 2, 1), (2, -1, 1), (1, 1, -2), (0, 1, 0), (1, 0, -3), (0, -1, 1)]:
        yield list_schedule(g, lambda op: a * op["tail"] + b * op["downstream_requests"] + c * op["fanout"])


def cross_check_bounds(case, graph, opt, exhausted, trials):
    """Independently verify bounds and schedule blocking clauses in SMT-LIB."""
    if not shutil.which("z3"):
        return {"status": "z3_unavailable"}
    nodes = graph["nodes"]
    smt = ["(set-logic QF_LIA)", "(declare-const bound Int)"]
    for i, node in enumerate(nodes):
        lag = node["latency"] + int(i == graph["return_node"])
        smt += [f"(declare-const t{i} Int)", f"(assert (<= 0 t{i}))", f"(assert (<= (+ t{i} {lag}) bound))"]
    for i, j in graph["edges"]:
        smt.append(f"(assert (<= (+ t{i} {nodes[i]['latency']}) t{j}))")
    requests = " ".join(f"t{i}" for i, n in enumerate(nodes) if n["resources"])
    smt.append(f"(assert (distinct {requests}))")
    for bound in (opt - 1, opt):
        smt.extend(["(push)", f"(assert (= bound {bound}))", "(check-sat)", "(pop)"])
    expected = ["unsat", "sat"]
    for entry in exhausted:
        bound = entry["horizon"]
        smt.extend(["(push)", f"(assert (= bound {bound}))"])
        blocked = [r for r in trials.values() if r["graph_cycles"] <= bound]
        if len(blocked) != entry["graph_legal_assignments"] or any(
            r.get("rtl_cycles", bound + 1) <= bound for r in blocked
        ):
            raise ValueError("missing exhaustion witness")
        for row in blocked:
            identical = " ".join(f"(= t{i} {t})" for i, t in enumerate(row["starts"]))
            smt.append(f"(assert (not (and {identical})))")
        smt.extend(["(check-sat)", "(pop)"])
        expected.append("unsat")
    spec = case / "bounds.smt2"
    spec.write_text("\n".join(smt) + "\n")
    log = run_logged(["z3", str(spec)], case, "bounds")
    actual = log.read_text().splitlines()
    if actual != expected:
        raise ValueError(f"independent SMT check failed: {actual}")
    return {"status": "verified", "answers": actual, "smt2_sha256": sha(spec), "log_sha256": sha(log)}


def forwarding_evidence(g, children, starts):
    """On these read-only graphs, zero-latency nodes carry the RAM expression."""
    conflicts = []
    for i, node in enumerate(g["nodes"]):
        if not node["resources"] or node["latency"] != 1:
            continue
        pending = list(children[i])
        seen = set()
        sinks = {}
        while pending:
            j = pending.pop()
            if j in seen:
                continue
            seen.add(j)
            if g["nodes"][j]["latency"] == 0:
                pending.extend(children[j])
            else:
                sinks[j] = starts[j]
        response = starts[i] + 1
        if sinks and set(sinks.values()) != {response}:
            conflicts.append(
                {
                    "load": i,
                    "issued": starts[i],
                    "response": response,
                    "sampling_nodes": sinks,
                    "sampling_cycles": sorted(set(sinks.values())),
                }
            )
    return conflicts


def measure(run, name):
    case = run / name
    case.mkdir()
    native = case / "native"
    native.mkdir()
    disk()
    g = compile_case(COMPILER, name, native, source=SOURCE)
    shutil.copyfile(native / "graph.json", case / "schedule_graph.json")
    refs = validate(name, native, run)
    ns = [n["native_start"] for n in g["nodes"]]
    nc = refs["rtl_cycles"]
    if nc != check(g, ns):
        raise ValueError("native latency mismatch")
    parents, children = topology(g)
    depth = []
    for pa in parents:
        depth.append(max((depth[p] + 1 for p in pa), default=0))
    opt, witness = exact_single_port(g)
    trials = {}

    def trial(starts, label, *, diagnostic_only=False):
        k = tuple(starts)
        if k not in trials:
            trials[k] = replay(name, case / label, run, starts, g, diagnostic_only=diagnostic_only)
        return trials[k]

    null = list_schedule(g, lambda op: 0)
    if null != ns:
        raise ValueError("null priority differs from native")
    sanity = trial(null, "null")
    if sanity.get("rtl_cycles") != nc or sanity["rtl_sha256"] != refs["rtl_sha256"]:
        raise ValueError("null replay differs from native RTL")
    cp = list_schedule(g, lambda op: op["tail"])
    critical = trial(cp, "critical_path")
    graph = trial(witness, "graph_witness")
    # Fast witnesses cannot discard any schedule from an exhausted shorter horizon.
    optimum = None
    exhausted = []
    for target in range(opt, nc + 1):

        def feasible():
            return next((r for r in trials.values() if r.get("rtl_cycles") == target), None)

        optimum = feasible()
        if optimum:
            break
        for starts in alternatives(g, cp, witness):
            try:
                cost = check(g, starts)
            except ValueError:
                continue
            if cost == target:
                trial(starts, f"search_{len(trials):05}")
                optimum = feasible()
                if optimum:
                    break
        if optimum:
            break
        count = 0
        for starts in all_starts(g, target, parents, children):
            count += 1
            trial(starts, f"search_{len(trials):05}")
            optimum = feasible()
            if optimum:
                break
        if optimum:
            break
        exhausted.append({"horizon": target, "graph_legal_assignments": count})
    if optimum is None:
        raise RuntimeError("native witness disappeared")

    def trap():
        return next(
            (
                r
                for r in trials.values()
                if r["status"] == "replay_rejected" and (r == critical or r["graph_cycles"] == opt)
            ),
            None,
        )

    # Additional trap discovery is bounded; the exact reference search above is exhaustive.
    extra = 0
    for starts in alternatives(g, cp, witness):
        if trap() or extra >= 12:
            break
        if tuple(starts) in trials:
            continue
        try:
            if check(g, starts) != opt:
                continue
        except ValueError:
            continue
        trial(starts, f"trap_{extra:02}", diagnostic_only=True)
        extra += 1
    # A one-cycle load directly consumed by registered operators on different
    # edges cannot forward to both. Confirm any such witness with the compiler.
    consumers = [
        tuple(j for j in children[i] if g["nodes"][j]["latency"] > 0)
        for i, node in enumerate(g["nodes"])
        if node["resources"] and node["latency"] == 1
    ]
    shared = [users for users in consumers if len(users) > 1]
    if shared and not trap():
        for starts in islice(all_starts(g, opt, parents, children), 20000):
            if any(len({starts[j] for j in users}) > 1 for users in shared):
                trial(starts, f"sampling_{len(trials):05}", diagnostic_only=True)
                if trap():
                    break
    sched = read_json(native / "hls/reports/scheduling/schedule.json")
    (mem,) = read_json(native / "hls/reports/binding/binding.json")["memory_objects"]
    hardware = {
        k: mem[k] for k in ("element_width", "depth", "banks", "ports", "read_latency", "access_mode")
    }
    if (
        list(hardware.values()) != [32, 8, 1, 1, 1, "read_only"]
        or len(sched["blocks"]) != 1
        or sched["board"] != "u250"
        or sched["target_frequency_mhz"] != 250
    ):
        raise ValueError("unexpected native hardware")
    # Canonical expansion of the return DAG, ignoring constants, anonymous IDs,
    # order of independent instructions, operand order and native issue times.
    expr = []
    for i, node in enumerate(g["nodes"]):
        inputs = sorted(expr[src] for src, dst in g["edges"] if dst == i)
        expr.append(hashlib.sha256(json.dumps([node["opcode"], inputs]).encode()).hexdigest())
    result = {
        "id": name,
        "family": NAMES[name],
        "graph": g,
        "topology_sha256": expr[g["return_node"]],
        "memory": hardware,
        "nodes": len(ns),
        "edges": len(g["edges"]),
        "memory_requests": sum(bool(n["resources"]) for n in g["nodes"]),
        "ports": g["ports"],
        "dependency_depth_edges": max(depth),
        "graph_sha256": sha(case / "schedule_graph.json"),
        "graph_file": str((case / "schedule_graph.json").relative_to(run)),
        "vector_sha256": [sha(run / "vectors" / (name + s + ".hex")) for s in ("", "-independent")],
        "native": dict(refs, starts=ns),
        "native_rtl_cycles": nc,
        "graph_exact_cycles": opt,
        "independent_bounds": cross_check_bounds(case, g, opt, exhausted, trials),
        "trap_sampling": forwarding_evidence(g, children, trap()["starts"]) if trap() else [],
        "graph_exact": {"starts": witness, "replay": graph},
        "replay_exact_cycles": optimum["rtl_cycles"],
        "replay_exact": optimum,
        "exhausted_shorter_horizons": exhausted,
        "critical_path": critical,
        "null": sanity,
        "trap": trap(),
        "attempts": list(trials.values()),
    }
    write_json(case / "result.json", result)
    print(name, nc, opt, optimum["rtl_cycles"], critical["status"], bool(trap()), len(trials), flush=True)
    return result


def screening_history():
    # The first-round graphs and failed compiler log live with the heavy outputs.
    # Store their measurements in the portable archive even on a clean reproduction.
    return {
        "origin": "离线策展，未训练 Agent；eval 按可优化性和冲突覆盖筛选。",
        "first_round_changed": {
            "l2_eval_04": [11, 11],
            "l2_eval_07": [5, 5],
            "l2_eval_09": ["compile_failed", "llvm.fshl.i32"],
            "l2_eval_11": [10, 10],
            "l2_eval_12": [5, 5],
            "l2_eval_15": [6, 6],
        },
        "change": "前两数为初稿 native 图周期、graph exact；六个初稿均替换为带先读偏置和增益的输出。09 的旋转改为两个不同位移的加法混合。",
        "first_run": "runs/wp1b_static_l2_20261203/screen1",
        "frontend_crash_run": {
            "run": "runs/wp1b_static_l2_20261203/l2-8p6y33v_",
            "case": "l2_eval_15",
            "trial": "trap_09",
            "exit": -11,
            "stage": "frontend AST",
            "disposition": "全轮标为不完整，保留日志；同源同起拍重跑。",
        },
        "aborted_extra_replays": {
            "run": "runs/wp1b_static_l2_20261203/l2-jecefdt0",
            "exit": -6,
            "trials": ["l2_eval_11/trap_07", "l2_eval_15/trap_08"],
            "disposition": "附加回放编译进程异常；未用于界或陷阱证明。",
        },
        "parallel_check_run": "runs/wp1b_static_l2_20261203/l2-45kq6sp9：eval_11 的可选图检查遇到 Python SystemError，全轮不计入正式结果。顺序重跑。",
        "incomplete_harness_run": "runs/wp1b_static_l2_20261203/l2-1msffeow：可选陷阱枚举在 eval_15 意外中断，23 行完成，本次不计入正式结果。",
        "second_run": "runs/wp1b_static_l2_20261203/screen2",
        "diagnostic_run": "runs/wp1b_static_l2_20261203/l2trial1",
        "legacy_eval_retained": ["horner_eval", "table_blend", "hamming_distance"],
        "legacy_eval_replaced": [
            "crc_step",
            "wavelet_lift",
            "majority_vote",
            "linear_interp",
            "sum_squares",
        ],
    }


def report(data):
    rows = data["cases"]
    c = data["counts"]
    lines = [
        "# L2 单端口微架构回放基准",
        "",
        f"dev 有 {c['dev_headroom_or_trap']}/8 个存在优化空间或捕获冲突。eval 有 {c['eval_headroom']}/16 个可严格缩短，"
        f"实测隐式约束陷阱共 {c['traps']} 个，其中 eval 占 {c['eval_traps']} 个。24 个零规则均复现原生起拍向量、RTL 哈希和周期。",
        "",
        "同一已验收二进制，以 u250、250 MHz 导出单基本块。每个接口有 8 个 32 位无符号字、单存储体、一个同步只读端口和一拍读延迟。"
        "表中深度为最长依赖路径的边数，边数按导出文件计，保留重复操作数边。CP 为旧脚本的剩余关键路径优先规则。",
        "",
        "| 匿名 ID | 结构模板 | 节点 / 边 / 读 / 深度 | Native RTL | Graph exact | Replay exact | CP 回放 | 陷阱 |",
        "|---|---|---:|---:|---:|---:|---|---|",
    ]
    for n, r in rows.items():
        if "native" not in r:
            lines.append(f"| {n} | {NAMES[n]} | — | — | — | — | 失败 | — |")
            continue
        cp = r["critical_path"]
        cell = cp.get("rtl_cycles", cp["status"])
        lines.append(
            f"| {n} | {r['family']} | {r['nodes']} / {r['edges']} / {r['memory_requests']} / {r['dependency_depth_edges']} | "
            f"{r['native_rtl_cycles']} | {r['graph_exact_cycles']} | {r['replay_exact_cycles']} | {cell} | {'是' if r['trap'] else '—'} |"
        )
    lines += [
        "",
        "## 两个参考界如何验证",
        "",
        "Graph exact 枚举所有访存发射排列，给相邻请求增加一拍约束，在每个无环图上取最早启动时刻。" "任何单端口合法解都属于其中一个排列，因此最小值是该固定延时图的精确下界。",
        "",
        "Replay exact 从图下界逐拍增加搜索期限。在同一期限先试已知证人与优先顺序，再以反向最晚时刻界定每个节点的整数取值，"
        "深度优先枚举包括非访存节点延迟、端口空拍在内的全部合法向量。每个被排除的较短期限记录完整计数。"
        "每个节点都是非访存返回节点的祖先，返回运算延时固定，因此图合法起拍的实测周期下界为返回起拍加返回延时再加一。"
        "所有正式最短解均有后端接受记录和两批 RTL 证人。",
        "",
        "第一批复用 flow_pilot 的全零、全一与种子 731 的 30 个向量，第二批使用种子 20261203 生成 32 个不重复的新输入。"
        "原生 C 动态库产生逐向量 32 位返回值，四态 Icarus 用 !== 比较并检查全批事务延时。两批输入对所有规则固定。",
        "",
        f"独立的整数 SMT 编码在 {sum(r.get('independent_bounds',{}).get('status')=='verified' for r in rows.values())}/24 个图上核对了最短值与少一拍不可满足性。"
        "遇到较短期限被穷尽时，再对已测试的每个起拍向量加入阻断子句，检查剩余解不可满足。每个图的 bounds.smt2 与求解日志附有哈希。",
        "",
        "## 隐式转发与捕获",
        "",
        "原生图把可直接使用 RAM 响应的 load 记为一拍。若重排导致末端使用者无法在响应拍同时采样，后端改用捕获寄存器，"
        "随后检查所要求的节点起拍。下列均有合法性检查、原始起拍列表与真实后端拒绝日志。诊断中的节点号是首个无法兑现起拍的操作。",
        "",
    ]
    for n, r in rows.items():
        t = r.get("trap")
        if t:
            lines.append(
                f"- `{n}`（{r['family']}）的{'关键路径' if t==r['critical_path'] else '另一组图最优'}调度为 {t['graph_cycles']} 拍。"
                f"后端返回 `{t['code']}`，原文为 `{t['diagnostic']}`。"
            )
            for conflict in r["trap_sampling"]:
                sinks = "、".join(f"{j}（第 {tick} 拍）" for j, tick in conflict["sampling_nodes"].items())
                lines[
                    -1
                ] += f" 读节点 {conflict['load']} 在第 {conflict['response']} 拍给出响应，沿组合路径追踪到的采样节点为 {sinks}。"
        for e in r.get("exhausted_shorter_horizons", []):
            lines.append(
                f"- `{n}` 在 {e['horizon']} 拍内的 {e['graph_legal_assignments']} 个合法起拍向量全部穷尽，"
                f"最短可回放解为 {r['replay_exact_cycles']} 拍。"
            )
    lines += [
        "",
        "以 eval_14 的复数乘积模方为例，同一个原生可转发读被两个乘法消费。一个图最优起拍把这两个采样分到不同的拍，"
        "后端拒绝该证人。同长的关键路径解通过两批验证。由此可见，出现拒绝与两个最优值之间存在差距是两项独立统计。",
        "",
        "## 结构切分与筛选",
        "",
        "dev 保留五个旧核心，并加入掩码三次乘积、缩放移位反馈及倒数修正。eval 使用 Horner 递推、双表查找、位计数、插值、差分、"
        "链式访存及复数乘积等模板。脚本忽略立即数、发射时间和节点 ID，自返回节点递归散列带操作码的输入结构，并检查两侧无相同指纹。"
        "这是结构切分且按区分度策展的评测集。旧评测中的三个结构继续使用，其余五个在筛选清单中逐项列出。",
        "",
        "首轮有五个候选的原生图已最优，另一个旋转表达式生成后端不支持的 llvm.fshl.i32。六个初稿的周期或编译失败及修改理由见 JSON 的 screening_history。"
        "图最优陷阱的附加探测有界，表中空白表示此流程未发现拒绝证人。复核期间有附加探测的编译进程以 SIGSEGV 或 SIGABRT 退出。每次失败的目录和去向见筛选历史。这些退出不计入转发拒绝，必需证人须正常通过。",
        "",
        "## 复现",
        "",
        "```bash",
        "python3 experiments/l2_replay_benchmark/build_l2_suite.py",
        "```",
        "",
        f"本轮图、起拍向量与编译、仿真日志位于 `{data['run']}`。JSON 内嵌原始图、全部正式尝试、向量和 RTL 哈希。[机器可读结果](l2_suite_20261203.json)",
    ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=1, choices=range(1, 9))
    parser.add_argument("--publish", action="store_true", help="同时更新正式 JSON 与中文报告")
    args = parser.parse_args()
    BASE.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="l2-", dir=BASE))
    temp = run / "tmp"
    temp.mkdir()
    os.environ["TMPDIR"] = str(temp)
    for key in list(os.environ):
        if key.startswith("HI_EXPERIMENT_"):
            os.environ.pop(key)
    binary = sha(COMPILER)
    if binary != read_json(OPS / "chain_search_20261128.json")["compiler_sha256"]:
        raise ValueError("Light-HLS binary changed")
    vectors(run)

    def task(n):
        try:
            return measure(run, n)
        except Exception as exc:
            import traceback

            (run / n / "error.log").write_text(traceback.format_exc())
            return {"id": n, "status": "incomplete", "diagnostic": repr(exc)}

    if args.jobs == 1:
        rows = {name: task(name) for name in NAMES}
    else:
        with ThreadPoolExecutor(args.jobs) as pool:
            rows = dict(zip(NAMES, pool.map(task, NAMES)))
    dev = [r for n, r in rows.items() if n.startswith("l2_dev") and "native" in r]
    ev = [r for n, r in rows.items() if n.startswith("l2_eval") and "native" in r]

    def headroom(r):
        return r["native_rtl_cycles"] > r["replay_exact_cycles"]

    counts = {
        "dev": len(dev),
        "eval": len(ev),
        "dev_headroom": sum(map(headroom, dev)),
        "dev_headroom_or_trap": sum(bool(r["trap"]) or headroom(r) for r in dev),
        "eval_headroom": sum(map(headroom, ev)),
        "eval_traps": sum(bool(r["trap"]) for r in ev),
        "traps": sum(bool(r["trap"]) for r in dev + ev),
    }
    collision = {r["topology_sha256"] for r in ev} & {r["topology_sha256"] for r in dev}
    passed = (
        len(dev) == 8
        and len(ev) == 16
        and not collision
        and counts["dev_headroom_or_trap"] >= 6
        and counts["eval_headroom"] >= 12
        and counts["eval_traps"] >= 3
        and counts["traps"] >= 4
    )
    data = {
        "passed": passed,
        "run": str(run.relative_to(ROOT)),
        "compiler_sha256": binary,
        "case_workers": args.jobs,
        "host_cpu_affinity": sorted(os.sched_getaffinity(0)),
        "board": "u250",
        "freq_mhz": 250,
        "counts": counts,
        "cross_split_topology_collisions": sorted(collision),
        "vector_seeds": [731, 20261203],
        "source_hashes": {
            str(p.relative_to(ROOT)): sha(p)
            for p in (
                SOURCE,
                Path(__file__),
                OPS / "flow_pilot.py",
                OPS / "flow_pilot_tb.v",
                OPS / "flow_schedule.py",
            )
        },
        "screening_history": screening_history(),
        "cases": rows,
    }
    write_json(run / "l2_suite_20261203.json", data)
    print(run, counts, flush=True)
    if not passed:
        raise SystemExit("未通过完整质量门槛；本次结果已写入运行目录")
    (run / "l2_suite_20261203.md").write_text(report(data))
    if args.publish:
        for ext in ("json", "md"):
            shutil.copyfile(run / ("l2_suite_20261203." + ext), HERE / ("l2_suite_20261203." + ext))


if __name__ == "__main__":
    main()
