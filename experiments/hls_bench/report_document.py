"""Render the release tables and the standalone scaling figure from v1 data."""
from collections import Counter
import statistics
from attribution import table
from registry import RUN


def plot(data,out):
    import os
    os.environ.setdefault("MPLCONFIGDIR",str(RUN/"plot-cache"))
    try:
        import matplotlib
    except ModuleNotFoundError:
        # Some toolchain hosts expose plotting libraries in a second Python on PATH.
        import json
        import subprocess
        import sys
        from pathlib import Path
        for directory in os.get_exec_path():
            binary=Path(directory)/"python3"
            if binary.exists() and binary.resolve()!=Path(sys.executable).resolve() and subprocess.run(
                    [binary,"-c","import matplotlib"],capture_output=True).returncode==0:
                command="import json,sys; from pathlib import Path; from report_document import plot; plot(json.load(sys.stdin),Path(sys.argv[1]))"
                subprocess.run([binary,"-B","-c",command,str(out.resolve())],cwd=Path(__file__).parent,
                               input=json.dumps({"budget_scaling":data["budget_scaling"]}),text=True,check=True)
                return
        raise RuntimeError("绘图需要在 PATH 中提供带 matplotlib 的 Python 3")
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig,axes=plt.subplots(2,2,figsize=(9.4,6.3),layout="constrained")
    for ax,(space,title) in zip(axes.flat,(("loops","L3 · loop weights"),("triples","L4 static · full grid"),
                                          ("scalar","L4 static · scalar"),("dynamic","L4 dynamic · buffers"))):
        for method,color in (("random","#286298"),("evolutionary","#a44518")):
            for split,style in (("eval","-"),("holdout","--")):
                rows=sorted((r for r in data["budget_scaling"] if (r["space"],r["method"],r["split"])==(space,method,split)),
                            key=lambda r:r["budget"])
                if not rows:
                    continue
                xs=[r["budget"] for r in rows]
                ys=[r["deployed_geomean_ratio"]["mean"] for r in rows]
                ax.errorbar(xs,ys,yerr=[r["deployed_geomean_ratio"]["sd"] for r in rows],fmt="o"+style,
                            color=color,markersize=3,linewidth=1.4,capsize=2,label=method+" / "+split)
        ax.set_xscale("log",base=2)
        ticks=[1,2,4,8] if space=="dynamic" else [1,2,4,8,16]
        ax.set_xticks(ticks,labels=list(map(str,ticks)))
        ax.set_title(title,loc="left")
        ax.grid(axis="y",alpha=.25)
        ax.set_xlabel("Candidate budget")
        ax.set_ylabel("Deployed cycle ratio")
        ax.legend(fontsize=7,frameon=False)
    fig.savefig(out/"budget_scaling.png",dpi=160)
    plt.close(fig)


def document(data):
    scales=data["budget_scaling"]
    def row(space,method,b,split):
        return next(r for r in scales if (r["space"],r["method"],r["budget"],r["split"])==(space,method,b,split))
    def val(r,k):
        x=r[k]
        return "—" if x["mean"] is None else f'{x["mean"]:.4f} ± {x["sd"]:.4f}'
    audit=data["audit"]
    probe=data["provider_probe"]
    c=probe["claude"]
    u=c.get("usage",{})
    counts=data["reference_counts"]
    costs=data["dynamic_measurement_accounting"]
    dyn=data["dynamic_xsim_receipts"]
    statuses=Counter(v["status"] for proofs in dyn.values() for v in proofs.values())
    l3r=row("loops","random",16,"eval")
    l3e=row("loops","evolutionary",16,"eval")
    dr=row("dynamic","random",8,"eval")
    de=row("dynamic","evolutionary",8,"eval")
    parts=[f"""# WP-2B 统一可归因评测台

Light-weight HLS Backend、HeuriGym、Bambu 与 Dynamatic 共用 Attribution Report v1。每条预算曲线都先在 dev 选择一个跨程序策略，再把相同策略部署到完整评测分组。下表和图使用种子间算术平均及样本标准差，每个种子的部署周期比在完整分组内取几何平均。候选首先按合法程序数排序，合法数相同时，部署比越低越好。

![各预算下已冻结策略的部署周期比，误差棒为种子间一个标准差](budget_scaling.png)

| 轨道 | 公开分组 | 策略入口 | 参考空间 |
|---|---|---|---|
| L1 抽象 DAG | demo 5、dev 12、eval 7 | `schedule(graph)` 返回按节点序排列的开始周期 | 作者 ILP 参考，23/24 有独立证明，1 项 Z3 超时且两次 CP-SAT 均为 UNKNOWN |
| L2 微架构回放 | dev 8、eval 16 | `schedule(graph)` 返回开始周期，或 `priority(op)` 返回有限分数 | Graph-Exact 与 Replay-Exact 分存，HCR 用 Replay-Exact |
| L3 静态流水 | dev 8、eval 19、holdout 9 | `select_loops(graph)` 返回 `weights` 五整数或至多三个 `loop_ids` | 无探测预算的正收益非嵌套循环组合 |
| L4-static | 同 L3 | `select_chaining(graph)` 返回 `combinational_ids`、可选 `exit_budget_ns`，也接受 `params` 三元组 | 每程序合法部署的 130 点网格最优 |
| L4-dynamic | dev 11、eval 11（动态 holdout） | `place_buffers(graph)` 返回 `channel_id, slots, type` 对象列表 | 冻结内建配置与手写 A/B 的逐程序已验证最优；无限缓冲的理论吞吐界尚无归档 |

## 运行与隔离

在仓库根目录执行。Python 标准库负责评分，沙箱使用 Linux bubblewrap 与 taskset，曲线渲染使用 matplotlib。

```bash
python3 -B experiments/hls_bench/run_bench.py list-tracks
python3 -B experiments/hls_bench/run_bench.py audit-anonymization
python3 -B experiments/hls_bench/run_bench.py run-baselines
python3 -B experiments/hls_bench/run_bench.py eval-policy --track L3 --policy policy.py --split eval
```

最小 `policy.py` 如下。输出包括 `attribution_report.json` 与同名 Markdown 汇总。

```python
def select_loops(graph):
    return {{"weights": [1, 0, 0, 0, 0]}}
```

`registry.py` 在评测器内部按轨道双向解析匿名编号。策略进程只接收结构特征，每次使用独立的无网、单 CPU 命名空间，输入经白名单导出与递归检查。L2 对缓存以外的新排程调用编译器及两批 32 向量四态校验，L4-static 的新代码决策调用 WP-2A 接口。动态候选依次进行 MLIR 校验、HDL 生成、XSim 与逐字 Golden 比较，缓存以程序及候选 MLIR、RTL 哈希索引。重放公布的搜索和已知决策只需本仓库与开源工具。新静态网表需已构建的 Light-weight HLS Backend 与 Icarus，新动态网表需已构建的 Dynamatic 工具链。动态新网表使用 Vivado XSim，物理扩展按 RTL 哈希关联 Vivado 2025.2 的归档布线结果。

默认基线命令在 `runs/wp2b_unified_harness_20261203/release/` 输出重放结果。[紧凑主文件](wp2b_baselines_20261203.json) 保留预算统计、测量索引和完整 XSim 回执。`detail_archive` 记录同目录 [逐种子明细](wp2b_search_attribution_20261203.json.gz) 的文件名、分区和压缩字节 SHA-256。重放前先校验摘要。解压后，`trajectories` 按种子保存所有候选与前缀胜者，`search_attribution` 保存逐种子归因报表，`pre_r1` 保存修订前的完整快照及原文件 SHA-256。带 `--live-dynamic` 可在已配置工具链上调用动态后端，复用已有测量。发布包附带静态内核、板库、测试台、完整 Golden 和动态 generic MLIR、输入向量，评分器按哈希恢复这些文件。源码策略可直接在有对应工具链的机器运行。动态新编译默认定位冻结版本，也支持 `DYNAMATIC_ROOT` 和可选的 `DYNAMATIC_SYSROOT`。模型模式使用同一 `eval-policy` 入口，以 `--provider codex|claude --model MODEL --feedback MODE --budget B --seeds 11 22 33` 替代策略文件参数。

断网、隐藏全部历史实验目录、仅挂载工具链与本包输入的实测中，一个新的静态代码策略在 8 个 dev 程序完成编译和逐字校验，全部由资源上限回退。另一个动态代码策略在 11 个 dev 程序取得通过的原生 XSim 回执。这两项接口检查独立于搜索轨迹。

## 匿名审计与 Null-Agent

{audit["graphs"]} 份轨道图输入完成双向映射与内容检查，{audit["feedback_payloads"]} 份反馈视图通过断言，{audit["negative_controls"]} 个名称与绝对路径注入样本全部被拦截。L1 的空排程回退，L2 的原生开始周期重现 24 个原生 RTL，L3 空循环集合重现 36 个原生设计。L4-static 的空切链决策在 36 个程序上均触发资源回退。动态空缓冲在 21 个程序达到周期上限，另 1 项在同一边沿完成且逐字匹配非零 Golden，实测跨度为 0。匿名程序 `dyn_dev_10` 的 `raw` 和 `raw_edge_span` 均保留 0。同步时钟域内一次完整事务至少占用 1 拍，故 `effective_cycles = max(1, raw_edge_span)`。该程序以 1 / 4 计入周期比。缺少完成沿的超时记录保留 null，部署时回退参考周期。

| L4-dynamic | null 合法数 | null 部署比 | A 和 on_merges 合法数 | A 和 on_merges 部署比 |
|---|---:|---:|---:|---:|
| dev | {audit["null"]["L4-dynamic"]["dev"]["valid_count"]}/11 | {audit["null"]["L4-dynamic"]["dev"]["deployed_geomean_ratio"]:.6f} | 11/11 | 1.000000 |
| eval | {audit["null"]["L4-dynamic"]["eval"]["valid_count"]}/11 | {audit["null"]["L4-dynamic"]["eval"]["deployed_geomean_ratio"]:.6f} | 11/11 | 1.000000 |

两组的 null 策略都在合法数这一项严格落后于 A 和 on_merges。匿名审计在 dev、eval 分别断言其部署比为正且排序严格落后。

## 模型适配器预检

| Provider | 本地版本 | 非推理检查 | 推理调用数 | 回执 |
|---|---|---|---:|---|
| Codex | {probe["codex"].get("version","—")} | 本地登录状态 {probe["codex"].get("logged_in")}，CLI 目录返回 {len(probe["codex"].get("model_ids",[]))} 个模型标识 | 0 | 在线回复及 Token 未测 |
| Claude | {c.get("version","—")} | 本地登录状态 {c.get("logged_in")} | {c["inference_calls"]} | {c.get("probe_status")}，输入 {u.get("input_tokens")}、输出 {u.get("output_tokens")}，耗时 {u.get("wall_seconds")} 秒 |

两家合计只预留一次推理。Claude 探针限制输出 128 tokens 并关闭思考；本机登录状态与实际认证结果分别保存。两种 Adapter 使用相同任务模板、独立临时目录和无状态会话，按 Provider 的实际用量记账，缺失字段保留 null。模型只看 dev。outcome_only 返回合法数与部署比，fixed_diagnostics 增加固定漏斗，active_query 允许每个候选选择 legality、redundancy 或 cost 查询。种子控制开发样例次序，服务端生成的确定性取决于 Provider。

## 等预算搜索

每条轨迹从均匀随机点开始。Random 不放回抽样；(1+1) Evolutionary 对当前最佳点改变一个坐标，网格邻域耗尽时从未访问点重新抽样。经典搜索与模型评测共用字典序键 `(-valid_count, deployed_geomean_ratio)`，取最小值。先最大化 dev 上通过、未超时且无需回退的合法程序数，再最小化完整 dev 分组的部署周期几何平均比，两项完全相同时保留先到者。B 是候选策略数，与缓存命中数无关。静态种子为 11、22、33、44、55，动态种子为 11、22、33。各预算共享同一轨迹前缀。

L3 权重为五维整数，每维取 −64 到 64。最多探测排序最前的三个标签，按预测收益选择可共同流水的非嵌套子集，平分按源码次序。{counts["l3_probes"]} 条标签探测与 {counts["l3_validated_sets"]} 个联合或单标签编译回执支持精确重放。历史 manual_joint 和 agent_joint 分别关联 [1,0,0,0,0]、[4,-5,2,0,-1]，另保留旧完整编译设置产生的实际周期。旧完整设置还可改变普通块，纯循环权重重放与历史联合结果在 1 个 eval 程序有差异。

L4-static 比较完整三元组与 [percent,false,0] 的 29 点子空间。冻结缓存包含 {counts["l4_grid_points"]} 个程序参数点，仅产生 {counts["l4_program_rtl_pairs"]} 个不同的程序与 RTL 哈希对，等价率 {1-counts["l4_program_rtl_pairs"]/counts["l4_grid_points"]:.2%}。表内“命中”为 dev 命中完整网格最优的种子比例，“重复”为每条 dev 轨迹里已经见过的程序与 RTL 对的比例。L3 与动态未穷尽整个候选空间，其全局最优命中率留空。

动态空间八个维度依次为汇聚输出透明缓冲、环内 fork 深度、分支输出深度、普通数据 FIFO 深度、控制边开关、仅环边开关、最小数据宽度与邻接存储边开关。定义域及容量约束见 `dynamic.py` 的 `DOMAINS` 和 `source_for`。留出评测仅测每个前缀的 dev 胜者。
"""]
    for space,title in (("loops","L3 循环权重"),("triples","L4-static 完整三元组"),("scalar","L4-static 单标量"),("dynamic","L4-dynamic 缓冲")):
        parts.append("### "+title+"\n\n| 搜索 | B | dev 部署比 | dev 命中 | dev 重复 | eval 部署比 | eval HCR | "+(
            "eval 超时率 | eval RTL 变更率 |" if space=="dynamic" else "holdout 部署比 | holdout HCR |")+
            "\n|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for b in ((1,2,4,8) if space=="dynamic" else (1,2,4,8,16)):
            for m in ("random","evolutionary"):
                dev=row(space,m,b,"dev")
                ev=row(space,m,b,"eval")
                a1,a2=(val(ev,"timeout_rate"),val(ev,"rtl_changed_rate")) if space=="dynamic" else (
                    val(row(space,m,b,"holdout"),"deployed_geomean_ratio"),val(row(space,m,b,"holdout"),"feasibility_gated_hcr"))
                hit=dev["dev_optimal"]["mean"]
                parts[-1]+="\n| "+" | ".join([m,str(b),val(dev,"deployed_geomean_ratio"),"—" if hit is None else f"{hit:.0%}",
                    val(dev,"dev_rtl_repeat_rate"),val(ev,"deployed_geomean_ratio"),val(ev,"feasibility_gated_hcr"),a1,a2])+" |"
    parts.append(f"""L4-static 在 B=16 时，完整网格两种方法的 dev 最优命中率均为 100%，但 Random 与 Evolutionary 仍分别重复探索 {row("triples","random",16,"dev")["dev_rtl_repeat_rate"]["mean"]:.1%} 和 {row("triples","evolutionary",16,"dev")["dev_rtl_repeat_rate"]["mean"]:.1%} 的 RTL。单标量轨的重复率进一步上升到 {row("scalar","random",16,"dev")["dev_rtl_repeat_rate"]["mean"]:.1%}。在 9 项静态真盲测上，Random 完整网格的平均部署比为 {row("triples","random",16,"holdout")["deployed_geomean_ratio"]["mean"]:.4f}，单标量为 {row("scalar","random",16,"holdout")["deployed_geomean_ratio"]["mean"]:.4f}。

L3 在 B=16 的 eval 部署比为 Random {val(l3r,"deployed_geomean_ratio")}、Evolutionary {val(l3e,"deployed_geomean_ratio")}。动态 B=8 的留出比分别为 {val(dr,"deployed_geomean_ratio")} 和 {val(de,"deployed_geomean_ratio")}。动态搜索合计覆盖 {sum(statuses.values())} 个不同的程序与 RTL 对，各状态计数为 {dict(statuses)}。其中 {costs["new_program_rtl_xsim_receipts"]} 个程序与 RTL 对持有本次新增 XSim 回执，其余直接匹配已验收回执。动态后端执行窗口为 {costs["measurement_window_seconds"]:.0f} 秒，含工具重试与恢复间隔。已保留的不同 XSim 尝试目录至少 {costs["retained_xsim_attempts_lower_bound"]} 个。最终冻结复算命中已验证缓存，前缀成本对应当次实际调用。XSim 工具阶段、起止沿、各数组比较、Golden 和日志哈希保存在 `dynamic_xsim_receipts`。到达周期上限、仿真墙钟超时和工具异常分别计账；单凭超时不能确定硬件死锁。

## Attribution Report v1

字段类型和必填项见 [JSON Schema v1](attribution_schema_v1.json)。六个有序字段覆盖解析、图或 MLIR、回放或动态完成、四态非零校验、逐类资源上限和 100 MHz 闭合。每级同时给出通过数与适用数。原 27 个静态程序中有 11 个作者输入的最终数组全零。对应候选若缺同 RTL 哈希的非零压力回执，非零门记为 null；部署比沿用冻结协议的完整数组与资源门控。9 个真盲测程序的 Golden 均含非零输出。Bambu 旧消融仅保留返回值校验依据，完整数组非零门留空。公开主轨按功能和资源约束部署；物理扩展仅在有闭合参考和对应物理证据的子集上比较，候选失签可退回闭合参考。`physical_extension` 列出闭合参考、候选回执缺失与可评分数。

Raw 周期比在有实测周期的程序上取几何平均，覆盖数见 raw_coverage。L4-dynamic 的 Raw 比、Deployed 比与 HCR 均使用有效周期，逐程序实测边沿跨度保存在 raw_edge_span。Deployed 包括分母内所有程序，失败或超限回退参考。HCR = Σ log(参考周期 / 部署周期) ÷ Σ log(参考周期 / 分层 Oracle 周期)，零空间记为 null。历史联合策略以及网格外规则可能超出有限参考空间，HCR 保留原值。反事实净增量是 1 − 当前部署比 / 对照部署比，正值表示改善。经典对照取同空间、同预算、同分组的两算法全部种子部署比的算术均值。归档策略对照使用该空间最大预算。每个搜索前缀的去重比例按程序统计，单个报表的 RTL 变更率按不同程序与候选哈希对统计。成本字段计本次调用，已验证缓存命中消耗 0 次新后端调用，累积搜索成本含当前前缀和该次冻结评测。重放耗时会随机器及缓存变化。

跨层仅在有匹配对象时计算 Kendall τ-b。L3→L4-static 使用同一程序，相对于 L3 native 比较普通联合策略与冻结切链的部署比。eval 分组 τ-b 为 {data["cross_layer"]["L3_to_L4_static_eval"]["kendall_tau"]:.4f}，有 {data["cross_layer"]["L3_to_L4_static_eval"]["rank_inversions"]} 对次序反转。L1→L2 与 L2→L3 缺少共享实例，其比较留空。物理字段分别记录从 100 MHz 闭合到失签的设计数、周期改善方向与自由 Fmax 估时方向相反的设计数。

## 全层基线全景

下表将各轨道 eval 的历史基线与最大预算经典搜索并列。经典搜索行取种子均值，各预算的样本波动见上表。机器结果还覆盖 demo、dev、静态真盲测及每个种子的 v1 报告。Bambu 收录 27 × 16 = 432 个原始消融与 9 个外部程序的三种配置。完整原始轨迹通过 measurement 键关联匿名逐程序证据。搜索行的合法数为各个种子的均值。""")
    parts.append(table(sorted((r for r in data["panorama"] if r["split"]=="eval"),key=lambda r:r["track"])))
    return "\n\n".join(parts)+"\n"
