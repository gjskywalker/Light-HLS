# SchedulingGYM · Phase 2B

从单个 HLS 顶层函数生成带语义锚点的 CDFG、设备代价表和经过 Gate I 检查的超块。Stage I 评估超块策略，Stage II 评估周期调度策略。Stage II 的 SDC+SAT 基线与沙箱策略共用宿主上的 `SDCSATSolver`，调度结果统一由 Gate II 独立回放。

`SchedulingGYM/src/` 下的 `cli.py` 是命令行入口。`frontend/` 提取前端信息，`ir/` 定义数据契约，`hyperblock_opt/` 构建并验证超块，`sdc_sched/` 实现调度与验证。`stage1_eval/` 和 `stage2_eval/` 分别定义提示词和评分规则，共用 `llm/` 中的无状态模型调用、隐私检查、策略沙箱、选优与冻结迁移流程。评估已有 JSON 时无需调用前端。

## 运行

在仓库根目录执行。当前工作站的 `env.sh` 复用已有的 Python 3.11 环境和测试依赖，不安装软件。其他环境可按 `pyproject.toml` 安装依赖并把 `SchedulingGYM/src` 加入 `PYTHONPATH`。若包不在仓库内，设置 `SG_ROOT` 指向仓库根目录。

```bash
source runs/scheduling_gym/env.sh
out=runs/scheduling_gym/demo_phase1_vericert
python -m cli phase1 \
  Light_HLS/App/2dloop2darray_ifinloop/2dloop2darray_ifinloop.c \
  --top f --board u250 --freq 100MHz \
  --driver SchedulingGYM/tests/fixtures/driver.c --output "$out"
python -m cli verify "$out/cdfg.json" "$out/hyperblock.json"

python -m cli phase1 SchedulingGYM/tests/fixtures/unroll.cpp \
  --top kernel --output runs/scheduling_gym/test_unroll_vericert
```

下例读取实际的完全分区与流水线请求，使用静态频率。独立的 `hyperblock` 命令只重建同目录的 `hyperblock.json`。

```bash
top=backend_array_partition_pipeline_complete
out=runs/scheduling_gym/demo_partition
python -m cli phase1 "Light_HLS/App/backend_array_partition/$top.cpp" \
  --top "$top" --board artix7_a12t --freq 100 --output "$out"
python -m cli hyperblock "$out/cdfg.json" --rounds 3 --max-inline-ops 50 --max-succs 2
# 或在断网沙箱中运行已冻结的 Stage I 策略，写出已盖 Gate I 章的 hyperblock.json：
python -m cli hyperblock "$out/cdfg.json" --policy runs/scheduling_gym/eval_stage1_unroll/best_policy.py --output "$out/ai.hyperblock.json"
```

命令输出结构化检查结果。Gate I 拒绝候选时返回码为 1。驱动只应来自可信输入，编译、执行与覆盖率转换各受 `--timeout` 限制，默认 30 秒。驱动和内核都通过 clang++ 编译，声明需使用相同的链接约定。示例驱动为访问 `A[-1]` 的内核预留一行，并把数组初始化为递推的不动点，避免有符号溢出。

## Stage II 调度与回放

在仓库根目录执行，`out` 指向上一步生成的目录。调度只读取三份 JSON。纯差分约束由 Python 求解，涉及析取、布尔蕴含或负权目标时需要 `/usr/bin/z3`。

```bash
source runs/scheduling_gym/env.sh
out=runs/scheduling_gym/demo_partition
python -m cli schedule "$out/cdfg.json" "$out/hyperblock.json" "$out/device.json" \
  --timeout 10 --output "$out/schedule.json"
python -m cli verify-schedule "$out/cdfg.json" "$out/hyperblock.json" \
  "$out/device.json" "$out/schedule.json"
```

- 省略 `--output` 时，调度写入 CDFG 同目录的 `schedule.json`。两个命令都输出 Gate II 报告，通过时返回 0，检查失败时返回 1。超时或输入不可调度会报告原因。
- 基线采用 [Dai、Liu 和 Zhang 的联合 SDC+SAT 模型](https://www.csl.cornell.edu/~zhiruz/pdfs/sds-fpga2018.pdf)。从依赖、组合路径和资源给出的下界开始，逐周期增加延迟上限。仅在发现容量冲突时加入分离子句，同一 II 下保留已学习的子句。完整循环体须位于以循环头为入口的同一超块。流水线先找可行的最小 II，再最小化超块延迟。动态 bank 访问占用该存储的全部 bank，互斥谓词允许共享端口或功能单元。
- 非空超块的延迟为 `max(s(op) + max(1, lat(op)))`。循环级 `LATENCY` 作用于循环头超块，函数级上下限按各超块延迟之和检查。动态执行时间单独按入口频率加权，流水线按启动间隔和迭代次数计入填充开销。未绑定的功能单元按类型与位宽统计并发峰值，已绑定部分按不同的 `fu_id` 计数，各超块估算值相加。
- 设备代价先查精确位宽再查宽度 0。无表项的控制和类型转换操作按零代价处理。计算操作缺少精确表项时选择同类中最小的更宽位宽，仍无代价则报错。
- `SDCSATSolver.solve` 接收 JSON 字典或 `Formulation`。整数变量非负，`__zero__` 固定为 0，`__L__` 表示超块延迟。每个 `sat_clauses` 条目内的原子取逻辑或。`reified` 将布尔变量映射到其蕴含的原子，`bool_clauses` 的每行是一个析取式，`!b` 表示否定。Gate II 将操作周期和延迟固定，检查所有辅助变量能否同时满足提交的约束。
- `sdc_sched.gate2.verify_and_measure` 忽略已保存的报告和指标，独立核对输入摘要与覆盖、依赖、时序、资源与端口、绑定以及约束，返回新报告和通过验证后重算的指标。

## Stage I 策略评估

在仓库根目录运行下例。真实调用需安装并登录对应的 `codex` 或 `agy` CLI。两种 CLI 都使用临时凭据副本和空工作目录，只有模型调用进程可联网。策略执行需要支持用户命名空间的 Linux、`bwrap` 和系统 `/usr/bin/python3`（3.10 或更高）。沙箱不可用时执行失败，不会在宿主上直接运行策略。

```bash
source runs/scheduling_gym/env.sh
python -m cli eval-stage1 \
  --dev runs/scheduling_gym/test_unroll_vericert/cdfg.json \
  --provider codex --model gpt-6.3-astra --effort medium \
  --budget 3 --feedback fixed_diagnostics --timeout 120 --sandbox-timeout 15 \
  --output runs/scheduling_gym/eval_stage1_unroll
```

- `--dev` 和可选的 `--eval` 各接受一个或多个 CDFG 路径。每轮发出一次独立请求。`fixed_diagnostics` 反馈上一份策略的逐核失败阶段、检查结果、错误和参考指标。`outcome_only` 只反馈开发集通过数和总数。迁移集在选优结束后才读取，不参与反馈。
- 每次模型回复包含 `policy` 和 `rationale`。策略实现 `def build_hyperblock(cdfg: dict) -> dict`，收到与提示词一致的匿名图。原函数名、块标签和工具备注已替换。策略须原样返回 `cdfg["design_id"]` 和 `cdfg["cdfg_sha256"]`，后者是原始文件字节的摘要。策略在独立断网沙箱内执行，只读挂载解释器、系统库和执行脚本。逐核依次检查执行、严格的 `Hyperblocks` 契约和独立重算的 Gate I。
- 按开发集 Gate I 通过数、通过样本的平均热度覆盖率、平均 DAG 深度比（越小越好）、剪枝与优化总数依次选优。完全并列时保留较早提案。覆盖率按原始基本块去重，分母为全部块的执行频率之和。深度按最长链上的操作数计算，跨超块取最大值。`Kernel.load` 对原始 CDFG 运行默认的 `hyperblock_opt.pipeline.build`，以通过 Gate I 的 Vericert 基线计算参考指标。`summary.json` 的顶层字段 `reference_baseline` 为 `"vericert_pldi24"`。参考深度为零时以 1 加候选深度计比值。结构指标不代表硬件延迟。
- `trajectory.json` 含完整提示词、模型回复、逐轮用量与逐核结果，`best_policy.py` 保存选中的原始策略，`hyperblocks/{dev,eval}/<design_id>.hyperblock.json` 自动落盘 `best_policy.py` 在开发集和迁移集上通过 Gate I 的超块产物（含真实 `gate1_report`，可直接作为 Stage II 输入），`summary.json` 汇总开发、迁移结果与产物清单。未报告的 token 分类为 `null`。没有任何开发核通过时命令返回 1。生成的 Python 仍属不可信输入，只应通过沙箱重放。
- `--provider agy --agy-schema` 启用该 CLI 的输出契约。离线测试可用 `--provider mock --mock-policy first.py second.py --budget 2`，或向 `stage1_eval.runner.evaluate_stage1` 传入 `mock` 回调或策略列表。

## Stage II 策略评估

在仓库根目录运行。先用上面的 `phase1` 示例生成当前版本的输入。以下离线示例用 `unroll.cpp` 开发策略，用分区流水线内核检查冻结迁移。示例策略故意先试过紧的延迟上限，检查不可满足核后再加入析取约束并重试。它采用保守的串行顺序，适合检查流程。

```bash
source runs/scheduling_gym/env.sh
dev=runs/scheduling_gym/test_unroll_vericert
held=runs/scheduling_gym/demo_partition
result=runs/scheduling_gym/eval_stage2_offline
python -m cli eval-stage2 --dev "$dev" \
  --eval "$held/cdfg.json:$held/hyperblock.json:$held/device.json" \
  --provider mock --budget 1 --mock-policy SchedulingGYM/tests/fixtures/schedule_policy.py \
  --sandbox-timeout 20 --max-solver-calls 200 --solver-timeout 5 --output "$result"

python -m cli schedule "$held/cdfg.json" "$held/hyperblock.json" "$held/device.json" \
  --policy "$result/best_policy.py" --output "$result/replay.schedule.json"
python -m cli verify-schedule "$held/cdfg.json" "$held/hyperblock.json" \
  "$held/device.json" "$result/replay.schedule.json"
```

使用模型进行多轮开发时可执行以下命令。也可用 `--provider agy --agy-schema`，或通过 `stage2_eval.runner.evaluate_stage2` 传入 `mock` 回调或每轮一份的策略列表。

```bash
python -m cli eval-stage2 --dev "$dev" --eval "$held" \
  --provider codex --effort medium --budget 3 --feedback fixed_diagnostics \
  --timeout 120 --output runs/scheduling_gym/eval_stage2
```

- `--dev` 必填，`--eval` 可省略。两者都接受多个目录或按 `cdfg:hyperblock:device` 顺序拼接的文件路径。目录内使用 `cdfg.json`、`hyperblock.json`、`device.json`。显式三元组可直接引用 Stage I 导出的超块。加载时按原文件字节检查三份契约并重跑 Gate I。
- 每轮模型返回 `policy` 和 `rationale`。策略实现 `def build_schedule(hyperblock: dict, device: dict, cdfg: dict, solver) -> dict`，返回完整的 `Schedule`。输入已匿名化，直接复制 `cdfg["design_id"]`、`cdfg["cdfg_sha256"]`、`hyperblock["hyperblock_sha256"]` 和 `device["device_sha256"]`。重新序列化匿名视图会改变摘要。
- 沙箱沿用 Stage I 的 AST 白名单、独立命名空间、空环境和 `RLIMIT_NPROC=0`。策略只能通过逐行 JSON RPC 调用 `solver.solve(formulation, timeout_s=None)`。宿主执行求解，沙箱无法导入 `sdc_sched`、直接运行 Z3 或访问宿主数据与网络。不要直接执行生成的策略文件。
- `eval-stage2` 的 `--timeout` 限制单次模型调用，默认 120 秒。`schedule --policy` 和 `eval-stage2` 对每次策略执行默认限制 20 秒总墙钟时间、200 次求解请求和每次求解 5 秒，分别由 `--sandbox-timeout`、`--max-solver-calls`、`--solver-timeout` 调整。策略可指定更小的 `timeout_s`。总时限包含通信和求解。超限请求也计入 `solver_calls`。不带 `--policy` 的 `schedule` 保留基线的 `--timeout`，默认 10 秒。

### 求解与验证

`formulation` 是字典。`variables` 声明非负整数变量，`hard_constraints` 中每条不等式都要成立，`sat_clauses` 中每个子句至少一个原子成立。下例让两个操作错开一个周期，并最小化开始周期之和。

```python
result = solver.solve({
    "variables": ["u", "v"],
    "hard_constraints": [],
    "sat_clauses": [{"name": "port", "kind": "port", "atoms": [
        {"u": "u", "v": "v", "rhs": -1},
        {"u": "v", "v": "u", "rhs": -1},
    ]}],
    "objective": {"u": 1, "v": 1},
    "upper_bounds": {"u": 2, "v": 2},
})
```

返回字典包含 `status`、`values`、`objective_value`、`unsat_core` 和 `error`。仅在 `sat` 时读取解。遇到 `unsat` 时可按冲突约束名调整延迟或 II，另有 `timeout`、`error` 两种状态。三个可同时执行的操作竞争两个端口时，把六个有向分离原子放入同一个 OR 子句。模调度冲突的周期差为 `k` 时，正反两个方向的右端分别取 `k - 1` 和 `-k - 1`，再求解并检查新的冲突。

每个超块把最终的硬约束写入 `sdc_constraints`，同时记录 `sat_clauses`、`objective` 和可选绑定。宿主先严格校验 `Schedule`，再用 Gate II 核对六项规则。只有通过的调度会写入输出文件，其中 `gate2_report` 和 `summary_metrics` 均由宿主重算。执行或契约失败时，`schedule --policy` 返回错误阶段和原因，退出码为 1。

### 选优与冻结迁移

- `fixed_diagnostics` 反馈上一轮的逐核失败阶段、Gate II 报告、指标、参考结果与求解调用数。`outcome_only` 仅反馈通过数与总数。仅在开发集选优结束后才加载迁移集，冻结策略对每个迁移核执行一次。
- 参考基线为 `sdc_sat_fpga18_legup_wbm`（Dai et al. FPGA '18 `SDC+SAT` + Modulo 调度，接保延迟错峰平滑与 LegUp 时序/MUX 成本感知的加权二分图匹配绑定 `WeightedBipartiteMatching`）。共享 `fu_id` 须满足相同 `(fu_type, bitwidth)`，并按每输入口不同源个数计入输入 MUX LUT（`(m - 1) * ceil(bitwidth / 2)`）。每核记录 `expected_total_cycles`、`loop_ii` 和 LUT、FF、DSP 估计。先选 Gate II 通过数最多的策略，再依次最小化通过样本的平均周期比和平均硬件成本。周期比为候选预期总周期除以参考值，硬件成本为 `estimated_lut + 10 * estimated_dsp`。没有可用参考值或参考周期为零时，周期比记为 `null` 且不参与均值。完全并列保留较早提案。
- `trajectory.json` 保存逐轮提示词、模型回复、用量和逐核结果。`best_policy.py` 保存选中策略的原始源码。`summary.json` 的 `schedules.dev` 和 `schedules.eval` 列出通过验证的 `schedules/{dev,eval}/<design_id>.schedule.json` 相对路径。开发集没有通过样本时命令返回 1。
- 固定 Stage II 基线可用实际调度周期复核 Stage I 的结构评分。固定 Vericert 超块可单独比较 Stage II 策略。联合迁移时先冻结两个策略，依次运行 `hyperblock --policy` 和 `schedule --policy`。

## 产物与边界

| 文件 | 内容与使用者 |
| --- | --- |
| `annotated_input_ir.ll` | 宿主保留的 LLVM 18 模块。顶层每条非调试指令有 `!sg.op`，每个块的终结指令另有 `!sg.bb`。原始调试记录保留，临时目录归一化。 |
| `cdfg.json` | CFG、直接支配关系、SSA 与存储依赖、循环树、存储分区、指令与频率。用 SHA-256 关联 LLVM 文件。 |
| `device.json` | 板卡、器件、时钟与算子代价。键为 `fu_type:bitwidth`，宽度 0 代表宽度无关。 |
| `hyperblock.json` | 源 CDFG 字节哈希、块实例、出口、谓词、操作、DAG、优化记录和 Gate I 报告。 |
| `schedule.json` | 三份输入的 SHA-256、各超块的周期和约束、可选绑定、循环 II、估算指标和 Gate II 报告。差分约束统一为 `s(u) - s(v) <= rhs`，周期从 0 开始，II 为正整数。 |

四份 JSON 通过设计内稳定的匿名 ID 和文件摘要连接。按契约保留入口名 `top_function` 和源块标签 `orig_label`。操作数引用生产者、`arg_N` 或带类型的 `const:` 常量。私有报告、工作路径及宿主已有调度决策不进入公共契约。修改 CDFG 的字节表示后需要重新生成超块和调度。

## 前端

- `frontend/light_hls_bridge.py` 在独立临时目录调用预编译的 `Light_HLS/Tests/Light_HLS_Top/build/Light_HLS_Top`，设置 `HI_HLS_LIB_PATH` 并使用 `--synthesis disable`。只读取其 LLVM、有效配置、指令和存储元数据。
- `frontend/extract.cpp` 是 LLVM 原生读取适配器。首次执行经 g++ 和 `/usr/local/bin/llvm-config` 编译，缓存到 `runs/scheduling_gym/cache`。IRReader 解析 SSA，DominatorTree、LoopInfo 与 ScalarEvolution 给出支配树、自然循环及可证明的迭代次数。当前支持可规约控制流及 `br`、`ret` 终结指令。对不支持的终结指令显式报错。
- 前端执行 `loop_unroll` 和 `array_partition`，与接口信息一起写入 `pragmas.applied`。流水线目标、延迟与资源限制放在 `pragmas.constraints`。循环优先按报告中的头块匹配，缺失时使用标签序号。完全消失的展开循环可没有残余循环 ID。
- 沿指针转换、地址运算与 PHI 做基址集合的不动点传播，并结合基本块级指令对齐与 LLVM 18 `ScalarEvolution` 仿射偏移精确解析多 bank 分区（`complete` / `cyclic` / `block`）的 `bank_id`。把不同硬件存储对象或确定不同的 bank 视为独立；动态 bank 保留 `bank_id=null`。对循环内同存储访存使用 LLVM 18 `ScalarEvolution` 仿射距离方程精确判定无冲突或精确迭代距离 `distance=d`（兼容一维与嵌套二维循环），仅对非线性/间接寻址保守回退到 `distance=1, may_alias=true`。
- 提供驱动时用 LLVM 18 的 clang++、llvm-profdata 和 llvm-cov 收集真实计数，按调试行、区域和循环回边投影。反转分支优先使用后继区域计数。多条语句共用一行、变换后缺少调试位置时投影可能近似。驱动失败会报错。无驱动或 `--skip-profile` 使用循环次数乘积，未知次数取 8，普通分支等概率。
- 设备库按板卡选择离目标周期最近的一行。RAM 读取的负延迟标志归一为 1 周期。默认按每存储 1 读 1 写建模，MUX 每增加一路输入估算 0.10 ns。这个线性系数是可替换的估计值。

## 超块和 Gate I

默认基线对齐 [Herklotz & Wickerson, PLDI 2024](https://johnwickerson.github.io/papers/vericert_pldi24.pdf) 的 Vericert，源码固定为 [ymherklotz/vericert 的 8df09a18](https://github.com/ymherklotz/vericert/tree/8df09a182cc3ae3859d5bd6ab881b1066d38fabe)。可在仓库的 `runs/scheduling_gym/vericert_ref/` 核对下列行号。`phase1` 与 `hyperblock` 共用 `--rounds 3 --max-inline-ops 50 --max-succs 2`。设为零轮时仍执行条件消除和可达性清理。频率只参与评估，不影响基线选块。

### 从 CDFG 形成超块

`Compiler.v:255–269` 的顺序为 **CondElim → 3 × IfConversion → DeadBlocks → GiblePargen**。`hyperblock_opt/vericert.py` 实现前三步，`lowering.py` 和 `dependencies.py` 生成可验证的实例和依赖图。Phase 1 到此为止，不生成周期调度。

1. **CondElim**（`CondElim.v:31–40`）把每条条件分支降为一条谓词定义和两条极性相反的 goto。分支指令 ID 唯一标识谓词定义，PHG 表达式引用实际到达的条件值。无条件 goto 和 ret 各计一条。
2. **IfConversion**（`IfConversion.v:186–193,219–255`）每轮冻结代码，按主块编号枚举至多有两个不同外部目标的主块及其后继。用前端自然循环的 `header_bb` 对应 Bourdoncle 循环头。循环头可以作为主块，不能作为内联目标。带 `has_call` 或 `has_unresolved_mem` 的可达块独立保留，不复制、不并入其他块，也不吸收后继。
3. **内联条件**（`IfConversion.v:53–85,101–134`）要求后继在条件消除和此前内联后的指令数不超过 50。主块和后继定义的谓词集合不得相交，两者的外部 goto 目标集合也不得相交。长度按替换后的指令流计，包含谓词定义、每个出口和每份展开副本。上限只约束被内联的后继。若后继会重定义入口守卫使用的谓词，保留原出口。内联将入口守卫与后继谓词相与，原后继仍留在代码表中。
4. **DeadBlocks**（`DeadBlocks.v:32–81`）从 `entry_bb` 沿改写后的外部 goto 遍历。每个存活块生成一个 `hb_N`。只有一个实例且没有侧入口的块可沿用原 ID。仍有外部来路或存在多份副本时，用 `tail_duplications` 记录新块和完整操作映射，包含已转换的 br。基线的 `scores`、`loop_peelings`、`peeled_clones` 和三类优化日志均为空。
5. **依赖与剪枝**（`Schedule.ml:481–488,560–577,654–681,710–735`）按操作实例构建 SSA、控制和存储依赖。入口 PHI 读取上次执行或区域外传入的值，跨迭代依赖保留在 CDFG。上游的谓词过滤可作用于多种依赖。本契约只允许剪掉有 PHG 互斥证明的 `MEM_WAW`、`REG_WAW`。不同前驱写同一 PHI 的值视作逻辑寄存器写冲突。

### 菱形分支与上游实现的差异

`IfConversion.v:127–134,247–248` 从 `orig_c` 读取主块和后继，再用 `PTree.set` 写回累积表。同一主块若有多次成功替换，后一次会覆盖前一次。为使 CDFG 保留两条路径，这里按轮初快照判定目标冲突，在当前主块上依次应用成功的替换，并检查新引入的谓词定义没有重复。此处是有意的 CDFG 适配，不能视为逐指令复现或 Coq 等价性证明。

以 `A → {B, C} → D` 为例，第一轮两次判定都比较 `{B, C}` 和 `{D}`。若改用第一次替换后的目标集合，第二次会因共有 `D` 而被拒绝。同时，B、C 各自对 D 的内联不会提前传入 A。第二轮可以把 A 的两个出口接到同一个 D 快照，汇合守卫取两路条件的或，PHI 保留各前驱对应的值。第三轮再检查剩余出口，仍须满足所有限制。在 `2dloop2darray_ifinloop` 中，LLVM 已把两次源码赋值汇为一个 PHI 和一次存储，`bb_4` 超块剪掉的是两支计算之间的 `REG_WAW`。

### 通用契约与独立验证

- `hyperblock.json` 同时承载基线和 Stage I 策略。AI 策略仍可提交循环剥离、节点拆分、指令提升（Type 1、Type 2、Rename）和指令合并，须提供对应的来源、操作映射与安全证据。经典超块变换可参考 [Mahlke et al., MICRO 1992](https://web.eecs.umich.edu/~mahlke/papers/1992/mahlke_micro92.pdf)。
- 内部路由只指向选中的非入口实例，并严格无环。原始非入口块的所有 CFG 前驱必须在区域内。外部路由可以指向区域外原块，也可以沿真实循环回边从循环尾块（latch）返回原始入口，表示下一次执行。在选中原块构成的源图中，也只排除已标为外部出口的入口回边，再检查无环性。作为入口的原始循环头无需剥离记录，内部或复制的循环头必须有合法记录，访问次数和剩余循环出口须符合 `peel_count`。
- Gate I 忽略保存的通过标志，独立核对摘要、入口、环、克隆、谓词、变换与依赖证明。它用有序二元决策图检查路径条件，沿源边重算到达值、PHI、存储次序和出口。验证范围限于提交区域相对于 CDFG 的语义，不覆盖任意 C 程序、RTL 或时序等价性。

## 测试、契约与幻灯片

```bash
source runs/scheduling_gym/env.sh
cd SchedulingGYM
export PYTHONPATH="$PWD/src:$SG_QA_PATH"
python -m pytest -q -W error
ruff check
python -m ir.validation
python slides/qa.py
```

测试会真实调用本机前端、覆盖率工具、`bwrap` 和 Z3。四份 Draft 2020-12 Schema 由类型定义生成，测试会检验生成结果和已提交文件的一致性。幻灯片需要 Beamer、TikZ、Latin Modern、Helvetica、PyMuPDF 和 Shapely。构建先刷新 Beamer 辅助文件，再执行两轮受检编译。QA 逐页检查文字框、填充、带线宽的矢量路径和禁用名称，导出 `runs/scheduling_gym/qa_slides.txt` 与 `runs/scheduling_gym/previews/slide-{1,2}.png` 两张 150 dpi 预览。
