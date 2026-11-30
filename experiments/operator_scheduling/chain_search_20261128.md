# 固定资源预算的 Light-HLS 同拍运算链实验

在 Vericert 的 27 个完整程序上，放宽普通基本块的组合延时预算，并仅在超预算的输入分支切链，**使冻结 Agent 的整程序周期几何平均减少 1.19%**。19 个预留程序中有 7 个减少周期、12 个持平。与 Bambu 默认配置比较，Light-HLS 仍在 8/27 项上周期更少。同步到 Git 的实验前基线为 `37dd8b4687deb4f6cfb5d7d4fc4586fcf9beaeb0`。[基线提交](https://github.com/gjskywalker/Light-HLS/commit/37dd8b4687deb4f6cfb5d7d4fc4586fcf9beaeb0) · [Bambu 消融对照](bambu_attribution_20261125.md) · [逐项测量](chain_search_20261128.json)

## Agent 改了什么

Light-HLS 原先预留 30% 的时钟周期给布线和控制。遇到某条算术链超过余下的 7 ns 时，会同时给所有直接输入的生产者插入寄存器。新的实验接口让 Codex 在三个维度提出策略：用于组合链的周期比例、是否只切超预算输入、是否提前寄存高扇出算术结果。原有算子合法性检查和流水循环调度器继续生效。所有组均以相同的 10 ns 为布局布线目标。[调度实现](../../Light_HLS/Implementations/HI_OperationScheduling/HI_OperationScheduling.cc) · [候选生成与测量](chain_search.py)

沿用原来的 8 项开发集和 19 项预留集。使用 `gpt-6.1-sol`、medium 推理强度、`codex exec --ephemeral` 发起两次独立会话。第一次仅提供问题和约束，模型选了 **8.5 ns、只切超预算输入、不强制按扇出切链**。第二次收到第一次的八项开发测量，改为 9 ns，其余选择相同。两轮开发周期成绩相同，按预定的提交顺序冻结第一轮。开发集的候选选择指标是满足资源上限后各程序周期比的几何平均。物理验证在冻结后独立进行。[提示词、回复与冻结依据](chain_search_20261128.json)

对每个程序固定 LLVM IR、算子延时库、板卡、原 Agent 的普通块排序、所选循环、内存配置与端口数。按操作码、操作数位宽和结果位宽计数，候选绑定的任一类功能单元超过该程序原部署上限，就回用原调度。这个判定发生在部署选择时，只依赖编译报告。LUT、FF 和实际布线延时仍会随切链改变，单独报告。编译器的默认策略为 7 ns 和全输入切链，实验策略通过 `HI_EXPERIMENT_CHAIN_POLICY` 显式启用。

## 周期与消融

下表数字为相对于之前冻结的 Light-HLS Agent 部署的变化。每项均包含初始化、计算和校验。资源超限后回用原网表计为持平。

| 普通块策略 | 开发集，快／平／慢 | 开发集周期几何平均变化 | 预留集，快／平／慢 | 预留集周期几何平均变化 |
| --- | ---: | ---: | ---: | ---: |
| 原 7 ns、全输入切链 | 0／8／0 | 0% | 0／19／0 | 0% |
| 7 ns、只切超预算输入 | 0／8／0 | 0% | 0／18／1 | +0.26% |
| 8.5 ns、全输入切链 | 4／4／0 | −0.93% | 6／13／0 | −1.04% |
| **8.5 ns、只切超预算输入** | **4／4／0** | **−0.93%** | **7／12／0** | **−1.31%** |

在开发集上，单独放宽预算即可复现全部周期收益。在预留集上，**ADI 展现了两个选择的相互作用**。其原部署为 259,441 拍。只放宽预算可得到 233,521 拍，但需额外一个 32 位左移功能单元，因此不能部署。只改变切链位置得到 272,401 拍。两者结合后得到 **246,481 拍**，满足原资源上限，节省约 5.00%。SYR2K 则主要得益于预算变化，从 79,762 拍降到 69,562 拍，减少 12.79%。冻结策略在预留集的 6 个程序超过功能单元上限，均计入回用原部署的结果。[逐项周期、资源超额与输出哈希](chain_search_20261128.json)

## 布局布线

复用上一轮预先选定的 7 个程序、Vivado 2025.2、`xc7z020clg484-1` 和同一个 10 ns OOC 流程。对 5 份改变的候选 RTL 重新布局布线，另 2 份逐字节相同，按 SHA-256 复用已有物理结果。按实际部署，3 项布线后估算时间缩短、3 项持平、1 项增加。Light-HLS 在这 7 项中仍仅有 GEMM 快于 Bambu。表中时间为实测周期乘以 `10 ns − WNS`，每份网表一次布局布线。负 WNS 表示未达到 100 MHz。[布线测量脚本](chain_physical.py) · [逐项资源、时序与候选结果](chain_search_20261128.json)

| 程序 | 原 Light-HLS (µs) | 本次部署 (µs) | 本次部署 WNS (ns) | Bambu 默认 (µs) |
| --- | ---: | ---: | ---: | ---: |
| GEMM | 637.12 | 625.72 | +0.880 | 658.65 |
| BiCG | 336.69 | 336.69 | +0.599 | 129.62 |
| Jacobi-1D | 31.84 | 31.84 | +1.158 | 18.62 |
| FDTD-2D | 1,966.44 | 1,966.44 | −6.121 | 915.30 |
| SYR2K | 742.34 | **646.23** | +0.710 | 549.54 |
| TRMM | 331.52 | 333.12 | +0.841 | 231.38 |
| Cholesky | 3,448.79 | 3,431.93 | −2.234 | 3,000.53 |

SYR2K 的估算时间缩短 **12.95%**，同时 LUT 从 1,299 减到 1,232，FF 从 1,392 减到 1,305，DSP 和 BRAM18 均维持 6 个。TRMM 的周期持平，估算时间增加 0.48%；在固定 100 MHz 下两份网表均闭合，执行相同周期所需的时间相同。FDTD-2D 的候选因功能单元超额而未部署，其单独布线的 WNS 从 −6.121 ns 降至 −7.265 ns。

这轮模型是在预先定义的三个旋钮内搜索。只调延时预算就能解释开发集的全部周期收益；关于新切链规则的独立证据限于少数程序与预算之间的相互作用。反馈轮在开发集 8 项上生成的 RTL 与首轮逐字节一致。评估后续策略时，单独调整延时预算应继续作为基线。

## 验证口径

- 共评测 116 组程序与配置：默认对照 27、冻结候选 27、反馈候选开发集 8、两组单因素消融各 27。每组都实际执行 RTL 并检查 C 返回值。对改变的网表重新读出输出数组，对与归档逐字节一致的网表复用已验证的完整数组哈希。27 项默认对照的 RTL 和周期均复现冻结基线。[原始 C 数组及冻结网表](paper_final_arrays_20261125.json)
- 在 GEMM、2MM、3MM、Doitgen 上沿用原有的三组带符号非零输入测试。另对周期改善最大的 SYR2K 使用相同种子，在内核入口替换原本全零的 A 和 B，保留原始 C 矩阵。五个程序每组分别核对 500、384、352、960、900 个输出字，15 组均与原生 C 逐字一致。2MM 在资源检查后采用原部署。SYR2K 的追加验证发生在策略冻结之后。[非零输入测试方法](paper_final_arrays_stress.py) · [本次注入配置](chain_results.py)
- Gemver 的重复编译观察到两种前端 IR，区别涉及乘法与常数乘展开的先后次序。实验只接纳与冻结 IR 哈希匹配的编译，哈希归一化仅消去调试信息中的工作目录。默认组有一次因此重编，接纳前不查看周期或资源。原有流水后端回归测试也已通过。

## 复现

先执行 `cmake --build Light_HLS/Tests/Light_HLS_Top/build --target Light_HLS_Top -j 4`。下列命令在仓库根目录运行，使用已准备好的原冻结工作目录和器件库。模型调用具有随机性，精确回放本次两个候选时，可将结果 JSON 中 `model_calls` 下的 `first`、`feedback` 分别另存为新目录中的 `first-policy.json` 和 `feedback-policy.json`，跳过两次 `request`。

```bash
dir=experiments/operator_scheduling
run=runs/chain_search_repeat
python3 "$dir/chain_search.py" measure --run "$run" --label control
python3 "$dir/chain_search.py" request --run "$run" --label first
python3 "$dir/chain_search.py" measure --run "$run" --label first
python3 "$dir/chain_search.py" request --run "$run" --label feedback
python3 "$dir/chain_search.py" measure --run "$run" --label feedback
python3 "$dir/chain_search.py" freeze --run "$run"
for arm in control frozen; do
  python3 "$dir/chain_search.py" measure --run "$run" --label "$arm" --split holdout
done
for split in dev holdout; do
  for arm in budget cuts; do
    python3 "$dir/chain_search.py" measure --run "$run" --label "$arm" --split "$split"
  done
  python3 "$dir/chain_physical.py" --run "$run" --split "$split"
done
python3 "$dir/chain_results.py" stress --run "$run"
python3 "$dir/chain_results.py" collect --run "$run" --output "$run/results.json"
```
