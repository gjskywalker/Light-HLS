"""Unified 10 ns OOC sign-off, fresh Bambu default and fixed-netlist directive sweeps."""
import argparse
import os
import re
import signal
import tempfile
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True
from compute_l4_chain_oracles import (
    HERE,
    OUTPUT,
    OPS,
    ROOT,
    RUN,
    RUN_ROOT,
    CHAIN,
    RTL,
    PROTO,
    STATIC,
    SRUN,
    GROUPS,
    VBASE,
    context,
    disk,
    frontend_hash,
    hashfile,
    read,
    require,
    resources,
    save,
    setup,
)
from paper_physical import implementation

VIVADO = "/vitis/2025.2/Vivado/bin/vivado"
TCL = OPS / "paper_physical.tcl"
APP = ROOT / "runs/bambu_causal_20261125/tools/march"
BAMBU = "adi 3mm gemm bicg jacobi_1d fdtd_2d syr2k trmm cholesky syrk".split()
HOLD = "threshold video_filter newton_raphson image_resize".split()
DIRECTIVES = {
    "Explore": ("Explore", "Explore"),
    "Default": ("Default", "Default"),
    "ExtraNetDelay_high": ("ExtraNetDelay_high", "Explore"),
    "AggressiveExplore": ("Explore", "AggressiveExplore"),
}


def bambu_inputs():
    out = RUN / "bambu.json"
    if not out.exists():
        subprocess.run(
            [
                sys.executable,
                OPS / "bambu_ablations.py",
                "--appdir",
                APP,
                "--run",
                RUN / "bambu",
                "--output",
                out,
                "--arms",
                "default",
                "--retry-simulation",
                "--sim-timeout",
                "1800",
                "--cases",
                *BAMBU,
                "--jobs",
                "4",
            ],
            cwd=RUN,
            check=True,
        )
    b = read(out)
    require(
        b["bambu_binary_sha256"] == STATIC["bambu_binary_sha256"] == hashfile(APP / "usr/bin/bambu")
        and hashfile(APP / "AppRun") == STATIC["bambu_launcher_sha256"],
        "Bambu binary mismatch",
    )
    return b


def jobs():
    b = bambu_inputs()
    tasks = []

    def add(n, arm, rtl, rec, directive="Explore", **metadata):
        require(rec["status"] == "valid" and hashfile(rtl) == rec["rtl_sha256"], f"RTL provenance {n}/{arm}")
        tasks.append(
            dict(
                program=n,
                arm=arm,
                rtl=str(rtl.relative_to(ROOT)),
                cycles=rec["cycles"],
                rtl_sha256=rec["rtl_sha256"],
                directive=directive,
                **metadata,
            )
        )

    for split, label in (("dev", "first-dev"), ("vericert_eval", "frozen-holdout")):
        records = read(CHAIN / (label + ".json"))["cases"]
        for key in GROUPS[split]:
            n = key.removeprefix("vericert24_")
            candidate = records[key]
            if (candidate["same_rtl"] or not candidate["eligible"]) and n != "2mm":
                continue
            c = context(key)
            original = c["frozen"] / RTL
            ref = dict(status="valid", rtl_sha256=c["rtl"], cycles=c["baseline"]["agent_joint"])

            def candidate_input(folder, rec):
                rtl = folder / RTL
                ref_units, ref_mem = resources(read(original.parents[1] / "binding/binding.json"))
                units, mem = resources(read(rtl.parents[1] / "binding/binding.json"))
                excess = units - ref_units
                require(
                    frontend_hash(rtl.parents[1]) == c["ir"] == rec["ir_sha256"]
                    and mem == ref_mem
                    and sum(excess.values()) == rec["excess_units"]
                    and rec["output_sha256"] == c["arrays"]
                    and rec["checksum"] == c["checksum"],
                    f"candidate gates {key}",
                )
                return rtl

            rtl = candidate_input(CHAIN / label / key, candidate)
            for arm, path, rec in [
                ("frozen", original, ref),
                ("chain_raw" if n == "2mm" else "chain_deployed", rtl, candidate),
            ]:
                for directive in (
                    DIRECTIVES if n == "trmm" or (n == "gemm" and arm == "chain_deployed") else ["Explore"]
                ):
                    add(
                        n,
                        arm,
                        path,
                        rec,
                        directive,
                        excess_units=rec.get("excess_units", 0),
                        extra_units=rec.get("extra_units", {}),
                        ir_sha256=c["ir"],
                    )
            if n == "adi":
                rec = read(CHAIN / "budget-holdout.json")["cases"][key]
                add(
                    n,
                    "budget_only",
                    candidate_input(CHAIN / "budget-holdout" / key, rec),
                    rec,
                    excess_units=rec["excess_units"],
                    extra_units=rec["extra_units"],
                    ir_sha256=c["ir"],
                )
    for n in BAMBU:
        rec = b["cases"][n]["default"]
        expected = int(VBASE["vericert24_" + n]["published"]["bambu-opt"])
        require(
            b["archive_cycle_match"]["default"][n] and rec["cycles"] == expected, "Bambu archive cycles " + n
        )
        add(
            n,
            "bambu_default",
            RUN / "bambu" / n / "default/main_top.v",
            rec,
            archive_cycles=expected,
            checksum=rec["expected_checksum"],
            fresh=True,
        )
    for n in HOLD:
        c = context(n)
        row = STATIC["candidates"][n]
        for arm in ["agent_joint", "chain_frozen"]:
            rec = row["light"][arm]
            rtl = SRUN / rec["folder"] / RTL
            require(
                rec["output_sha256"] == c["arrays"]
                and frontend_hash(rtl.parents[1]) == c["ir"] == rec["ir_sha256"],
                f"{n}/{arm}: archived array/IR gate",
            )
            if arm == "chain_frozen":
                raw = rec["candidate"]
                trial = SRUN / raw["folder"] / RTL
                units, mem = resources(read(trial.parents[1] / "binding/binding.json"))
                base, refmem = resources(read(c["frozen"] / "hls/reports/binding/binding.json"))
                require(
                    mem == refmem
                    and rec["storage_equal"]
                    and bool(units - base) == rec["fallback"]
                    and hashfile(trial) == raw["rtl_sha256"]
                    and frontend_hash(trial.parents[1]) == c["ir"]
                    and rec["rtl_sha256"] == (c["rtl"] if units - base else raw["rtl_sha256"]),
                    f"{n}/{arm}: archived storage/cap gate",
                )
            add(n, arm, rtl, rec, ir_sha256=rec["ir_sha256"])
        add(
            n,
            "bambu_default",
            SRUN / "bambu" / n / "default/benchmark_main.v",
            row["bambu"]["default"],
            archive_init_hashes=row["bambu"]["default"]["memory_init_sha256"],
            fresh=False,
        )
    return tasks


def synthesized_memories(rtl, manifest, log):
    actual = {Path(p) for p in re.findall(r"\$readmem data file '([^']+)' is read successfully", log)}
    require(actual == {rtl.parent / name for name in manifest}, "Vivado did not confirm every RAM init read")
    return sorted(p.name for p in actual)


def execute(job):
    n, arm, directive = (job[k] for k in ("program", "arm", "directive"))
    dest = RUN / "physical" / n / arm / directive
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / "result.json"
    rtl = ROOT / job["rtl"]
    sha = hashfile(TCL)
    if out.exists():
        old = read(out)
        if (
            old.get("status") == "routed"
            and old.get("tcl_sha256") == sha
            and all(old.get(k) == v for k, v in job.items())
            and old.get("place_route") == list(DIRECTIVES[directive])
            and all(
                (dest / f).is_file()
                for f in (
                    "timing.tsv",
                    "vivado.log",
                    "post_route_status.rpt",
                    "post_route_timing.rpt",
                    "post_route_util.rpt",
                    "post_route_drc.rpt",
                )
            )
            and all(
                (rtl.parent / f).is_file() and hashfile(rtl.parent / f) == h
                for f, h in old.get("memory_init_sha256", {}).items()
            )
        ):
            if arm == "bambu_default":
                files = synthesized_memories(
                    rtl, old["memory_init_sha256"], (dest / "vivado.log").read_text()
                )
                if files != old.get("vivado_confirmed_memory_reads"):
                    old["vivado_confirmed_memory_reads"] = files
                    save(out, old)
            return old
    row = dict(job, tcl_sha256=sha, evidence=str(dest.relative_to(ROOT)), place_route=DIRECTIVES[directive])
    try:
        disk()
        top, clk = "benchmark_main", "ap_clk"
        if arm == "bambu_default":
            top, clk = rtl.stem, "clock"
            paths = [
                Path(s) for s in re.findall(r'\.MEMORY_INIT_file(?:_[ab])?\("([^"]+)"\)', rtl.read_text())
            ]
            mem = {}
            for p in paths:
                p = rtl.parent / p
                require(p.is_file() and p.parent == rtl.parent, "missing/misplaced RAM init " + str(p))
                mem[p.name] = hashfile(p)
            require(
                mem == {p.name: hashfile(p) for p in rtl.parent.glob("*.mem")},
                "unresolved Bambu memory references",
            )
            if "archive_init_hashes" in job:
                require(mem == job["archive_init_hashes"], "Bambu init hash changed")
            simlog = (rtl.parent / "rtl.log").read_text(errors="replace")
            require(
                not re.search(r"(?:unable to open|failed to open|cannot open).*\.mem", simlog, re.I),
                "RAM init missing during four-state simulation",
            )
            row["memory_init_sha256"] = mem
        script = TCL
        if directive != "Explore":
            # Interpose only the two explicit -directive arguments. Source the repository Tcl verbatim.
            script = dest / "directives.tcl"
            wrapper = ""
            for cmd, setting in zip(("place_design", "route_design"), DIRECTIVES[directive]):
                wrapper += (
                    f"rename {cmd} wp1c_{cmd}\nproc {cmd} {{args}} {{\n"
                    '  if {$args ne "-directive Explore"} {error "unexpected unified Tcl arguments"}\n'
                    f"  return [wp1c_{cmd} -directive {setting}]\n}}\n"
                )
            script.write_text(wrapper + "source {" + str(TCL) + "}\n")
        with (dest / "capture.log").open("w") as log:
            subprocess.run(
                [VIVADO, "-mode", "batch", "-notrace", "-source", script, "-tclargs", rtl, top, clk],
                cwd=dest,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=2400,
            )
        metrics = implementation(dest)
        require(
            metrics["part"] == "xc7z020clg484-1" and metrics["vivado"] == "2025.2", "wrong target/version"
        )
        log = (dest / "vivado.log").read_text(errors="replace")
        require(
            not re.search(r"(could not|cannot|failed to|unable to) open.*(?:\$readmem|\.mem\b)", log, re.I),
            "synthesis RAM init missing",
        )
        if arm == "bambu_default":
            row["vivado_confirmed_memory_reads"] = synthesized_memories(rtl, row["memory_init_sha256"], log)
        closed = min(metrics["wns_ns"], metrics["whs_ns"]) >= 0
        row.update(
            metrics,
            status="routed",
            closed_100mhz=closed,
            time_100mhz_ns=10 * job["cycles"] if closed else None,
            estimated_free_fmax_time_ns=round(metrics["delay_ns"] * job["cycles"], 3),
            bram_tile=metrics["bram18_equiv"] / 2,
            routing_errors=0,
        )
    except Exception as exc:
        row.update(status="failed", error=str(exc))
    finally:
        for pattern in ("*.dcp", "*.wdb"):
            for temp in dest.rglob(pattern):
                temp.unlink()
    save(out, row)
    print(n, arm, directive, row["status"], row.get("wns_ns", row.get("error")), flush=True)
    return row


def bambu_comparisons(rows):
    standard = {(r["program"], r["arm"]): r for r in rows if r["directive"] == "Explore"}
    old = read(OPS / "paper_physical_final_20261125.json")["cases"]
    paired = {}
    for n in BAMBU:
        light = standard.get((n, "chain_deployed"))
        if light is None:
            key = "vericert24_" + n
            c = context(key)
            tag = "first-dev" if key in GROUPS["dev"] else "frozen-holdout"
            sel = read(CHAIN / (tag + ".json"))["cases"][key]
            require(not sel["eligible"] or sel["rtl_sha256"] == c["rtl"], "archived deployment differs")
            record = old[n]["agent"]
            rel = Path(record["physical_directory"])
            folder = (
                ROOT
                / "runs"
                / (Path("paper_physical_final_20261125", *rel.parts[1:]) if rel.parts[0] == "new" else rel)
            )
            raw = implementation(folder)
            cycles = c["baseline"]["agent_joint"]
            require(
                (folder / "rtl.sha256").read_text().strip() == c["rtl"] == record["rtl_sha256"]
                and record["cycles"] == cycles
                and all(
                    raw[k] == record[k] for k in ("vivado", "part", "wns_ns", "whs_ns", "lut", "ff", "dsp")
                )
                and f"cycles={cycles} checksum={c['checksum']}" in (folder / "simulation.log").read_text(),
                "legacy comparator provenance",
            )
            closed = min(raw["wns_ns"], raw["whs_ns"]) >= 0
            light = dict(
                raw,
                arm="agent_joint (archived)",
                status="routed",
                rtl_sha256=c["rtl"],
                evidence=str(folder.relative_to(ROOT)),
                cycles=cycles,
                closed_100mhz=closed,
                time_100mhz_ns=10 * cycles if closed else None,
                estimated_free_fmax_time_ns=round(cycles * raw["delay_ns"], 3),
            )
        keys = (
            "arm",
            "status",
            "rtl_sha256",
            "evidence",
            "cycles",
            "closed_100mhz",
            "time_100mhz_ns",
            "estimated_free_fmax_time_ns",
        )
        paired[n] = {
            k: {field: arm.get(field) for field in keys}
            for k, arm in [("light", light), ("bambu", standard[n, "bambu_default"])]
        }
    return paired


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--all", action="store_true", help="run all three stages and render the report")
    parser.add_argument(
        "--fresh", action="store_true", help="create an independent replay directory with --all"
    )
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    if args.fresh and not args.all:
        parser.error("--fresh requires --all")
    if args.all and args.fresh:
        RUN_ROOT.mkdir(parents=True, exist_ok=True)
        replay = Path(tempfile.mkdtemp(prefix="replay-", dir=RUN_ROOT))
        os.execve(
            sys.executable,
            [sys.executable, "-B", str(Path(__file__).resolve()), "--all", "--jobs", str(args.jobs)],
            dict(os.environ, WP1C_REPLAY=replay.name),
        )
    setup()
    if args.report_only:
        return report()
    if args.all:
        return run_all(args.jobs)
    with ThreadPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(execute, jobs()))
    noise = []
    for n, arm in [("gemm", "chain_deployed"), ("trmm", "frozen"), ("trmm", "chain_deployed")]:
        sample = [r for r in rows if (r["program"], r["arm"]) == (n, arm) and r["status"] == "routed"]
        require(len({r["rtl_sha256"] for r in sample}) <= 1, "noise mixed RTL")
        w = [r["wns_ns"] for r in sample]
        group = dict(program=n, arm=arm, samples=len(w))
        if len(w) == 4:
            spread = max(w) - min(w)
            sd = statistics.pstdev(w)
            period = 10 - statistics.mean(w)
            group.update(
                wns_range_ns=spread,
                wns_population_sd_ns=sd,
                mean_delay_ns=period,
                range_pct_mean_delay=100 * spread / period,
                sd_pct_mean_delay=100 * sd / period,
                range_pct_target=10 * spread,
                sd_pct_target=10 * sd,
                range_pct_abs_mean_wns=100 * spread / abs(statistics.mean(w)) if statistics.mean(w) else None,
                sd_pct_abs_mean_wns=100 * sd / abs(statistics.mean(w)) if statistics.mean(w) else None,
            )
        noise.append(group)
    save(
        OUTPUT / "physical_closure_20261203.json",
        dict(
            rows=rows,
            noise=noise,
            fresh_bambu_comparisons=bambu_comparisons(rows),
            part="xc7z020clg484-1",
            period_ns=10,
            tcl_sha256=hashfile(TCL),
            bambu_manifest_sha256=hashfile(RUN / "bambu.json"),
            bambu_revision=read(RUN / "bambu.json")["revision"],
            bambu_binary_sha256=hashfile(APP / "usr/bin/bambu"),
            bambu_launcher_sha256=hashfile(APP / "AppRun"),
            light_compiler_sha256=STATIC["compiler_sha256"],
            source_sha256={n: PROTO["source_hashes"]["vericert24_" + n]["original"] for n in BAMBU},
            noise_protocol="Four deterministic directive pairs; population SD; relative delay uses mean(10-WNS).",
        ),
    )
    if any(r["status"] != "routed" for r in rows):
        raise SystemExit(1)


def run_all(workers):
    stages = ["run_physical_closure.py", "compute_l3_loop_oracle.py", "compute_l4_chain_oracles.py"]
    failures = []
    with (RUN / "disk.tsv").open("a", buffering=1) as samples:
        for script in stages:
            disk()
            with subprocess.Popen(
                [sys.executable, "-B", HERE / script, "--jobs", str(workers)],
                cwd=ROOT,
                start_new_session=True,
            ) as child:
                while child.poll() is None:
                    try:
                        print(time.time_ns(), disk(), sep="\t", file=samples)
                    except RuntimeError:
                        os.killpg(child.pid, signal.SIGTERM)
                        raise
                    time.sleep(1)
                if child.returncode:
                    failures.append((script, child.returncode))
    report()
    if failures:
        raise SystemExit(str(failures))


def fmt(x, d=3):
    return "—" if x is None else f"{x:,.{d}f}"


def table(columns, rows):
    return [
        "| " + " | ".join(columns) + " |",
        "|" + "|".join("---" for _ in columns) + "|",
        *["| " + " | ".join(map(str, values)) + " |" for values in rows],
        "",
    ]


def physical_section(doc):
    rows = doc["rows"]
    lookup = {(r["program"], r["arm"], r["directive"]): r for r in rows}

    def at(n, a, d="Explore"):
        return lookup[n, a, d]

    def routed(n, a):
        r = at(n, a)
        return [
            n,
            a,
            fmt(r["cycles"], 0),
            "是" if r.get("closed_100mhz") else ("否" if r["status"] == "routed" else "失败"),
            fmt(r.get("time_100mhz_ns"), 0),
            fmt(r.get("estimated_free_fmax_time_ns")),
            fmt(r.get("wns_ns")),
            fmt(r.get("whs_ns")),
            r.get("lut", "—"),
            r.get("ff", "—"),
            r.get("dsp", "—"),
            r.get("bram_tile", "—"),
            r.get("routing_errors", "—"),
        ]

    cols = "程序 配置 周期 100MHz闭合 100MHz时间(ns) 自由Fmax估时(ns) WNS(ns) WHS(ns) LUT FF DSP BRAM(tile) 布线错误".split()
    accepted = [r["program"] for r in rows if r["arm"] == "chain_deployed" and r["directive"] == "Explore"]
    lines = [
        "## 物理签核",
        "",
        "目标为 Vivado 2025.2、xc7z020clg484-1、10 ns。每项从 RTL 重新综合、布局和布线，进程清除远程许可证环境变量。"
        "下表使用统一 Tcl 的 Explore/Explore 配置。完整布线且 WNS、WHS 均非负时，目标时间为周期 × 10 ns。"
        "自由 Fmax 估时为周期 × (10 ns − WNS)，属于布线后建立时序估算。",
        "",
        "### Vericert 部署与被拒候选",
        "",
        "归档有 11 个获准部署且周期改变的程序。trmm 和 doitgen 也改变了 RTL 哈希、周期持平，故一共核对 13 对。" "两项被拒候选单独布线以观测资源门控的实际后果。",
        "",
    ]
    pairs = [(n, a) for n in accepted for a in ("frozen", "chain_deployed")]
    pairs.extend([("adi", "budget_only"), ("2mm", "frozen"), ("2mm", "chain_raw")])
    lines += table(cols, [routed(*pair) for pair in pairs])
    for n, a, ref in [("adi", "budget_only", "chain_deployed"), ("2mm", "chain_raw", "frozen")]:
        x, y = at(n, a), at(n, ref)
        if x["status"] == y["status"] == "routed":
            lines += [
                f"- **{n}** 的 {a} 多用 {x['excess_units']} 个算子，类型为 {list(x['extra_units'])[0]}。"
                f"相对实际部署 {ref}，候选周期变化 {x['cycles']-y['cycles']:+,}，WNS 变化 {x['wns_ns']-y['wns_ns']:+.3f} ns，"
                f"LUT 变化 {x['lut']-y['lut']:+,}，FF 变化 {x['ff']-y['ff']:+,}。"
                f"候选自由 Fmax 估时相对部署变化 {100*(x['estimated_free_fmax_time_ns']/y['estimated_free_fmax_time_ns']-1):+.2f}%。"
            ]
    lines += [
        "",
        "两例的门控都保住了逐类算子预算，并改善 WNS、减少 LUT。两对设计均未达到 100 MHz。nussinov 则因合法切链由负 WNS 转为闭合。",
        "",
        "### 从原 C 新综合的 Bambu 默认网表",
        "",
        "10 个 Vericert 程序使用 PandA 2023.1 原默认综合参数、作者 testbench 握手及四态返回值校验。"
        "每行进入 Vivado 前已复现作者归档周期。逐一核对网表引用的 RAM 初始化文件、路径及 SHA-256，核对四态日志，并要求 Vivado 的成功读取记录逐份匹配网表文件路径。",
        "",
    ]
    lines += table(
        cols + ["归档周期", "RAM 文件数"],
        [
            routed(n, "bambu_default")
            + [
                at(n, "bambu_default")["archive_cycles"],
                len(at(n, "bambu_default").get("memory_init_sha256", {})),
            ]
            for n in BAMBU
        ],
    )
    lines += [
        "新 Bambu 与最终 Light-HLS 部署的配对时间如下。bicg、jacobi_1d、fdtd_2d 的最终部署沿用已签核 RTL，"
        "按哈希、仿真记录及原始布线报告复核对应 Light-HLS 项。其余 Light-HLS 项取本轮实测。",
        "",
    ]
    lines += table(
        [
            "程序",
            "Light 周期",
            "Bambu 周期",
            "Light 100 MHz (ns)",
            "Bambu 100 MHz (ns)",
            "Light 自由估时 (ns)",
            "Bambu 自由估时 (ns)",
        ],
        [
            [
                n,
                *[r[k]["cycles"] for k in ("light", "bambu")],
                *[
                    fmt(r[k][field])
                    for field in ("time_100mhz_ns", "estimated_free_fmax_time_ns")
                    for k in ("light", "bambu")
                ],
            ]
            for n, r in doc["fresh_bambu_comparisons"].items()
        ],
    )
    lines += [
        "### 非 PolyBench 静态真盲测",
        "",
        "四个指定代表沿用 WP1B 已验收的相同输入和网表。Light-HLS 核对完整数组和校验和，Bambu 沿用默认网表的四态返回值见证。",
        "",
    ]
    lines += table(
        cols, [routed(n, a) for n in HOLD for a in ("agent_joint", "chain_frozen", "bambu_default")]
    )
    pairs = [(at(n, "agent_joint"), at(n, "chain_frozen")) for n in HOLD]
    comparable = [(x, y) for x, y in pairs if x.get("closed_100mhz") and y.get("closed_100mhz")]
    ratio = statistics.geometric_mean(y["cycles"] / x["cycles"] for x, y in pairs)
    all_static = STATIC["candidates"]
    full_ratio = statistics.geometric_mean(
        all_static[n]["light"]["chain_frozen"]["cycles"] / all_static[n]["light"]["agent_joint"]["cycles"]
        for n in STATIC["selected"]
    )
    lines += [
        f"WP1B 的 13.44% 缩短以 native 为分母。9 例以 agent_joint 为分母时，切链缩短 {100*(1-full_ratio):.2f}%。"
        f"这里 4 例的切链/冻结 Agent 周期几何均比为 {ratio:.5f}。"
        f"共有 {len(comparable)}/4 对在两端均闭合"
        + (
            f"，这些对的 100 MHz 时间几何均比为 {statistics.geometric_mean(y['time_100mhz_ns']/x['time_100mhz_ns'] for x,y in comparable):.5f}。"
            if comparable
            else "。"
        ),
        "",
        "### 同网表布局布线策略敏感性",
        "",
        "每行固定 RTL SHA-256 和周期，四列 WNS（ns）分别使用 Explore/Explore、Default/Default、ExtraNetDelay_high/Explore、Explore/AggressiveExplore。"
        "标准差以四个观测值为总体，百分数的分母为该网表的平均关键路径周期 10 − mean(WNS)。"
        "JSON 同时给出相对目标周期和相对平均 WNS 绝对值的百分比。",
        "",
    ]
    lines += table(
        ["程序", "配置", *DIRECTIVES, "极差(ns)", "标准差(ns)", "相对极差", "相对标准差"],
        [
            [
                r["program"],
                r["arm"],
                *[fmt(at(r["program"], r["arm"], d).get("wns_ns")) for d in DIRECTIVES],
                fmt(r.get("wns_range_ns")),
                fmt(r.get("wns_population_sd_ns"), 5),
                fmt(r.get("range_pct_mean_delay"), 3) + "%",
                fmt(r.get("sd_pct_mean_delay"), 3) + "%",
            ]
            for r in doc["noise"]
        ],
    )
    if all(at("trmm", a, d)["status"] == "routed" for a in ("frozen", "chain_deployed") for d in DIRECTIVES):
        diffs = [
            at("trmm", "chain_deployed", d)["wns_ns"] - at("trmm", "frozen", d)["wns_ns"] for d in DIRECTIVES
        ]
        lines += [
            f"TRMM 归档 Explore 差值为 0.841 − 0.885 = −0.044 ns，对应自由 Fmax 估时增加 0.48%。"
            f"本轮四组配对 WNS 差值在 {min(diffs):.3f} 至 {max(diffs):.3f} ns 之间。"
            "四组确定性策略反映所测网表的敏感性，无法由此估计随机种子置信区间。",
            "",
        ]
    return lines


def loop_section(doc):
    lines = [
        "## L3 循环流水参考上界",
        "",
        "单独对原流程标记的所有 Loop_kernel_* 请求 II=1。预测收益沿用原生基本块状态数、trip count、"
        "已实现 II 和流水延迟。合法组合须无嵌套，并复核实际标签集合、trip 不变和 II 不劣于单独探测。"
        "按相同配置比对归一化前端 IR。流水指令本身可改变 if-conversion。每个入选 RTL 都经四态 Icarus 校验返回值和完整数组。",
        "",
        "严格循环上界取 native 与规定正收益集合内的最少合法周期。联合部署包络额外允许保留已验证的手写或 Agent 基线，"
        "计入普通块排序贡献。L3 Feasibility-Gated HCR 为 Σln(native/部署) ÷ Σln(native/参考)，零分母记为未定义。",
        "",
    ]
    lines += table(
        ["集合", "程序", "严格循环对数空间", "Manual HCR", "Frozen Agent HCR", "联合包络 Manual HCR", "联合包络 Agent HCR"],
        [
            [
                g,
                v["programs"],
                fmt(v["log_headroom"], 6),
                *[fmt(v[a]["hcr_percent"], 2) + "%" for a in ("manual_joint", "agent_joint")],
                *[fmt(v[a]["joint_incumbent_hcr_percent"], 2) + "%" for a in ("manual_joint", "agent_joint")],
            ]
            for g, v in doc["splits"].items()
        ],
    )
    lines += table(
        [
            "集合",
            "程序",
            "标签数",
            "正收益数",
            "已试组合",
            "native",
            "manual_joint",
            "agent_joint",
            "循环上界",
            "联合包络",
            "所选标签与实测 II",
        ],
        [
            [
                g,
                n.removeprefix("vericert24_"),
                len(r["probes"]),
                r["k_positive"],
                r["searched_sets"],
                r["native_cycles"],
                r["manual_joint_cycles"],
                r["agent_joint_cycles"],
                r["exhaustive_loop_oracle_cycles"],
                r["joint_incumbent_oracle_cycles"],
                ", ".join(
                    k.removeprefix("Loop_kernel_") + "=" + str(ii) for k, ii in r["selected_ii"].items()
                )
                or "—",
            ]
            for g, ns in GROUPS.items()
            for n in ns
            for r in [doc["cases"][n]]
        ],
    )
    durbin = doc["cases"]["vericert24_durbin"]
    lines += [
        f"Vericert 留出集的 Manual 严格循环 HCR 超过 100%，其中 durbin 的普通块排序将 {durbin['native_cycles']} 周期降至 "
        f"{durbin['manual_joint_cycles']}，该收益超出了循环接口。报告保留原始比值，联合包络列给出含普通块排序的参照。",
        "",
    ]
    probes = [p for v in doc["cases"].values() for p in v["probes"].values()]
    candidates = [r for v in doc["cases"].values() for r in v["candidates"]]
    statuses = {s: sum(p["status"] == s for p in probes) for s in sorted({p["status"] for p in probes})}
    lines += [
        f"共 {len(probes)} 个标签，单循环状态计数为 {statuses}。{sum(r['status']=='valid' for r in candidates)}/{len(candidates)} 个候选组合通过全部检查。"
        f"实际最大正收益标签数为 {max(r['k_positive'] for r in doc['cases'].values())}。"
        "逐标签的 II 下界取编译器报告的 recurrence、memory port、memory dependence、resource MII 与 1 的最大值，"
        "并保存 achieved_ii 和 limiting_factor。无法构造流水的标签保留空值。"
        "部分真盲测程序只有无 Loop_kernel_* 标签的 while 循环，接口下候选数为零。",
        "",
    ]
    bottlenecks = sorted({v["limiting_factor"] for v in probes if v["limiting_factor"]})
    lines += table(
        ["成功探测的限制因素", "标签数", "模型 II 下界范围", "实测 II 范围"],
        [
            [
                kind,
                len(sub),
                f"{min(v['ii_min_bound'] for v in sub)}–{max(v['ii_min_bound'] for v in sub)}",
                f"{min(v['achieved_ii'] for v in sub)}–{max(v['achieved_ii'] for v in sub)}",
            ]
            for kind in bottlenecks
            for sub in [[v for v in probes if v["limiting_factor"] == kind]]
        ],
    )
    retries = sum(len(v.get("prior_ir_mismatch", {})) for v in doc["cases"].values())
    if retries:
        lines += [
            f"首轮有 {retries} 个探测的前端 IR 比对失败。保留拒收哈希后，从空输出目录按相同配置重编并重新比对 SHA-256。"
            "首轮记录随程序归档，只有通过身份校验的实现进入候选集合。",
            "",
        ]
    failures = [
        (n, k, p)
        for n, r in doc["cases"].items()
        for k, p in r["probes"].items()
        if p["status"] in ("compiler_timeout", "compiler_failed", "ir_mismatch")
    ]
    if failures:
        lines += ["单标签编译的复核时限为 180 秒。超时、异常退出或 IR 无法复核的标签保留为未验证。Oracle 取可验证配置内的最优值，" "这些标签的不可编译性没有数学证明。", ""]
        lines += table(
            ["程序", "标签", "状态", "编译器退出码"],
            [
                [n.removeprefix("vericert24_"), k, p["status"], p.get("compiler_exit", "—")]
                for n, k, p in failures
            ],
        )
    return lines


def grid_section(doc):
    lines = [
        "## L4 参数上界、开发集冻结与 RTL 坍缩",
        "",
        "粗网格 90 点，整数预算线 52 点，交集为 6 个预算 × 2 种 selective = 12 点，并集为 **130 点**。"
        "完整保留两套覆盖条件，预算线新增 40 点。每个点独立运行编译器，相同 (程序, RTL SHA-256) 共用已验证周期和输出。"
        "仅归一化 IR 的构建目录，核对存储绑定及 (opcode, operand_widths, bit_width) 硬上限，超限部署原 agent_joint。",
        "",
        "分数为部署周期 / 冻结 agent_joint 周期的几何平均，越小越好。逐例列允许每个程序选择不同参数。"
        "全局列在同一集合选单一参数，开发集冻结列只用 dev 选参。并列先选默认，再按启用控制项数及固定规则破同分。",
        "",
    ]
    groups = doc["splits"]

    def triple(p):
        return f"[{p[0]}, {str(p[1]).lower()}, {p[2]}]"

    def metric(v):
        return fmt(v["geomean_ratio"], 6) if v else "—"

    lines += table(
        ["集合", "完整逐例", "完整全局", "全局最优参数", "dev 冻结", "预算逐例", "预算全局", "额外逐例空间¹", "额外全局空间¹"],
        [
            [
                g,
                metric(v["per_program_param_oracle"]),
                metric(v["global_param_oracle_on_split"]),
                triple(v["global_param_oracle_on_split"]["params"]),
                metric(v["dev_selected_grid_best"]),
                metric(v["budget_only_oracle"]["per_program"]),
                metric(v["budget_only_oracle"]["global_on_split"]),
                *[
                    fmt(100 * (1 - v[k]["geomean_ratio"] / v["budget_only_oracle"][bk]["geomean_ratio"]), 3)
                    + "%"
                    for k, bk in [
                        ("per_program_param_oracle", "per_program"),
                        ("global_param_oracle_on_split", "global_on_split"),
                    ]
                ],
            ]
            for g, v in groups.items()
        ],
    )
    lines += [
        f"开发集有 {groups['dev']['global_param_oracle_on_split']['tied_best']} 组参数精确并列最优，冻结参数为 {triple(groups['dev']['dev_selected_grid_best']['params'])}。¹ 额外空间为 1 − 完整空间最优比 / 纯预算最优比。"
        "资源合法但变慢的点保留实际部署周期。超限点使用回退周期。上界的适用范围为固定网格、固定输入和硬上限。",
        "",
    ]
    lines += table(
        ["集合", "程序", "三元组", "不同 RTL", "合法原始周期值数", "含回退部署周期值数", "硬上限回退", "无效点", "逐例最优周期", "逐例最优参数"],
        [
            [
                g,
                n.removeprefix("vericert24_"),
                r["grid_points"],
                r["distinct_rtl"],
                len(r["legal_candidate_cycle_values"]),
                r["distinct_deployed_cycles"],
                r["cap_fallbacks"],
                r["invalid"],
                best["cycles"],
                triple(best["params"]),
            ]
            for g, ns in GROUPS.items()
            for n in ns
            for r in [doc["cases"][n]]
            for best in [groups[g]["per_program_param_oracle"]["selected"][n]]
        ],
    )
    lines += table(
        ["集合", "编译参数点", "不同(程序, RTL)", "RTL 重复比例", "不同(程序,部署周期)", "硬上限回退", "无效点"],
        [
            [
                g,
                sum(r["grid_points"] for r in vs),
                sum(r["distinct_rtl"] for r in vs),
                fmt(100 * (1 - sum(r["distinct_rtl"] for r in vs) / sum(r["grid_points"] for r in vs)), 2)
                + "%",
                sum(r["distinct_deployed_cycles"] for r in vs),
                sum(r["cap_fallbacks"] for r in vs),
                sum(r["invalid"] for r in vs),
            ]
            for g, ns in GROUPS.items()
            for vs in [[doc["cases"][n] for n in ns]]
        ],
    )
    lines += [
        f"在本次三个集合中，逐例完整参数上界与逐例纯预算上界相同。"
        f"对 Vericert 留出集的统一参数策略，额外两个控制项将最优比值从 "
        f"{metric(groups['vericert_eval']['budget_only_oracle']['global_on_split'])} 降至 "
        f"{metric(groups['vericert_eval']['global_param_oracle_on_split'])}。",
        "",
    ]
    lines += ["L4 全网格的资格门控覆盖功能、IR、存储和逐类算子。100 MHz 物理闭合仅对第一节的实测点给出。", ""]
    return lines


def report():
    physical = read(OUTPUT / "physical_closure_20261203.json")
    l3 = read(OUTPUT / "l3_loop_oracles_20261203.json")
    l4 = read(OUTPUT / "l4_chain_oracles_20261203.json")
    rows = physical["rows"]
    closed = sum(r.get("closed_100mhz") is True for r in rows)
    completed = sum(r["status"] == "routed" for r in rows)
    lines = [
        "# WP1C 静态物理签核与分层参考上界",
        "",
        f"36 个程序。{completed}/{len(rows)} 项 Vivado OOC 实现完成布线，{closed} 项同时满足 100 MHz 建立和保持约束。"
        f"L4 每个程序覆盖 {l4['grid_size']} 点，共 {sum(v['grid_points'] for v in l4['cases'].values()):,} 次参数点评估。",
        "",
    ]
    lines += physical_section(physical) + loop_section(l3) + grid_section(l4)
    usage = int(subprocess.check_output(["du", "-s", "-B1", RUN], text=True).split()[0])
    samples = (
        [int(s.split()[1]) for s in (RUN / "disk.tsv").read_text().splitlines()]
        if (RUN / "disk.tsv").exists()
        else []
    )
    now = disk()
    lines += [
        "## 磁盘、证据与复现",
        "",
        f"运行证据位于 {RUN.relative_to(ROOT)}，占用 {usage/2**20:.1f} MiB。"
        f"根分区记录的最低可用空间为 {min([now,*samples])/2**30:.2f} GiB，生成报告时为 {now/2**30:.2f} GiB。"
        "每项物理实现保留 post_route_*.rpt、timing.tsv、vivado.log 和 result.json。编译临时目录及大型中间文件随任务清理。",
        "",
        "从仓库根目录执行以下命令可在本次 runs 目录中新建 replay 子目录独立复现，三个 JSON 和中文报告写入其 exports 子目录。"
        "命令复用本机已验收二进制、冻结输入、基线和 Golden 数组。",
        "",
        chr(96) * 3 + "bash",
        "python3 -B experiments/oracles_and_physical/run_physical_closure.py --all --fresh --jobs 8",
        chr(96) * 3,
        "",
        "[物理签核 JSON](physical_closure_20261203.json) · [L3 逐循环证据](l3_loop_oracles_20261203.json) · [L4 逐参数与逐 RTL 证据](l4_chain_oracles_20261203.json)",
        "",
    ]
    (OUTPUT / "wp1c_summary_20261203.md").write_text("\n".join(lines))


if __name__ == "__main__":
    main()
