"""Run the WP-2A acceptance suite or audit its receipts and publish the report."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
import dynamatic_buffer_interface as dyn
import static_chain_interface as sta
from policy_sandbox import HERE, ROOT, RUN, digest_text, infer, setup, space, validate

read = sta.oracle.read
save = dyn.base.put
rel = dyn.base.rel
sha = sta.oracle.hashfile
REPORT = HERE / "wp2a_report_20261203.md"
DATA = HERE / "wp2a_verification_20261203.json"
SCHED = ROOT / "Light_HLS/Implementations/HI_OperationScheduling/HI_OperationScheduling.cc"
S = RUN / "static/acceptance"
D = RUN / "dynamic/preferred/acceptance"
OOC = ("fir", "if_loop_1")


def require(value, message):
    if not value:
        raise ValueError(message)


def guarded(argv, log, cwd):
    dyn.base.space = space
    dyn.base.command(argv, cwd, RUN/log, 10800)


def run_all(jobs):
    for key in list(os.environ):
        if key.startswith("HI_EXPERIMENT_"):
            del os.environ[key]
    guarded(["cmake", "--build", "Light_HLS/Tests/Light_HLS_Top/build", "--target", "Light_HLS_Top",
             "-j", "16"], "build_final.log", ROOT)
    folder = Path(tempfile.mkdtemp(prefix="regression-", dir=RUN))

    def core():
        cpu = str(min(os.sched_getaffinity(0)))
        guarded(["taskset", "-c", cpu, sys.executable, ROOT/"Light_HLS/Tests/run_regressions.py",
                 "--light-hls-top", sta.oracle.COMPILER, "--output", folder, "--keep-going"],
                "regression_final.log", RUN)
        save(RUN/"regression_receipt.json", rel(folder/"local_regressions.json"))

    def run_interface(label, script, workers, extra):
        guarded([sys.executable, "-B", script.__file__, "--jobs", str(workers), *extra], label+".log", ROOT)

    dynamic_jobs = max(1, jobs // 2)
    static_jobs = max(1, jobs - dynamic_jobs)
    with ThreadPoolExecutor(max_workers=2) as pool:
        regression_job = pool.submit(core)
        dynamic_job = pool.submit(run_interface, "dynamic_final", dyn, dynamic_jobs, ["--ooc", *OOC])
        run_interface("static_verified", sta, static_jobs, [])
        run_interface("static_grid", sta, static_jobs, ["--grid"])
        regression_job.result()
        dynamic_job.result()


def regression():
    rec = read(ROOT/read(RUN/"regression_receipt.json"))
    require(rec["valid"] and rec["expected_suites"] == rec["completed_suites"] == 27 and
            rec["light_hls_executable_sha256"] == sha(sta.oracle.COMPILER), "regression or compiler identity")
    for r in rec["results"]:
        require(r["status"] == "PASS" and r["returncode"] == 0, r["suite"])
        for key in ("log", "script", "result_directory"):
            if r.get(key):
                r[key] = rel(Path(r[key]))
    return dict(passed=27, compiler_sha256=rec["light_hls_executable_sha256"], suites=rec["results"])


def static_cases():
    rows = {}
    for name in sta.CASES:
        d = S/name
        row = read(d/"case.json")
        require(row["compiler_sha256"]==sta.compiler_hash(), name+" compiler")
        frozen = sta.GRID["cases"][name]
        graph = read(d/"chain_graph.json")
        require(sha(d/"chain_graph.json")==row["graph_sha256"], name+" graph")
        for label, policy in sta.RULES.items():
            r = row["policies"][label]
            decisions = infer(policy, "select_chaining", graph)
            require(read(d/label/"decisions.json") == decisions and sha(d/label/"decisions.json") == r["decisions_sha256"]
                    and r["policy_sha256"] == digest_text(policy), name+" policy")
            sim = read(RUN/"static/verified"/name/r["rtl_sha256"]/"result.json")
            require(sim == r["simulation"] and sim["status"]=="valid" and
                    sim["output_sha256"]==sim["reference"]==frozen["golden_sha256"] and
                    r["ir_sha256"]==row["ir_sha256"]==frozen["frozen_ir_sha256"], name+" IR/golden")
            over = any(x["used"]>x["cap"] for x in r["operator_counts"])
            require(r["storage_equal"] and over==bool(r["extra_units"]) and
                    r["status"]==("cap_fallback" if over else "valid") and
                    r["deployed_cycles"]==(row["baseline_cycles"] if over else r["cycles"]), name+" binding")
            if label in ("default","frozen"):
                params = [70,False,0] if label=="default" else [85,True,0]
                ref = next(x for x in frozen["points"] if x["params"] == params)
                require(r["byte_identical"] and r["rtl_sha256"]==ref["rtl_sha256"] and
                        r["cycles"]==ref["cycles"] and r["status"]==ref["status"], name+" replay")
            if label=="null":
                require(decisions["combinational_ids"]==[] and r["deployed_cycles"]>=row["baseline_cycles"], name+" null")
            if label=="width":
                require(not over and r["outside_grid"]==all(r["rtl_sha256"]!=p["rtl_sha256"] for p in frozen["points"]),
                        name+" width gate")
        for neg in row["negative"].values():
            require(neg["rejected"] and "[EXPERIMENT_CHAIN_DECISIONS]" in neg["diagnostic"], name+" illegal decision")
            neg["diagnostic"] = neg["diagnostic"].split("[EXPERIMENT_CHAIN_DECISIONS]",1)[1].strip(": ")
            neg["code"] = "EXPERIMENT_CHAIN_DECISIONS"
        grid = read(RUN/"static/grid"/name/"case.json")
        require(grid["compiler_sha256"]==sta.compiler_hash(), name+" grid compiler")
        require(len(grid["points"])==grid["matches"]==130 and {tuple(x["params"]) for x in grid["points"]}==
                {tuple(x) for x in sta.GRID["grid"]}, name+" grid coverage")
        references = {tuple(p["params"]):p for p in frozen["points"]}
        for pt in grid["points"]:
            g, ref = grid["groups"][pt["group"]], references[tuple(pt["params"])]
            require(pt["matches"] and all(g[k]==ref[k] for k in ("status","rtl_sha256","cycles")), name+" grid gate")
        row["grid"] = grid
        rows[name] = row
    require(any(x["policies"]["width"]["outside_grid"] for x in rows.values()), "no strict-superset witness")
    require(any("overlong_path" in x["negative"] for x in rows.values()), "no overlong path tested")
    return rows


def dynamic_cases():
    rows = {}
    for name, anon in dyn.PROGRAMS.items():
        row = read(D/name/"case.json")
        f = ROOT/row["frontend"]
        graph = read(f/"handshake_graph.json")
        require(sha(f/"build/comp/handshake_transformed.mlir")==row["handshake_transformed_sha256"]==
                row["reference_sha256"] and sha(f/"handshake_graph.json")==row["graph_sha256"] and
                graph["program_id"]==anon, name+" frozen graph")
        for label, source in dyn.RULES.items():
            r = row["policies"][label]
            job = ROOT/r["job"]
            decisions = infer(source,"place_buffers",graph)
            require(decisions==read(job/"decisions.json") and sha(job/"decisions.json")==r["decisions_sha256"]
                    and digest_text(source)==r["policy_sha256"] and sha(job/"build/comp/handshake_buffered.mlir")==
                    r["handshake_buffered_sha256"] and r["buffers"]==len(decisions), name+" buffer policy")
            require(digest_text(dyn.base.manifest(dyn.base.rtl_files(job/"build/hdl")))==r["rtl_sha256"] and
                    r["backend"]=="xsim", name+" original HDL")
            if r["status"]=="passed":
                require(r["checked_words"]==r["matched_words"]>0 and r["non_zero_output_words"]>0 and
                        r["cycles"]==r["last_edge"]-r["start_edge"]>=0, name+" protocol/words")
                for array, check in r["checks"].items():
                    actual = ROOT/r["sim_dir"]/("actual_"+array+".hex")
                    golden = ROOT/r["golden_dir"]/("expected_"+array+".hex")
                    require(actual.read_bytes()==golden.read_bytes() and sha(actual)==check["actual_sha256"], name+" "+array)
            else:
                require(label=="null" and r["cycles"] is None and r["timed_out"] and
                        r["status"] in {"simulation_cycle_limit","xsim_wall_timeout"} and
                        r["logs"][-1].endswith("-xsim.log"), name+" unresolved tool failure")
        a,b,z = (row["policies"][k] for k in ("A","B","null"))
        require(a["cycles"]==row["reference_cycles"] and z["buffers"]==0, name+" control")
        for label, reason in [("illegal_channel","unknown channel_id"),("negative_slots","slots")]:
            r = row["negative"][label]
            require(r["status"]=="mlir_rejected" and reason in r["reason"] and r["cycles"] is None, name+" "+label)
        row["comparison"] = dict(rtl_changed=a["rtl_sha256"]!=b["rtl_sha256"],
                                 saved_cycles=a["cycles"]-b["cycles"], cycle_reduction=1-b["cycles"]/a["cycles"])
        if name in OOC:
            r = row["ooc"]
            metrics = dyn.physical.metrics(ROOT/r["dir"], b["cycles"])
            require(all(r[k]==v for k,v in metrics.items()) and r["status"]=="routed" and r["vivado"]=="2025.2"
                    and r["rtl_sha256"]==sha(ROOT/r["dir"]/"rtl.sha256")==b["rtl_sha256"], name+" OOC")
        rows[name] = row
    require(sum(v["comparison"]["rtl_changed"] and v["comparison"]["cycle_reduction"]>=0.1 for v in rows.values())>=2,
            "fewer than two substantive cycle reductions")
    return rows


def sandbox_checks():
    attempts = {"import_os":"import os", "import_subprocess":"import subprocess",
                "import_pathlib":"import pathlib", "import_socket":"import socket",
                "environment":"return os.environ", "file_access":"return open('input')",
                "identifier":"return graph['program_id']"}
    for name, body in attempts.items():
        try:
            validate("def select_chaining(graph):\n    "+body, "select_chaining")
        except ValueError:
            continue
        raise ValueError("sandbox failed to reject "+name)
    try:
        infer("def select_chaining(graph):\n    while True:\n        pass", "select_chaining", {})
    except (ValueError, subprocess.TimeoutExpired):
        pass
    else:
        raise ValueError("CPU/time gate")
    return dict(static_rejections=list(attempts), timed_loop_rejected=True, cpu_affinity_count=1,
                wall_limit_s=7, cpu_soft_limit_s=3, cpu_hard_limit_s=4, address_space_mib=256)


def table(headers, rows):
    def line(cells):
        return "| "+" | ".join(str(x) for x in cells)+" |"
    return "\n".join([line(headers),line(["---"]*len(headers)),*(line(r) for r in rows)])


def report(data):
    s,d = data["static"],data["dynamic"]
    suites = data["regression"]["suites"]
    compare = [x["comparison"] for x in d.values()]
    width = [n for n,v in s.items() if v["policies"]["width"]["outside_grid"]]
    gains = [v["cycle_reduction"] for v in compare if v["saved_cycles"]>0]
    ngrid = sum(len(r["grid"]["groups"]) for r in s.values())
    neg = sum(len(r["negative"]) for r in s.values())
    samples = [x["inference_s"] for r in [*s.values(),*d.values()] for x in r["policies"].values()]
    parts = ["## 验收结果",
        f"两条静态策略各有 36/36 个 RTL SHA-256 与冻结参考相同。完整三元组网格的 36 × 130 个点全部匹配 RTL、原始周期和资源门控状态，共编译 {ngrid} 组不同的有效决策。宽度感知策略在 36/36 个程序通过资源与数组门控，其中 {len(width)} 个程序的 RTL 超出该程序所有 130 个参考哈希。见证为 "+ "、".join(f'`{n}`' for n in width)+"。",
        f"Dynamatic 两条规则均在 22/22 个程序通过原生 XSim。{sum(v['rtl_changed'] for v in compare)} 个程序改变 RTL，{len(gains)} 个减少周期，降幅 {min(gains):.1%} 至 {max(gains):.1%}。其余 {sum(v['saved_cycles']==0 for v in compare)} 个周期持平。对同一冻结输入作确定性配对比较，降幅描述实际拍数。两次 OOC 均完成布线。",
        f"四条静态策略与三条动态策略的单图推理耗时中位数为 {statistics.median(samples):.3f} 秒，含新建隔离进程。{neg} 个静态非法输入和 44 个动态非法输入均按预期拒绝。",
        "### Light-weight HLS Backend 核心回归",
        table(["套件","结果","套件","结果","套件","结果"],
              [[v for j in range(3) for v in (suites[i+j*9]["suite"],suites[i+j*9]["status"])] for i in range(9)]),
        "### 静态程序逐项结果",
        "默认与冻结列显示已匹配参考的 RTL 哈希前 8 位。Null 列给出实测周期与资源门控后的部署周期。宽度列为通过资源门控的实测周期。网格外列逐程序与全部 130 个哈希比较。JSON 保留完整哈希、算子计数、预算拒绝诊断及数组摘要。",
        table(["程序","完整数组字数","默认 SHA","冻结 SHA","Null 实测 / 部署","宽度策略","网格外"], [
            [n,r["checked_words"],p["default"]["rtl_sha256"][:8],p["frozen"]["rtl_sha256"][:8],
             f'{p["null"]["cycles"]} / {p["null"]["deployed_cycles"]}',p["width"]["cycles"],
             "是" if p["width"]["outside_grid"] else "否"] for n,r in s.items() for p in [r["policies"]]]),
        f"冻结策略中 {sum(r['policies']['frozen']['status']=='cap_fallback' for r in s.values())} 个原始候选超出逐类硬上限，重放复现相同的门控结果。空策略的 36 个候选均完成四态仿真和逐字比对，其中 {sum(r['policies']['null']['status']=='cap_fallback' for r in s.values())} 个触发资源回退。部署口径计入的 Null 加速为零。读入超长组合路径的拒绝测试覆盖 {sum('overlong_path' in r['negative'] for r in s.values())} 个存在该类路径的程序。",
        "### Dynamatic 正式集逐项结果",
        "缓冲数为注入指令数。A 与 B 共用同一份前端图、同一存储模式和 Golden。空策略列的“周期上限”表示测试台在 500000 拍仍未收齐握手。每个程序另测越界通道与负槽，两项均在 MLIR 注入入口被拒绝。",
        table(["匿名 ID / 程序","存储","A/B 缓冲","A/B 周期","降幅","A/B RTL SHA 前缀","逐字数","空策略"],[
            [r["program_id"]+" / "+n,r["memory"],f'{a["buffers"]}/{b["buffers"]}',f'{a["cycles"]}/{b["cycles"]}',
             f'{r["comparison"]["cycle_reduction"]:.1%}',a["rtl_sha256"][:8]+" / "+b["rtl_sha256"][:8],
             b["matched_words"],{"passed":f'同拍完成（{z["cycles"]} 拍）',"simulation_cycle_limit":"周期上限",
                                 "xsim_wall_timeout":"仿真墙钟超时"}[z["status"]]]
            for n,r in d.items() for a,b,z in [[r["policies"][k] for k in ("A","B","null")]]]),
        "空缓冲的 `iterative_division` 在第 1 个边沿同时接受输入和输出，非零返回字与 Golden 相同。WP-1A 的周期定义为最后完成边沿减开始边沿，实测为 0。空策略作为控制组单列，未计算以 0 为分母的加速比。",
        "### 自定义缓冲 RTL 的物理实现",
        table(["程序","已布通 / 可布线网","错误网","WNS (ns)","WHS (ns)","LUT","FF","DSP","100 MHz"],[
            [n,f'{r["routed_nets"]}/{r["routable_nets"]}',r["routing_errors"],f'{r["wns_ns"]:+.3f}',f'{r["whs_ns"]:+.3f}',
             r["lut"],r["ff"],r["dsp"],"闭合" if r["closed_100mhz"] else "未闭合"] for n in OOC for r in [d[n]["ooc"]]]),
        "物理流程使用 Vivado 2025.2、xc7z020clg484-1 和 10 ns OOC 约束。OOC 输入清单 SHA-256 与规则 B 通过 XSim 的完整 HDL 清单逐例相同。时序未闭合的结果在 JSON 中将 100 MHz 执行时间置为 null。",
        "### 磁盘与运行目录",
        f"本工作包累计占用 {data['disk']['allocated_bytes']/2**30:.2f} GiB。根分区 {data['disk']['sample_count']} 次采样的最低可用空间为 {data['disk']['min_free_bytes']/2**30:.2f} GiB，收集时为 {data['disk']['free_bytes']/2**30:.2f} GiB。运行目录为 `runs/wp2a_policy_interfaces_20261203/`。"]
    doc = REPORT.read_text()
    before, tail = doc.split("<!-- results begin -->")
    _,after = tail.split("<!-- results end -->")
    REPORT.write_text(before+"<!-- results begin -->\n\n"+"\n\n".join(parts)+"\n\n<!-- results end -->"+after)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", action="store_true", help="rebuild incrementally, rerun both suites, then audit")
    p.add_argument("--jobs", type=int, default=8)
    args = p.parse_args()
    setup()
    if args.run:
        run_all(args.jobs)
        # All execution receipts are on disk. Audit them independently of
        # the threaded driver and its compiler/simulator subprocesses.
        os.execv(sys.executable, [sys.executable, "-B", "-X", "faulthandler", str(Path(__file__).resolve())])
    os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
    reg, s, d = regression(), static_cases(), dynamic_cases()
    sandbox = sandbox_checks()
    revision = subprocess.check_output(["git","-C",dyn.DYN,"rev-parse","HEAD"],text=True).strip()
    require(revision==dyn.ARCHIVE["toolchain"]["dynamatic_commit"], "Dynamatic revision")
    free = space()
    samples = [int(line.split()[-1]) for line in (RUN/"space.tsv").read_text().splitlines()]
    require(min(samples)>=15*2**30, "disk reserve")
    summary = dict(passed=True, regression_suites=reg["passed"], static_programs=len(s),
        default_byte_matches=sum(r["policies"]["default"]["byte_identical"] for r in s.values()),
        frozen_byte_matches=sum(r["policies"]["frozen"]["byte_identical"] for r in s.values()),
        grid_point_matches=sum(r["grid"]["matches"] for r in s.values()),
        effective_grid_groups=sum(len(r["grid"]["groups"]) for r in s.values()),
        novel_cap_feasible_rtl=[n for n,r in s.items() if r["policies"]["width"]["outside_grid"]],
        static_null_fallbacks=sum(r["policies"]["null"]["status"]=="cap_fallback" for r in s.values()),
        static_negative_rejections=sum(len(r["negative"]) for r in s.values()),
        dynamic_paired_passes=len(d), dynamic_rtl_changes=sum(r["comparison"]["rtl_changed"] for r in d.values()),
        dynamic_cycle_reductions=sum(r["comparison"]["saved_cycles"]>0 for r in d.values()),
        dynamic_negative_rejections=sum(len(r["negative"]) for r in d.values()),
        ooc_routed=list(OOC), closed_100mhz=[n for n in OOC if d[n]["ooc"]["closed_100mhz"]])
    data = dict(schema_version=1, backend="Light-weight HLS Backend", summary=summary, regression=reg, static=s, dynamic=d,
        sandbox=sandbox, static_policies=sta.RULES, dynamic_policies=dyn.RULES,
        provenance=dict(dynamatic_revision=revision, dynamatic_opt_sha256=sha(dyn.OPT),
                        verilog_export_sha256=sha(dyn.DYN/"bin/export-rtl"), cpp_sha256=sha(SCHED),
                        wp1a_sha256=sha(dyn.base.ARCHIVE), wp1c_sha256=sha(HERE.parent/"oracles_and_physical/l4_chain_oracles_20261203.json"),
                        interface_sha256={p.name:sha(p) for p in HERE.glob("*.py")}),
        disk=dict(allocated_bytes=int(subprocess.check_output(["du","-sB1",RUN]).split()[0]),
                  min_free_bytes=min(samples), free_bytes=free, sample_count=len(samples)))
    incident = RUN / "diagnostics/adi_frontend_abort"
    if (incident / "replays.json").exists():
        probes = read(incident / "replays.json")
        require(all(sha(ROOT/p["job"]/sta.oracle.RTL)==p["rtl_sha256"] for p in probes), "diagnostic RTL")
        data["previous_attempt"] = dict(program="vericert24_adi", params=[70, True, 1],
            exit=read(incident/"aborted.json")["exit"], receipt=rel(incident/"aborted.json"),
            diagnostic_replays=probes)
    sim_control = RUN/"diagnostics/ordinary_backedge_vvp"
    if (sim_control/"pinned.json").exists():
        data["regression_replay_control"] = dict(initial=read(sim_control/"replays.json"),
                                                 single_cpu=read(sim_control/"pinned.json"))
    xelab_control = RUN/"diagnostics/threshold_null_xelab.json"
    if xelab_control.exists():
        data["previous_elaboration_failure"] = read(xelab_control)
    save(DATA, data)
    DATA.chmod(0o644)
    report(data)
    print("27 suites, 36 × 130 grid points, 22 paired XSim runs, 2 routes: PASS")


if __name__ == "__main__":
    main()
