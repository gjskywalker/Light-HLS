# SchedulingGYM · Phase 1

从单个 HLS 顶层函数生成带语义锚点的 CDFG、设备代价表和经过 Gate I 检查的超块。Stage I 支持评估 LLM 生成的超块策略。Phase 2 只提供 `schedule.schema.json` 与 `ir/schedule.py` 数据契约。

`SchedulingGYM/src/` 下的 `cli.py` 是命令行入口。`frontend/` 提取前端信息，`ir/` 定义数据契约，`hyperblock_opt/` 构建、优化并验证超块。`llm/` 封装无状态模型调用、提示词检查和策略沙箱，`stage1_eval/` 负责构造提示词、评分、选优与冻结迁移。评估已有 CDFG 时无需调用前端。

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

## 产物与边界

| 文件 | 内容与使用者 |
| --- | --- |
| `annotated_input_ir.ll` | 宿主保留的 LLVM 18 模块。顶层每条非调试指令有 `!sg.op`，每个块的终结指令另有 `!sg.bb`。原始调试记录保留，临时目录归一化。 |
| `cdfg.json` | CFG、直接支配关系、SSA 与存储依赖、循环树、存储分区、指令与频率。用 SHA-256 关联 LLVM 文件。 |
| `device.json` | 板卡、器件、时钟与算子代价。键为 `fu_type:bitwidth`，宽度 0 代表宽度无关。 |
| `hyperblock.json` | 源 CDFG 字节哈希、块实例、出口、谓词、操作、DAG、优化记录和 Gate I 报告。 |
| `schedule.schema.json` | 后续阶段的契约。差分约束定义为 `start(v) - start(u) <= rhs`，时刻从 0 开始，II 为正整数。绑定与约束审计表可省略。 |

三个 JSON 通过设计内稳定的匿名 ID 连接。按契约保留入口名 `top_function` 和源块标签 `orig_label`。操作数引用生产者、`arg_N` 或带类型的 `const:` 常量。私有报告、工作路径及已有调度决策不进入公共契约。修改 CDFG 的字节表示后需要重新生成超块。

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
export PYTHONPATH="$SG_QA_PATH"
python -m pytest -q
python -m ir.validation
python slides/qa.py
```

测试会真实调用本机前端和覆盖率工具。四份 Draft 2020-12 Schema 由类型定义生成，测试会检验生成结果和已提交文件的一致性。幻灯片需要 Beamer、TikZ、Latin Modern、Helvetica、PyMuPDF 和 Shapely。首次构建先初始化 Beamer 辅助文件，再执行两轮受检编译。QA 对文字框、填充及带线宽的矢量路径测距，导出 `runs/scheduling_gym/qa_slide_01.txt` 和 150 dpi 预览。
