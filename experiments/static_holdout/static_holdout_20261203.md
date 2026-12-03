# 静态非 PolyBench 真盲测

正式集含 9 个完整整数程序。每个程序的 clang C99 -O0、-O1 和 ASan/UBSan 运行返回值及输出逐字一致，每个正式输出数组都含非零字。Light-HLS 五个部署设计逐一核对返回值和完整输出，Bambu 三个配置核对同源 C 返回值。

器件为 xc7z020clg484-1，时钟 100 MHz。所有数字均为四态 Icarus 的事务周期。非零率按原生输出字统计，含多个数组时取合计。

| 程序 | 非零字 / 输出字 | native | manual_joint | agent_joint | chain_frozen | chain_budget_only | default | fixed_priority | no_chaining |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| binary_search | 16 / 16 | 2862 | 2862 | 2862 | 2846 | 2846 | 1989 | 1989 | 7042 |
| threshold | 2238 / 3000 | 17254 | 15007 | 15007 | 12007 | 12007 | 12254 | 12254 | 29258 |
| image_resize | 900 / 900 | 6510 | 6510 | 6510 | 5610 | 5610 | 5580 | 5580 | 14044 |
| iterative_sqrt | 32 / 32 | 1280 | 1280 | 1280 | 1216 | 1216 | 1184 | 1184 | 2852 |
| video_filter | 2700 / 2700 | 14730 | 13920 | 13920 | 11220 | 11220 | 11940 | 11940 | 33214 |
| newton_raphson | 24 / 24 | 12168 | 12168 | 12168 | 9744 | 9744 | 7320 | 7320 | 31492 |
| vector_rescale | 1000 / 1000 | 7000 | 7000 | 7000 | 6000 | 6000 | 6000 | 6000 | 21004 |
| iterative_division | 32 / 32 | 768 | 768 | 768 | 736 | 736 | 3092 | 3092 | 10554 |
| factorial | 32 / 32 | 812 | 812 | 812 | 780 | 780 | 400 | 400 | 920 |

| 配置 | 周期几何平均比 | 胜 / 平 / 负 |
|---|---:|---:|
| native | 1.0000 | 0 / 9 / 0 |
| manual_joint | 0.9784 | 2 / 7 / 0 |
| agent_joint | 0.9784 | 2 / 7 / 0 |
| chain_frozen | 0.8656 | 9 / 0 / 0 |
| chain_budget_only | 0.8656 | 9 / 0 / 0 |
| default | 1.0000 | 0 / 9 / 0 |
| fixed_priority | 1.0000 | 0 / 9 / 0 |
| no_chaining | 2.9488 | 0 / 0 / 9 |

比值为配置周期除以本工具 native 或 default 的周期，小于 1 表示更快。两端分别使用各自的 RAM 和握手实现，表中跨工具的绝对周期不作为策略增益。

## 冻结策略与正确性

手写 / Agent 的循环权重分别为 [1,0,0,0,0] / [4,-5,2,0,-1]，普通块权重为 [1,0,0,0] / [4,8,1,-2]。直接复用旧脚本的 AST 特征提取、三次探测、正预测收益判定、静态块数门控。两个以上正收益标签才允许一次联合编译，并核对标签、trip count 及 II。手写与 Agent 可共享同标签探测。全程模型调用为零，选取设计只读取原有结构规则。

切链从实际部署的 agent_joint 配置出发，只归一化 IR 调试目录再比较 SHA-256。检查存储绑定完全一致，逐个 (opcode, operand_widths, bit_width) 与基准算子数比较，任一类超额即部署原 agent_joint。两个切链配置在正式集分别回退 0、0 次。各候选与回退设计的周期、RTL、IR 及原生/RTL 数组摘要见 JSON。

C 使用有界确定性整数输入，输出按行主序参与无符号 32 位 FNV 式校验累积。观测版在函数返回前取完整对象字节，另编未插桩源码核对返回值。Light-HLS 在 done 后逐地址读取每个输出 RAM，每一字与 C 比较，包括未写区域及零字。Bambu 的三项只改变指定开关，共用一套握手与返回值 testbench，并从每次新生成的内存初始化文件启动仿真。

## 来源与盲测隔离

以上游 Dynamatic 提交 `3206ef128e2a` 为源，逐文件与 WP-1A 的整数清单校验原始 C 和头文件 SHA-256。以 WP-1A 之前的静态提交 `d24f732fdef1` 为截点，核对其 157 项原始集合的程序名、源路径、文件摘要及结构家族，并核对旧静态策略的全部 27 个 Vericert 开发 / 留出 ID。正式源与这些记录零匹配。另遍历该截点可达的所有 Git 历史，按源文件 Git blob 及 C/C++/Python 中的函数名调用或定义检索，正式项均为零命中。

沿 WP-1A 的实现级家族归并，排除旧静态已出现的 FIR / IIR、稀疏矩阵向量乘及关联有限卷积；另排除模板计算。正式结构为奇偶双扫描、逐像素条件阈值与仿射变换、逐元素整数缩放、二分整数根、混合求根、重复减法整数除法和分组三连乘阶乘。旧 vecNormTrans 是浮点数据相关归约归一化，旧 fast_rsqrt 是浮点倒平方根。两者与逐元素整数缩放、二分整数平方根的依赖结构不同。Dynamatic 侧的 WP-1A 已使用过部分程序。盲测范围是有记录的 Light-HLS 策略开发与调试，仓库之外的私有使用史无法核验。

## 候选去向

- `fir` 在来源审查阶段排除。旧 Light-HLS 策略记录含 FIR。
- `iir` 在来源审查阶段排除。旧 Light-HLS 策略记录含 IIR。
- `spmv` 在来源审查阶段排除。旧静态来源存在 sparse_matvec_family。
- `stencil_2d` 在来源审查阶段排除。保守排除，与旧模板家族重叠。
- `insertion_sort`　light/native compile_failed Assertion `false && "The access target should be found.\n"' failed
- `polyn_mult`　八项配置均通过，有限卷积与旧 FIR 同家族，排除于正式统计。
- `gcd`　light/native compile_failed BACKEND_UNSUPPORTED_INSTRUCTION
- `complexdiv`　light/native compile_failed BACKEND_UNSUPPORTED_INSTRUCTION
- `kmp`　light/native output_check_failed Missing 32-bit RAM corresponding to matches, expected depth 1

预检失败者停止后续策略矩阵；每项实际尝试、门控、探测和已知故障均可在 JSON 与运行日志中复核。早期 clang-11 消毒器启动失败以及 Bambu 的 C90 编译失败保存在首次运行目录。

## 复现

从仓库根目录执行。默认在隔离目录创建新运行，生成本轮 JSON、报告及源清单。

```bash
python3 experiments/static_holdout/run_static_holdout.py
```

本次证据位于 `runs/wp1b_static_l2_20261203/static-q_61uwa9`。Bambu 的原始 RTL 头部含时间和路径，JSON 中的原始 SHA-256 标识本次产物。[机器可读结果](static_holdout_20261203.json) · [逐程序来源与输出清单](kernels/manifest.json)
