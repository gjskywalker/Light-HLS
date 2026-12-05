"""从同一份发布数据绘制论文插图和中文实测表。"""
import os
from collections import Counter, defaultdict

from registry import HERE, PHASE3
from run_phase3_matrix import MODELS
from phase3_r1_audit import HISTORICAL

LAYERS=(("L1","eval"),("L2","eval"),("L3","eval"),("L3","holdout"),
        ("L4-static","eval"),("L4-static","holdout"),("L4-dynamic","eval"))
NAMES=("Astra 6.2","Sol 6.2","Sol 5.6","Neon 4 low","Hydrogen 4 low","Carbon 4 low")
COLORS=("#0072B2","#009E73","#7851A9","#D55E00","#A86E00","#36454F")
MODES=("outcome_only","fixed_diagnostics","active_query")


TRACK_ORDER=("L1","L2","L3","L4-static","L4-dynamic")
SPLIT_ORDER=("dev","eval","holdout")
MODEL_ORDER=(*MODELS,*HISTORICAL)


def table_key(fields):
    # Keys may occupy separate columns or share a cell such as "L3 eval".
    words={word for field in fields for word in field.split()}
    return tuple(next((i for i,name in enumerate(order) if name in words),len(order))
                 for order in (TRACK_ORDER,SPLIT_ORDER,MODEL_ORDER,MODES))


def ordered_tables(lines):
    result=[]
    i=0
    while i<len(lines):
        if not lines[i].startswith("|"):
            result.append(lines[i])
            i+=1
            continue
        header,separator=lines[i:i+2]
        if header.count("|")!=separator.count("|") or not separator.startswith("|---"):
            raise ValueError("Markdown 表头和分隔行不一致 "+header)
        i+=2
        rows=[]
        while i<len(lines) and lines[i].startswith("|"):
            if lines[i].count("|")!=header.count("|"):
                raise ValueError("Markdown 数据列数不一致 "+lines[i])
            rows.append(lines[i])
            i+=1
        result.extend((header,separator))
        result.extend(sorted(rows,key=lambda row:table_key(row.strip("|").split("|"))))
    return result


def figures(data,output=None):
    output=output or HERE
    os.environ.setdefault("MPLCONFIGDIR",str(PHASE3/"plot-cache"))
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.ticker import FixedLocator, FuncFormatter, NullLocator
    from matplotlib.transforms import offset_copy
    plt.rcParams.update({"font.family":"DejaVu Sans","font.size":10,"axes.spines.top":False,"axes.spines.right":False})
    groups={(g["model"],g["track"],g["split"],g["feedback"]):g for g in data["groups"]}
    fig,axes=plt.subplots(2,1,figsize=(12.4,7.8),sharex=True,layout="constrained")
    for ax,k,label in zip(axes,("deployed_geomean_ratio","feasibility_gated_hcr"),
                          ("Deployed cycle ratio (lower is better)","Headroom capture ratio (higher is better)")):
        ax.set_ylabel(label)
        for j,(track,split) in enumerate(LAYERS):
            for i,(model,color) in enumerate(zip(MODELS,COLORS)):
                g=groups.get((model,track,split,"fixed_diagnostics"))
                if g and g[k]["mean"] is not None:
                    ax.errorbar(j+(i-4)*.097,g[k]["mean"],yerr=g[k]["sd"],fmt="o",ms=5,
                                color=color,elinewidth=1,capsize=2)
            base=data["baselines"][track][split]
            for i,(algo,marker) in enumerate((("random","s"),("evolutionary","D"))):
                v=base[algo+"_B4"][k]
                if v["mean"] is not None:
                    ax.errorbar(j+(.20+i*.097),v["mean"],yerr=v["sd"],fmt=marker,ms=4,mfc="white",
                                color="#394655",capsize=2)
            value=base["oracle"] if k=="deployed_geomean_ratio" else (1 if abs(base["oracle"]-1)>1e-12 else None)
            if value is not None:
                ax.scatter(j+.394,value,marker="*",s=55,color="#172837")
        ax.axhline(1 if k=="deployed_geomean_ratio" else 0,ls="--",lw=.8,color="#8b95a0")
        ax.grid(axis="y",alpha=.18)
        if k=="deployed_geomean_ratio":
            ax.set_yscale("log",base=2)
            ticks=(.25,.5,.625,.75,.875,1,1.25,1.5,2,3,4,6,8)
            ax.set_ylabel("Deployed cycle ratio (log scale)\nLower is better")
        else:
            ax.set_yscale("symlog",linthresh=1,linscale=1,base=2)
            ticks=(-16,-8,-4,-2,-1,-.5,0,.5,1,2,4,8,16)
            ax.set_ylabel("Headroom capture ratio\nLinear within ±1, log outside")
        ax.yaxis.set_major_locator(FixedLocator(ticks))
        ax.yaxis.set_major_formatter(FuncFormatter(lambda value,pos:f"{value:g}"))
        ax.yaxis.set_minor_locator(NullLocator())
    axes[-1].set_xticks(range(len(LAYERS)),[t+"\n"+s for t,s in LAYERS])
    handles=[Line2D([],[],ls="",marker="o",color=c,label=n) for c,n in zip(COLORS,NAMES)]
    handles += [Line2D([],[],ls="",marker=m,mfc="white",color="#394655",label=n) for m,n in
                (("s","Random B4"),("D","Evo B4"),("*","Layer oracle"))]
    axes[0].legend(handles=handles,ncols=3,loc="lower center",bbox_to_anchor=(.5,1.03),frameon=False)
    if not data["complete"]:
        fig.suptitle(f'Incomplete matrix · {data["measured_cells"]} of {data["planned_cells"]} trajectories measured')
    fig.savefig(output/"phase3_cross_layer.png",dpi=300)
    plt.close(fig)

    fig,axs=plt.subplots(2,2,figsize=(14,8.5),layout="constrained")
    marks=("o","s","^")
    for row,tr in enumerate(("L2","L4-dynamic")):
        left,right=axs[row]
        points=[]
        tied=defaultdict(list)
        for i,(model,c) in enumerate(zip(MODELS,COLORS)):
            for j,mode in enumerate(MODES):
                g=groups.get((model,tr,"eval",mode))
                if not g:
                    continue
                v=g["deployed_geomean_ratio"]
                left.errorbar(i+(j-1)*.2,v["mean"],yerr=v["sd"],fmt=marks[j],color=c,capsize=2)
                cost=g["tokens"]["total_tokens"]
                if cost["missing_attempts"]==0:
                    x,y=cost["per_seed"]["mean"],v["mean"]
                    points.append((x,y))
                else:
                    x=cost["known_sum"]/len(g["seeds"])
                    y=v["mean"]
                tied[x,y].append((c,marks[j],cost["missing_attempts"]>0))
        for (x,y),symbols in tied.items():
            for index,(color,marker,lower_bound) in enumerate(symbols):
                dx=(index-(len(symbols)-1)/2)*7
                transform=offset_copy(right.transData,fig=fig,x=dx,units="points")
                right.scatter(x,y,marker=marker,edgecolors=color,facecolors="none" if lower_bound else color,
                              s=34,transform=transform)
            if any(s[2] for s in symbols):
                right.annotate("→",xy=(x,y),xytext=(5+3.5*(len(symbols)-1),0),textcoords="offset points",
                               va="center",color="#46525c",fontsize=9)
        if tied:
            right.update_datalim(list(tied))
            right.autoscale_view()
            right.margins(x=.10)
        frontier=[]
        for x,y in sorted(set(points)):
            if not frontier or y<frontier[-1][1]:
                frontier.append((x,y))
        if frontier:
            right.plot(*zip(*frontier),color="#52616a",ls="--",lw=1,zorder=0)
            right.scatter(*zip(*frontier),s=83,facecolors="none",edgecolors="#303d49",linewidths=.85,zorder=1)
        left.set_xticks(range(len(NAMES)),[n.replace(" 4 low","\n4 low") for n in NAMES])
        right.ticklabel_format(style="sci",axis="x",scilimits=(3,4))
        right.set_xlabel("Mean total tokens per four-proposal trajectory")
        for ax in (left,right):
            ax.set_ylabel(tr+"\ndeployed cycle ratio")
            ax.grid(axis="y",alpha=.18)
        if not any(k[1]==tr for k in groups):
            for ax in (left,right):
                ax.text(.5,.55,"No matrix measurements",ha="center",transform=ax.transAxes,color="#525f69")
    axs[0,0].set_title("Feedback regime · mean ± sample SD")
    axs[0,1].set_title("Pareto optima ringed · open markers are cost lower bounds")
    axs[0,0].legend(handles=[Line2D([],[],ls="",marker=m,color="#44515a",label=label) for m,label in
                             zip(marks,("Outcome","Fixed diagnostics","Active query"))],
                    loc="lower center",bbox_to_anchor=(.5,1.12),frameon=False,ncols=3)
    axs[0,1].legend(handles=handles[:len(NAMES)],loc="lower center",bbox_to_anchor=(.5,1.12),frameon=False,ncols=3)
    fig.savefig(output/"phase3_feedback_and_pareto.png",dpi=300)
    plt.close(fig)


def num(x,n=4):
    return "—" if x is None else f"{x:.{n}f}"


def pm(v):
    return num(v["mean"])+" ± "+num(v["sd"]) if v["n"] else "—"


def effort_section(d):
    audit=d["effort_mismatch_audit"]
    old=audit["formal"]
    total=sum(row["attempts"] for row in old.values())
    killed=sum(row["killed"] for row in old.values())
    stream=sum(row["killed_last_log_sse_stream"] for row in old.values())
    first=audit["first_round_all_attempts"]
    old_group=next(g for g in audit["groups"] if (g["model"],g["track"],g["feedback"],g["split"])==
                   (HISTORICAL[0],"L2","active_query","eval"))
    old_fixed=next(g for g in audit["groups"] if (g["model"],g["track"],g["feedback"],g["split"])==
                   (HISTORICAL[0],"L2","fixed_diagnostics","eval"))
    lines=["## 跨厂商推理预算对齐与时限截断敏感性审计","",
           f'首轮 {sum(r["attempts"] for r in first.values())} 份回执包含探针与冒烟。在状态为 ok 的回执中，'
           f'三款 GPT 的推理 Token 中位数介于 {min(first[m]["median_ok_reasoning_tokens"] for m in MODELS if MODELS[m]=="codex"):,.0f} 与 '
           f'{max(first[m]["median_ok_reasoning_tokens"] for m in MODELS if MODELS[m]=="codex"):,.0f} 之间，'
           f'Neon medium 为 {first[HISTORICAL[0]]["median_ok_reasoning_tokens"]:,.0f}。下表仅计正式 B=4 搜索，故中位数与上述全量口径略有差异。', "",
           "| 模型 | 正式尝试 | ok | 超时 / SIGKILL | 成功回执推理 Token 中位数 | 成功回执墙钟中位数（秒） | 全部尝试墙钟中位数（秒） |",
           "|---|---:|---:|---:|---:|---:|---:|"]
    rows={**d["effort_alignment"],**old}
    for model,row in rows.items():
        lines.append(f'| {model} | {row["attempts"]} | {row["ok"]} | {row["timeout"]} / {row["killed"]} | '+
                     " | ".join([num(row["median_ok_reasoning_tokens"],1),num(row["median_ok_wall_s"],1),num(row["median_all_wall_s"],1)])+" |")
    lines+=["",f'首轮两个 medium 档共 {total} 次正式尝试，{killed} 次（{100*killed/total:.1f}%）在 180 秒 CLI 限额及 3 秒收尾等待后由宿主 SIGKILL。'
            f'这 {stream} 份日志的最后事件仍是生成请求的 SSE 流，没有结束用量可供复原。超时提案缺少可部署策略，会把相应单元推向原生回退。'
            f'同轮 Neon medium 的 L2 active_query 在 eval 上仍达到部署比 {num(old_group["deployed_geomean_ratio"]["mean"])}、HCR '
            f'{num(old_group["feasibility_gated_hcr"]["mean"])}。该模型的固定诊断部署比为 {num(old_fixed["deployed_geomean_ratio"]["mean"])}，'
            f'切换主动查询后，平均合法数由 {num(old_fixed["valid_count"]["mean"],2)}/16 上升到 {num(old_group["valid_count"]["mean"],2)}/16。'
            '两组都受到时限影响。完整的 54 条轨迹、冒烟与对应原始回执均在明细审计字段中。']
    lines+=["","按轨道分解首轮 medium 尝试。最后一列统计四次提案后仍无可部署胜者的轨迹数。","",
            "| 轨道 | 模型 | 正式提案超时 / 提案 | 无胜者 / 轨迹 |","|---|---|---:|---:|"]
    for row in audit["by_track"]:
        lines.append(f'| {row["track"]} | {row["model"]} | {row["timeout"]}/{row["proposals"]} | {row["no_winner"]}/{row["trajectories"]} |')
    lines+=["","首轮 medium 的 CLI 账本还包含探针与冒烟。","",
            "| 模型 | 全部 CLI 尝试 | 模型选择拒绝 | 多轮回执 | 已保留客户端日志 |","|---|---:|---:|---:|---:|"]
    for model in HISTORICAL:
        row=audit["client_diagnostics"][model]
        lines.append("| "+model+" | "+" | ".join(str(row.get(k,0)) for k in
                     ("attempts","model_selection_errors","multiple_turns","cli_log_files"))+" |")
    current=d["effort_alignment"]
    for vendor in ("codex","agy"):
        subset=[current[m] for m in MODELS if MODELS[m]==vendor and m in current]
        if not subset:
            continue
        ok=sum(r["ok"] for r in subset)
        attempted=sum(r["attempts"] for r in subset)
        timeouts=sum(r["timeout"] for r in subset)
        lines+=["",f'{vendor} 主矩阵正式回执成功 {ok}/{attempted}（{100*ok/attempted:.1f}%），超时 {timeouts} 次。']
    if d["complete"]:
        gemini=[current[m] for m in MODELS if MODELS[m]=="agy"]
        gpt=[current[m] for m in MODELS if MODELS[m]=="codex"]
        success=lambda rows:sum(r["ok"] for r in rows)/sum(r["attempts"] for r in rows)
        carbon=current["gemini-4-carbon-low"]
        lines+=["",f'Gemini low 和 GPT medium 的正式成功率相差 {100*(success(gemini)-success(gpt)):+.2f} 个百分点（Gemini 减 GPT）。'
                f'Carbon low 成功回执的推理用量中位数为 {num(carbon["median_ok_reasoning_tokens"],0)}，同时有 {carbon["timeout"]} 次超时、'
                f'{carbon["status"].get("invalid_json",0)} 次 JSON 解析失败。超时回执的最终推理量未知。']
    if audit.get("pre_r1_calibration"):
        pilots={r["model"]:r for r in audit["pre_r1_calibration"]}
        lines+=["","QA 单步校准与 R1 冒烟分别留存。两者使用独立会话，下列墙钟单位为秒，推理用量单位为 Token。","",
                "| 模型 | QA 墙钟 | QA 推理量 | R1 冒烟墙钟 | R1 冒烟推理量 |","|---|---:|---:|---:|---:|"]
        for trial in d["smoke_attempts"]:
            pilot=pilots.get(trial["model"])
            if pilot:
                lines.append(f'| {trial["model"]} | {num(pilot["wall_seconds"],1)} | {pilot["reasoning_tokens"]} | '
                             f'{num(trial["wall_seconds"],1)} | {trial["reasoning_tokens"]} |')
    if d["complete"]:
        gpt=[current[m] for m in MODELS if MODELS[m]=="codex"]
        neon=current["gemini-4-neon-low"]
        max_gpt=max(r["median_ok_reasoning_tokens"] for r in gpt)
        lines+=["",f'在成功的正式请求中，Neon 的推理用量中位数从 medium 的 {num(old[HISTORICAL[0]]["median_ok_reasoning_tokens"],1)} '
                f'降至 low 的 {num(neon["median_ok_reasoning_tokens"],1)}，为三个 GPT 中最高中位数的 '
                f'{neon["median_ok_reasoning_tokens"]/max_gpt:.2f} 倍。单次 L1 校准无法证明所有轨道的实际用量和延迟严格相等。']
    quota=d.get("quota_interruption",{})
    if quota.get("pre_admission_rejections"):
        lines+=["",f'补测期间 agy 有 {len(quota["pre_admission_rejections"])} 次请求在生成前因账户配额被拒（HTTP 429）。'
                f'服务端给出可恢复时间 {quota["declared_resume_utc"]}。调度器保留中断时的步骤、原始回执和总成本，仅从首次未获准生成的位置续跑。'
                '上表的时延取单次 CLI 尝试实测墙钟。端到端搜索时间包含等待恢复的时间，长等待在 quota_interruption 中单列。全部配额拒绝计入 CLI 总账。已进入生成后触及时限的提案按原结果计分。']
    lines+=["","两侧采用相同的提案预算、种子、Prompt 模板、反馈协议和时限。表中成功用量以 CLI 各自的分词口径统计，超时回执保留在成功率和全部尝试墙钟的分母中。Carbon low 的思考用量单列作为非思考对照。"]
    return lines


def l2_section(groups):
    lines=["","### L2 原生排程与诊断反馈","",
           "分类逐项对照提交的起始周期向量与原生向量的 SHA-256。原生表示全部程序返回原生向量，更改表示至少一个程序的向量不同，其余归入不完整。提案使用 dev 向量，冻结胜者使用 eval 向量。","",
           "| 模型 | 反馈 | dev 提案（原生 / 更改 / 不完整） | eval 胜者（原生 / 更改 / 不完整） | eval 部署比 | eval HCR |",
           "|---|---|---:|---:|---:|---:|"]
    selected=[g for g in groups if g["track"]=="L2" and g["split"]=="eval"]
    for g in selected:
        behavior=g["l2_schedule_behavior"]
        counts=[" / ".join(str(behavior[k].get(name,0)) for name in ("native","changed","incomplete"))
                for k in ("dev_proposals","frozen_seeds")]
        lines.append("| "+" | ".join([g["model"],g["feedback"],*counts,num(g["deployed_geomean_ratio"]["mean"]),
                                       num(g["feasibility_gated_hcr"]["mean"])])+" |")
    gpt=[g for g in selected if MODELS[g["model"]]=="codex" and g["feedback"]=="fixed_diagnostics"]
    if gpt:
        counts=Counter()
        for g in gpt:
            counts.update(g["l2_schedule_behavior"]["frozen_seeds"])
        lines+=["",f'固定诊断下，三款 GPT 的 {sum(counts.values())} 个冻结种子中，{counts["native"]} 个在 eval 全集复现原生向量。'
                "Astra 的实际胜者包含 `return [node['native_start'] for node in graph['nodes']]`。保留原生排程可通过图约束、隐藏回放和双向量验证。"
                "三款 GPT 在这一路径上均取得平均合法数 16/16、部署比 1.0000、HCR 0.00。dev 先按合法数选胜，平局保留较早提案。"]
    for m in MODELS:
        if MODELS[m]!="agy":
            continue
        modes={g["feedback"]:g for g in selected if g["model"]==m}
        if not set(MODES)<=modes.keys():
            continue
        fixed,active=modes["fixed_diagnostics"],modes["active_query"]
        delta=active["deployed_geomean_ratio"]["mean"]-fixed["deployed_geomean_ratio"]["mean"]
        lines+=["",f'{m} 在主动查询下有 {active["l2_schedule_behavior"]["dev_proposals"].get("changed",0)}/12 个 dev 提案改动排程，'
                f'合法性、冗余与成本查询分别为 '+ "、".join(str(active["query_use"].get(q,0)) for q in ("legality","redundancy","cost"))+
                f' 次。相对固定诊断，eval 部署比差值为 {delta:+.4f}（负值表示周期减少）。']
    return lines


def document(d):
    s=d["settings"]
    groups=sorted(d["groups"],key=lambda g:table_key([g[k] for k in ("track","split","model","feedback")]))
    lines=["# Phase 3 跨厂商全层评测","",
           f'Light-weight HLS Backend 共登记 {d["planned_cells"]} 条正式轨迹，取得 {d["measured_cells"]} 条逐种子实测结果。'
           +("六模型门禁通过。" if d["smoke"]["passed"] else "六模型门禁尚未通过。"),
           "", "## 模型与协议","", "| 模型 | Provider | CLI 版本 | 推理档 | 首次冒烟 | 后续冒烟 |","|---|---|---|---|---|---|"]
    for model,provider in MODELS.items():
        trials=sorted((r for r in d["smoke_attempts"] if r["model"]==model),key=lambda r:r["started"])
        describe=lambda r:f'{r["usage"]}，dev {r["dev_valid"]}/12，eval {r["eval_valid"]}/7'
        lines.append(f'| {model} | {provider} | {d["provider_preflight"][provider]["version"]} | {d["model_protocols"][model]["reasoning_effort"]} | '+
                     (describe(trials[0]) if trials else "未测")+" | "+("、".join(map(describe,trials[1:])) or "—")+" |")
    lines+=["","每条正式轨迹含四次提案，随机种子为 11、22、33。种子决定匿名样例图顺序。服务端采样由各 CLI 管理。GPT 使用 codex medium，Gemini 使用 agy low。正式请求共用 180 秒限额，实际推理开销见下表。每步可见完整 dev 反馈历史、当前胜者及最近落选代码。胜者先按合法数排序，再按部署周期比排序，平局保留较早提案。L3 与 L4-static 各自将同一份胜者部署到 eval 19 和独立 holdout 9。L1、L2、L4-dynamic 的 eval 分别含 7、16、11 个程序。",
           "",f'每次推理使用独立空工作目录、文件系统和进程命名空间。匿名审计覆盖 {d["audit"]["graphs"]} 份图、{d["audit"].get("prompt_checks",0)} 个多步 Prompt 检查、{d["audit"]["feedback_payloads"]} 个反馈视图，泄露数 {d["audit"]["leaks"]}。Codex 启用输出 schema。Gemini 的完整参数探针在 response 中串接了多个对象，计为 invalid_json。兼容模式保留 sandbox，移除 json-schema，要求单个 JSON 对象并禁用工具。两个适配器依次尝试原文和单一外层代码块。',
           "", *effort_section(d), "", "## 主矩阵与经典搜索","",
           "部署比是单个种子在整组程序上的候选周期与参考周期之比的几何平均。无合法部署时按参考周期回退。表中数据为相同三个种子的均值 ± 样本标准差。动态最大预算为 8，其他轨道为 16。L3 和两条 L4 轨道采用 WP-2B 归档。L1 和 L2 的 Random、Evo 是本阶段补测的列表排程对照。HCR 的分母是逐程序 Oracle 的总对数改进空间，分母为零的结果留空。",
           "", "| 轨道与分组 | 模型或对照 | 预算 | 合法数 | 部署比 | HCR |","|---|---|---:|---:|---:|---:|"]
    for tr,sp in LAYERS:
        for m in MODELS:
            g=next((x for x in groups if (x["track"],x["split"],x["model"],x["feedback"])==(tr,sp,m,"fixed_diagnostics")),None)
            lines.append(f'| {tr} {sp} | {m} | 4 | '+
                         (" | ".join(pm(g[k]) for k in ("valid_count","deployed_geomean_ratio","feasibility_gated_hcr")) if g else "未测 | — | —")+" |")
        ref=d["baselines"][tr][sp]
        methods=("random","evolutionary","scalar_random","scalar_evolutionary") if tr=="L4-static" else ("random","evolutionary")
        for method in methods:
            for b,blabel in (("B4",4),("max",8 if tr=="L4-dynamic" else 16)):
                vals=ref[method+"_"+b]
                if vals["deployed_geomean_ratio"]["n"]:
                    lines.append(f'| {tr} {sp} | {method} | {blabel} | '+" | ".join(pm(vals[k]) for k in
                                 ("valid_count","deployed_geomean_ratio","feasibility_gated_hcr"))+" |")
    lines+=["","| 分组 | Native 部署比 | 手写启发式部署比 | 分层 Oracle 周期比 |","|---|---:|---:|---:|"]
    for tr,sp in LAYERS:
        ref=d["baselines"][tr][sp]
        lines.append("| "+tr+" "+sp+" | "+" | ".join(num(ref[k]) for k in ("native","manual","oracle"))+" |")
    lines+=["","主 JSON 的 `pooled` 字段还给出合并全部程序×种子观测后的合法总数、几何平均周期比、HCR 和实际覆盖数。L4-static 表中另列 WP-2B 标量搜索。该轨道图中的经典搜索及反事实净增益采用完整三参数空间。"]
    lines+=["","反事实净增益按每个种子计算 1 − 模型部署比 / 对照部署比，再报告三种子的均值 ± 样本标准差（%）。经典对照取同一分组、种子和预算下 Random 与 Evo 部署比的算术平均。正值表示模型周期更少。逐种子原始报告中的旧版参考值也保留在明细中。",
            "","| 轨道与分组 | 模型 | 对 Native | 对手写策略 | 对经典 B=4 | 对经典最大预算 |",
            "|---|---|---:|---:|---:|---:|"]
    for tr,sp in LAYERS:
        for g in groups:
            if (g["track"],g["split"],g["feedback"])!=(tr,sp,"fixed_diagnostics"):
                continue
            values=[]
            for name in ("native","manual","classical_search_B4","classical_search_max"):
                v=g["counterfactual_net_gain"][name]
                values.append("—" if v["mean"] is None else f'{100*v["mean"]:.2f} ± '+
                              ("—" if v["sd"] is None else f'{100*v["sd"]:.2f}'))
            lines.append("| "+tr+" "+sp+" | "+g["model"]+" | "+" | ".join(values)+" |")
    lines+=["","跨层图的部署周期比纵轴采用对数刻度。HCR 在 −1 到 1 之间采用线性刻度，区间外采用对称对数刻度。误差线端点均来自原始尺度的均值 ± 样本标准差。"]
    lines+=["","补测的排程对照使用同一 WP-2B 采样器。四个整数权重各取 −2 到 2。L1 的特征依次为剩余关键路径、出度、延迟、入度。L2 的第四项为下游端口请求数，并复用原列表排程器、隐藏回放和独立 RTL 向量。Random 从未访问点均匀抽样。Evo 从现任胜者的一坐标邻域抽样，邻域用尽后重启。六条方法×种子轨迹先冻结 B=4 和 16 胜者，再读取 eval 图。"]
    lines+=["","L1 使用作者参考周期，全套 24 张图中 23 项有独立最优性证明。L2 使用可回放的精确排程。L3 使用合法非嵌套组合的逐程序最优。L4-static 使用经资源门控的 130 点网格最优。L4-dynamic 使用已验证配置与手工策略中的逐程序最优。代码策略可能超出后两项有限参考空间。"]
    lines+=["","![跨层部署比与 HCR](phase3_cross_layer.png)","","## 反馈消融与查询选择","",
            "| 轨道 | 模型 | 反馈 | 合法数 | 部署比 | HCR | legality / redundancy / cost |","|---|---|---|---:|---:|---:|---|"]
    for g in d["feedback_ablation"]:
        lines.append("| "+" | ".join([g["track"],g["model"],g["feedback"],*(pm(g[k]) for k in
            ("valid_count","deployed_geomean_ratio","feasibility_gated_hcr"))," / ".join(str(g["query_use"].get(k,0)) for k in ("legality","redundancy","cost"))])+" |")
    if not d["feedback_ablation"]:
        lines.append("| 两轨 | 全部 | 未测 | — | — | — | — |")
    lines+=l2_section(groups)
    lines+=["","每个反馈消融单元复用同模型、同种子的固定诊断主矩阵轨迹。Pareto 图按轨道比较每条四提案轨迹总 Token 的种子均值和部署比。有缺失用量的点以空心标记显示已知成本下界，前沿只连接成本完整的点。Gemini 使用 CLI 报出的 total_tokens，Codex 缺少该字段时按 input_tokens 加 output_tokens 计算。缓存读取量单列，两家 Token 口径与货币成本不能直接等同。","",
            "成本图中坐标相同的符号在同一横坐标两侧轻微错开，箭头表示该组含用量下界。","","![三路反馈和成本收益](phase3_feedback_and_pareto.png)","","## 合法性漏斗与策略坍缩",""]
    for model in MODELS:
        gs=[g for g in groups if g["model"]==model and g["feedback"]=="fixed_diagnostics" and g["split"]!="dev"]
        if not gs:
            lines.append(f"- {model} 尚无正式部署记录。")
            continue
        statuses=Counter()
        for g in gs:
            statuses.update(g["row_status"])
        static=[g for g in gs if g["track"]=="L4-static"]
        outside=sum(g["outside_grid_legal_pairs"] for g in static)
        forms=Counter()
        for g in gs:
            if g["split"]=="eval":
                forms.update(g["winner_forms"])
        lines.append(f"- {model} 的冻结胜者按实际返回决策和策略入口分类为 {dict(forms)}。静态网格外合法程序与 RTL 哈希组合共 {outside} 个。程序级部署状态为 {dict(statuses)}。")
    if groups:
        lines+=["","固定诊断 eval 的五级漏斗按实际适用的程序×种子计数。表内分母随轨道变化，未测阶段记为横线。",
                "", "| 模型 | 轨道 | 解析 | 图或 MLIR | 回放或完成 | 四态非零 | 逐类资源上限 |","|---|---|---:|---:|---:|---:|---:|"]
        for g in groups:
            if g["feedback"]=="fixed_diagnostics" and g["split"]=="eval":
                rates=[f"{n}/{total}" if total else "—" for n,total in g["funnel_counts"].values()]
                lines.append("| "+" | ".join([g["model"],g["track"],*rates])+" |")
        lines+=["","| 模型 | L2 图拒绝 / 隐式回放拒绝 | 动态 MLIR 拒绝 / 周期上限 / 工具墙钟超时 | 网格外合法例证 |",
                "|---|---:|---:|---|"]
        for model in MODELS:
            all_modes=[g for g in groups if g["model"]==model and g["split"]=="eval"]
            by_track={}
            for tr in ("L2","L4-dynamic"):
                counts=Counter()
                for g in all_modes:
                    if g["track"]==tr:
                        counts.update(g["collapse"]["dev_status"])
                by_track[tr]=counts
            l2,dyn=by_track["L2"],by_track["L4-dynamic"]
            novel=[p for g in groups if g["model"]==model and g["track"]=="L4-static" and g["split"]!="dev"
                   for p in g["collapse"]["outside_static_grid"]]
            sample=min(novel,key=lambda p:p["cycles"]/p["grid_oracle"]) if novel else None
            evidence=(f'{sample["id"]}，策略 {sample["policy_sha256"][:12]}，{sample["cycles"]} 拍，网格最优 {sample["grid_oracle"]} 拍'
                      if sample else "已测冻结策略无网格外合法 RTL")
            lines.append(f'| {model} | {l2["graph_rejected"]} / {l2["replay_rejected"]} | {dyn["mlir_rejected"]} / {dyn["simulation_cycle_limit"]} / {dyn["xsim_wall_timeout"]+dyn["xsim_elaboration_timeout"]} | {evidence} |')
        lines+=["","两列失败计数覆盖相应轨道三路反馈的 dev 提案，按程序计数。网格外例证来自冻结部署，取该模型相对网格 Oracle 周期比最低的例证。"]
    lines+=["","同一程序内，多个策略生成相同 RTL 才计入网表坍缩。静态网格外判定逐项比较全部历史网格 RTL。L3 胜者在隔离沙箱内重放以取得每程序返回值，L4 直接读取决策缓存。常量与变化分类基于整个观测集合，同一 RTL 的程序级合并单独计数。动态周期上限与 XSim 墙钟超时分别记账，两者都不能单独证明死锁。","","## Vivado 2025.2 OOC",""]
    p=d["physical"]["summary"]
    if "eligible_pairs" not in p:
        lines+=["正式矩阵尚未产生可签核的完整冻结胜者集合，新增布线 0 次。闭合率、资源变化、秩反转及门控收益均待测。"]
    else:
        lines+=[f'首轮 26 份历史候选回执及 30 份新增布线回执均已保留。在 xc7z020clg484-1、10 ns 下，{p["eligible_pairs"]} 个合法程序与 RTL 组合中，直接关联历史回执 {p["archived_pairs"]} 个，尚无既有签核的候选 {p["novel_pairs"]} 个，其中 Gemini 新候选 {p["r1_eligible_new_gemini"]} 个。R1 实际新增布线 {p["route_attempts"]} 次，得到 routed {p["new_routed"]} 份。测得的 {p["measured_pairs"]} 对中有 {p["closed_pairs"]} 对闭合，闭合率 {num(p["closure_rate"])}。',
                 "",f'配对参考网表有 {p["matched_reference_pairs"]} 对。由闭合变失签 {p["closed_to_unclosed"]} 对，周期缩短但自由 Fmax 下降 {p["free_fmax_reversals"]} 对，周期缩短但估计自由时钟下总耗时增加 {p["free_fmax_latency_reversals"]} 对。在参考已闭合且候选有测量的 {p["gain_cohort_n"]} 对上，物理门控前后部署比分别为 {num(p["before_gate_ratio"])} 和 {num(p["after_gate_ratio"])}。各对 LUT、FF、DSP、BRAM 和 WNS 证据见主 JSON 及明细归档。']
    if "signable_reference_pairs" in p:
        lines.append(f'计入所有参考已闭合的 {p["signable_reference_pairs"]} 个合法部署对，并将 {p["unmeasured_candidate_fallbacks"]} 个缺少候选签核的部署回退参考实现时，门控前后部署比分别为 {num(p["conservative_before_ratio"])} 和 {num(p["conservative_after_ratio"])}。新增 OOC 回执状态为 {p["route_status"]}。')
    if p.get("vendor_coverage"):
        lines+=["","| 厂商 | 合法部署 RTL 对 | 有物理测量 | 该厂商独有且已测 | 双方共有且已测 | Phase 3 两轮 routed | R1 新增 routed | 100 MHz 闭合 |","|---|---:|---:|---:|---:|---:|---:|---:|"]
        for vendor,v in p["vendor_coverage"].items():
            lines.append("| "+vendor+" | "+" | ".join(str(v[k]) for k in ("eligible_pairs","measured_pairs","exclusive_measured","shared_measured","phase3_routed","new_routed","closed_pairs"))+" |")
        lines+=["","共同产生的网表可同时计入两个厂商，布线预算按唯一程序与 RTL 对扣减。R1 仅从 Gemini 冻结胜者的新网表中选择，旗舰与 dev 最优优先，同优先级先扩大程序覆盖，再选周期改善较大的网表。在全部已测样本与 Phase 3 两轮布线样本两个口径上，先最小化两侧样本数差距的较大值。达到该目标后，只增测共有候选或仍缺少新增布线的 Gemini 模型、轨道与分组。"]
        lines.append(f'新增布线前，主矩阵 GPT 与 Gemini 各有 {p["vendor_coverage_before"]["gpt"]} 和 {p["vendor_coverage_before"]["gemini"]} 对物理测量。')
        lines.append(f'本轮新增布线覆盖 {len(p["r1_measured_strata"])} 个 Gemini 模型×轨道×分组组合，明细列在主 JSON 的 r1_measured_strata。')
        lines.append("各厂商在每条轨道先按三个种子的平均 dev 合法数排序，再按平均部署比排序。选出的模型及反馈为 "+
                     "、".join(f'{v["track"]} {v["model"]}（{v["feedback"]}）' for v in p["dev_selected_conditions"])+"。")
        lines.append(f'逐任务记录的新增 OOC 累计墙钟为 {p["known_route_wall_seconds"]:.1f} 秒，包括两个并发布线任务重叠的时段。')
        reversals=d["physical"]["reversal_details"]
        if reversals:
            examples=sorted(reversals,key=lambda v:(not v.get("closed_to_unclosed"),v["cycles"]/v["base"],v["id"]))
            lines+=["","以下按闭合变失签优先、周期改善比例由大到小选取最多六个配对实例，按轨道和分组展示。自由 Fmax 由布线后的建立裕量估计，单位为 MHz。",
                    "","| 轨道与分组 | 程序与候选 RTL | 参考 → 候选周期 | 参考 → 候选 WNS（ns） | 参考 → 候选自由 Fmax | 100 MHz 参考 → 候选 |",
                    "|---|---|---:|---:|---:|---|"]
            period=d["toolchain"]["period_ns"]
            for v in examples[:6]:
                ref,actual=v["reference_period_ns"],v["period_ns"]
                closure=" → ".join("闭合" if x else "失签" for x in (v["reference_closed"],v["closed"]))
                prefix,split,_=v["id"].split("_")
                track="L4-static" if prefix=="static" else "L4-dynamic"
                lines.append(f'| {track} {split} | {v["id"]} `{v["rtl_sha256"][:12]}` | {v["base"]} → {v["cycles"]} | '+
                             f'{period-ref:+.3f} → {period-actual:+.3f} | {1000/ref:.2f} → {1000/actual:.2f} | {closure} |')
    attempts=d["attempts"]
    if d["complete"]:
        lines+=["","## 厂商与搜索预算差异",""]
        for tr,sp in LAYERS:
            rows=[g for g in groups if g["track"]==tr and g["split"]==sp and g["feedback"]=="fixed_diagnostics"]
            best=min(rows,key=lambda g:(-g["valid_count"]["mean"],g["deployed_geomean_ratio"]["mean"]))
            b1,b4=best["convergence"][0],best["convergence"][-1]
            lines.append(f'- {tr} {sp} 按合法数和部署比排序为 {best["model"]} 领先或并列领先，部署比 {pm(best["deployed_geomean_ratio"])}。其 dev 前缀胜者 B=1 到 B=4 的合法数均值为 {num(b1["valid_count"]["mean"],2)} 到 {num(b4["valid_count"]["mean"],2)}，部署比为 {num(b1["ratio"]["mean"])} 到 {num(b4["ratio"]["mean"])}。')
        lines+=["","下表给出相同种子的配对部署比差值，方向均为列标题左侧减右侧。正值表示右侧周期比较低。",
                "", "| 轨道与分组 | Astra − Neon | Sol 6.2 − Hydrogen | Sol 5.6 − Carbon | Astra − Sol 6.2 | Neon − Hydrogen | Hydrogen − Carbon | Sol 6.2 − Sol 5.6 |",
                "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for tr,sp in LAYERS:
            lookup={(p["models"][0],p["models"][1]):p for p in d["comparisons"] if
                    p["track"]==tr and p["split"]==sp and p["feedback"]=="fixed_diagnostics"}
            models=list(MODELS)
            diffs=[pm(lookup[models[i],models[j]]["paired_seed_deltas"]["deployed_geomean_ratio"]) for
                   i,j in ((0,3),(1,4),(2,5),(0,1),(3,4),(4,5),(1,2))]
            lines.append("| "+tr+" "+sp+" | "+" | ".join(diffs)+" |")
        for tr in ("L2","L4-dynamic"):
            rows=[g for g in groups if g["track"]==tr and g["split"]=="eval"]
            q=Counter()
            for g in rows:
                if g["feedback"]=="active_query":
                    q.update(g["query_use"])
            pairs=sorted({g["model"] for g in rows})
            delta=[]
            for m in pairs:
                modes={g["feedback"]:g["deployed_geomean_ratio"]["mean"] for g in rows if g["model"]==m}
                delta.append(modes["active_query"]-modes["fixed_diagnostics"])
            lines.append(f'- {tr} 的主动查询共 {sum(q.values())} 次，各类型用量为 {dict(q)}。主动查询相对固定诊断的六模型部署比差值范围为 {num(min(delta))} 至 {num(max(delta))}，其中 {sum(x<0 for x in delta)} 款模型降低了部署比。')
        lines+=["","| 模型 | 正式提案数 | CLI 状态 | dev 程序级拒绝与超时 | 冻结策略在同程序上产生相同 RTL 的组合数 |",
                "|---|---:|---|---|---:|"]
        for model in MODELS:
            gs=[g for g in groups if g["model"]==model and g["split"]=="eval"]
            status,dev=Counter(),Counter()
            for g in gs:
                status.update(g["attempt_status"])
                dev.update(g["collapse"]["dev_status"])
            failures={k:v for k,v in dev.items() if k not in ("valid","passed")}
            lines.append(f'| {model} | {sum(len(g["seeds"])*4 for g in gs)} | {dict(status)} | {failures} | {sum(g["collapse"]["multiple_policy_hashes_same_rtl"] for g in gs)} |')
        pairs=d["physical"]["pairs"]
        matched=[p for p in pairs if p.get("reference_resources") and p.get("resources")]
        if matched:
            lines+=["","| 配对物理资源 | 参考均值 | 候选均值 |","|---|---:|---:|"]
            for f in ("lut","ff","dsp","bram_tile"):
                lines.append("| "+f+" | "+num(sum(p["reference_resources"][f] for p in matched)/len(matched),2)+
                             " | "+num(sum(p["resources"][f] for p in matched)/len(matched),2)+" |")
    lines+=["","## 异常、成本与复现","",
            f'含兼容性探针和冒烟的 CLI 尝试共 {attempts["total"]} 次，各状态为 {attempts["statuses"]}。多轮回执 {attempts["num_turns_gt_one"]} 次。累计 CLI 墙钟 {attempts["wall_seconds"]:.1f} 秒，包含并发重叠时段。已知总 Token {attempts["tokens"]["total_tokens"]["known_sum"]}，另有 {attempts["tokens"]["total_tokens"]["missing_attempts"]} 次未返回总量。静态双留出共用同一笔搜索成本，跨分组成本不可直接相加。',
            "", f'首轮最小可行排程冒烟时限为 360 秒。R1 三款 Gemini 均使用正式 L1 搜索 Prompt 做单步冒烟，时限为 180 秒。匿名检查曾把整数除法当成路径，原始拒绝与下游反馈均已归档。对 {len(d["protocol_recovery"])} 条受影响轨迹重算，从反馈发生变化处重新请求。请求内容相同时复用原回执。历史尝试计入总成本。',
            "", "在仓库根目录执行以下命令。归档脚本需要 matplotlib 和 jsonschema。", "", "```bash",
            "python3 -B experiments/hls_bench/run_bench.py audit-anonymization",
            "python3 -B experiments/hls_bench/run_phase3_matrix.py --stage all --jobs 4",
            "python -B experiments/hls_bench/phase3_release.py",
            "python -B experiments/hls_bench/phase3_release.py --verify-only", "```", "",
            f'逐种子报告、dev 前缀胜者、原始 CLI 输出、缓存决策及硬件日志见 [gzip 明细]({d["detail_archive"]["path"]})。SHA-256 为 `{d["detail_archive"]["sha256"]}`。']
    hw=d["hardware"]
    lines+=["","| 轨道 | 缓存决策 | 新编译 | 新仿真 | 额外编译尝试 |","|---|---:|---:|---:|---:|"]
    for tr in ("L2","L4-static","L4-dynamic"):
        lines.append("| "+tr+" | "+" | ".join(str(hw[tr][k]) for k in
                     ("decisions","fresh_compile_calls","fresh_sim_calls","repeated_compile_attempts"))+" |")
    reused=d["reuse"]
    lines+=["",f'R1 逐文件核对 {reused["gpt_formal_checkpoints"]} 个 GPT 正式检查点、{reused["L2_cache"]} 份原有 L2 决策缓存和 '
            f'{reused["dynamic"]} 份首轮 XSim 回执。新增 GPT 调用 {reused["new_gpt_calls"]} 次。按相同测试台及向量哈希另行匹配 '
            f'{reused["wp2b_xsim_indexed"]} 份 WP-2B XSim 回执。R1 新测相异程序和 RTL 组合 {reused["new_xsim_receipts"]} 个。']
    x=hw["xsim"]
    extra=hw["classical_L2_subset"]
    lines.append(f'\nL2 合计中，补测 Random 和 Evo 在模型矩阵冻结后新增 {extra.get("new_compile_calls",0)} 次编译和 {extra.get("new_sim_calls",0)} 次仿真。')
    lines+=["",f'新 XSim 网表 {x["fresh_netlists"]} 个，最终状态为 {x["statuses"]}。xelab 信号触发的干净重试 {x["clean_signal_retries"]} 次，关闭优化的重试 {x["unoptimized_retries"]} 次。L2 两批独立向量分别计数。历史回执复用、相同决策命中与新执行的逻辑成本逐条保留。']
    messages={"simultaneous_group_allocation_assertion":"多个组同时请求分配，互斥断言失败",
              "delta_iteration_limit":"达到 delta 迭代上限，XSim 提示可能存在零延迟振荡"}
    if x["failed_receipts"]:
        lines.append("")
    for failure in x["failed_receipts"]:
        observed="、".join(f"{m}（{s}）" for m,s in failure["model_splits"]) or "未关联到正式策略"
        cause=messages.get(failure["diagnostic"],failure["diagnostic"])
        lines.append(f'- {failure["id"]} 的网表 `{failure["rtl_sha256"][:12]}` 记录 {cause}。关联观测为 {observed}。')
    lines+=["","| 模型 | CLI 尝试 | 搜索与冒烟适配器重试 | 多轮回执 | 工具轮标记 | Codex 错误事件 | Gemini 留存日志 | 日志重试行 | 配置服务回退行 | 默认目录回退行 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for model in MODELS:
        row=attempts["client_diagnostics"].get(model,{})
        columns=("attempts","adapter_retries","multiple_turns","tool_turn_flags","cli_error_events",
                 "cli_log_files","cli_retry_lines","config_service_fallback_lines","profile_directory_fallback_lines")
        lines.append("| "+model+" | "+" | ".join(str(row.get(k,0)) for k in columns)+" |")
    for model,row in attempts["client_diagnostics"].items():
        if row.get("model_selection_errors"):
            lines+=["",f'{model} 遇到 {row["model_selection_errors"]} 次客户端模型选择拒绝。对应标准错误列出的可用模型缺少此次请求的精确 ID。该尝试登记为 provider_error，按原提案位置和模型计入分母。']
    lines+=["","日志行数以留存的客户端日志为分母，同一尝试可出现多行。配置服务回退和默认目录回退是 Gemini 客户端记录的内部事件。最早的兼容性探针只留存了标准输出和标准错误。客户端日志副本对账号和凭据字段脱敏，回执保留脱敏前的 SHA-256，发布证据另外计算副本哈希。含私有后端命名的原始诊断以 Base64 和原始哈希保存。"]
    warnings=Counter()
    for row in attempts["client_diagnostics"].values():
        warnings.update(row)
    lines.append(f'Codex 的错误事件中，实验功能提示 {warnings["experimental_feature_warnings"]} 条，代码执行宿主不可用提示 {warnings["code_mode_unavailable_warnings"]} 条，其他事件 {warnings["other_cli_error_events"]} 条。提案成功与否由对应回执单独判定。')
    ids=d["audit"]["session_ids"]
    lines.append(f'CLI 回执共取得 {ids["distinct_known"]} 个不同会话 ID，其中跨尝试重复的 ID 有 {ids["repeated_ids"]} 个，另有 {ids["unknown_attempts"]} 次缺少可核对的会话 ID。')
    if warnings["single_turn_diagnostic_flags"]:
        lines.append(f'另有 {warnings["single_turn_diagnostic_flags"]} 份 Codex 单轮回执带有工具轮标记。复查相应事件流只见推理、回答或客户端诊断项，原始标记保留在明细中。')
    lines+=["","每次新 OOC 的归档目录含实际 Tcl、Vivado 日志、布线报告和 RTL 输入清单。清单为每个文件记录原名与内容哈希，另存顶层和时钟端口。按哈希从 gzip 明细的 `ooc_sources` 取出文件即可还原该次输入。"]
    return "\n".join(ordered_tables(lines))+"\n"
