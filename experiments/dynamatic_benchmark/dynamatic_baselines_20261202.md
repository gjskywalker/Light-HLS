# Dynamatic 整数基准与 Vivado OOC 物理对照

## R1 审核改进清单落实摘要

- **LSQ 与缓冲复核**。同一驱动、输入和原始 RTL 下，XSim 的 `insertion_sort/M`、`threshold/M`、`if_loop_1/P` 分别在 1,671、6,170、101 拍完成并逐字通过。`covariance/M` 复现重复结束握手，`jacobi_1d_imper/M`、`gemver/M`、`kernel_2mm/M` 在原生仿真中也出现重复握手。六个受影响程序重跑 24 项，9 项逐字通过，5 项触发协议检查，10 项在缓冲放置阶段达到时限。
- **整数面板**。递归审阅 147 个上游 C 文件。37 个新增候选各尝试四套配置，33 个新增候选通过资格门槛，其中 8 个纳入正式集。正式集共 **22 个，dev / holdout 为 11 / 11**。两侧分别有 8、8 个程序在通过的策略间出现周期或 RTL 差异。冒烟程序 `fir` 和 `bicg` 均归 dev。
- **物理对照**。新增 **12 次独立布线**，共 23 次，其中 16 次通过 100 MHz。同程序独立布线配对由 6 增至 19 对。四配置覆盖新增了 `if_loop_1`、`fir`、`iir`、`binary_search` 的对照，以及含 LSQ 的 `insertion_sort` 和提前退出循环 `loop_path`。

M、P、L、C 依次代表 `on_merges_auto`、`fpga20_auto`、`fpl22_auto`、`on_merges_mc`。所有周期从函数 start 接收到最后一个必需输出握手计数。下文以每个 kernel 自带 main 的一笔事务为测量单位。 [完整测量与历史记录](dynamatic_baselines_20261202.json)

## 原生混合语言仲裁

直接从已审核记录复制 testbench，复用它引用的原生十六进制文件。核验输入、期望输出与原始 HDL 清单的 SHA-256。以 xvhdl --2008 先读 LSQ core 和 wrapper，xvlog 读原始 Verilog 及 SystemVerilog 驱动，再由 xelab、xsim 运行。时钟 10 ns，复位释放后所有输入各握手一次，输出持续 ready，外部 RAM 为单周期同步读、同址写转发。完成需同时满足端口协议、只读数组保持性和全量逐字比较。任何重复握手均在采集最终快照前终止。

| 程序 / 配置 | 原 Icarus 路径 | 原生 XSim | 完整核对字数 | start 拍 | 最早两次重复握手拍 | 证据 |
|---|---|---|---:|---:|---|---|
| jacobi_1d_imper / M | 拍数上限 | Duplicate B_end | — | 1 | 2642、2643 | [原日志](../../runs/dynamatic_benchmark_20261202/jacobi_1d_imper/on_merges_auto-dbmvnmp7/sim-hiex81s_/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/jacobi_1d_imper/on_merges_auto-dbmvnmp7/xsim-vcerrucb/4-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/jacobi_1d_imper/on_merges_auto-dbmvnmp7/xsim-vcerrucb/handshake.vcd) |
| jacobi_1d_imper / C | 1760 | 1760 | 200 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/jacobi_1d_imper/on_merges_mc-rroeqc_2/sim-uw_uq3_z/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/jacobi_1d_imper/on_merges_mc-rroeqc_2/xsim-fw5r0xlk/3-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/jacobi_1d_imper/on_merges_mc-rroeqc_2/xsim-fw5r0xlk/handshake.vcd) |
| insertion_sort / M | 拍数上限 | 1671 | 30 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_auto-bk7orucd/sim-1wuigpzw/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_auto-bk7orucd/xsim-vzkicmmt/4-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_auto-bk7orucd/xsim-vzkicmmt/handshake.vcd) |
| insertion_sort / C | 721 | 721 | 30 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_mc-j1tqc_sc/sim-xz6b51_l/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_mc-j1tqc_sc/xsim-l9iybpsa/3-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_mc-j1tqc_sc/xsim-l9iybpsa/handshake.vcd) |
| covariance / M | mean_end 重复 | Duplicate mean_end | — | 1 | 131040、131041 | [原日志](../../runs/dynamatic_benchmark_20261202/covariance/on_merges_auto-mqmaezef/sim-3n_3jb2_/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/covariance/on_merges_auto-mqmaezef/xsim-wknmtpl5/4-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/covariance/on_merges_auto-mqmaezef/xsim-wknmtpl5/handshake.vcd) |
| covariance / C | 101315 | 101315 | 1830 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/covariance/on_merges_mc-qtybqluf/sim-yh94qca_/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/covariance/on_merges_mc-qtybqluf/xsim-9w87zrqo/3-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/covariance/on_merges_mc-qtybqluf/xsim-9w87zrqo/handshake.vcd) |
| if_loop_1 / M | 201 | 201 | 101 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/if_loop_1/on_merges_auto-pj5joskb/sim-44wjpphf/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/if_loop_1/on_merges_auto-pj5joskb/xsim-gvv6zgw_/3-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/if_loop_1/on_merges_auto-pj5joskb/xsim-gvv6zgw_/handshake.vcd) |
| if_loop_1 / P | 拍数上限 | 101 | 101 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpga20_auto-0gil7brp/sim-2njjlnz8/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpga20_auto-0gil7brp/xsim-agr91wy2/3-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpga20_auto-0gil7brp/xsim-agr91wy2/handshake.vcd) |
| if_loop_1 / L | 99 | 99 | 101 | 2 | — | [原日志](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpl22_auto-eg4eeaij/sim-7zdpfnh7/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpl22_auto-eg4eeaij/xsim-8fwbqtf9/3-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpl22_auto-eg4eeaij/xsim-8fwbqtf9/handshake.vcd) |
| atax / M | 3028 | 3028 | 460 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/atax/on_merges_auto-xi6omfva/sim-lssksc3_/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/atax/on_merges_auto-xi6omfva/xsim-ruttxu3r/4-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/atax/on_merges_auto-xi6omfva/xsim-ruttxu3r/handshake.vcd) |
| bicg / M | 5405 | 5405 | 1021 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/bicg/on_merges_auto-g8_z8eqt/sim-mbnhwlsn/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/bicg/on_merges_auto-g8_z8eqt/xsim-asuiv1vq/4-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/bicg/on_merges_auto-g8_z8eqt/xsim-asuiv1vq/handshake.vcd) |
| bicg / P | 909 | 909 | 1021 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/bicg/fpga20_auto-nv5wvr1a/sim-o2qd1swv/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/bicg/fpga20_auto-nv5wvr1a/xsim-n5r5dv7z/4-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/bicg/fpga20_auto-nv5wvr1a/xsim-n5r5dv7z/handshake.vcd) |
| gemver / M | 拍数上限 | Duplicate x_end | — | 1 | 23512、23513 | [原日志](../../runs/dynamatic_benchmark_20261202/gemver/on_merges_auto-6tun06da/sim-m3s8dxn4/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/gemver/on_merges_auto-6tun06da/xsim-7atzfwfc/4-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/gemver/on_merges_auto-6tun06da/xsim-7atzfwfc/handshake.vcd) |
| kernel_2mm / M | 拍数上限 | Duplicate tmp_end | — | 1 | 17999、18000 | [原日志](../../runs/dynamatic_benchmark_20261202/kernel_2mm/on_merges_auto-kbutdouv/sim-c1eq12li/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/kernel_2mm/on_merges_auto-kbutdouv/xsim-sljjpc5_/4-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/kernel_2mm/on_merges_auto-kbutdouv/xsim-sljjpc5_/handshake.vcd) |
| threshold / M | 拍数上限 | 6170 | 3000 | 1 | — | [原日志](../../runs/dynamatic_benchmark_20261202/threshold/on_merges_auto-wezpbqaj/sim-somfvywx/vvp.log) · [XSim](../../runs/dynamatic_benchmark_20261202/threshold/on_merges_auto-wezpbqaj/xsim-2j288s2a/4-xsim.log) · [VCD](../../runs/dynamatic_benchmark_20261202/threshold/on_merges_auto-wezpbqaj/xsim-2j288s2a/handshake.vcd) |

### 早期停滞与重复 memEnd 的区分

对六个 M 设计增加第三条路径，把原 Icarus 使用的同一批 GHDL 转换产物送入 XSim。其中 6/6 项的终止行为与原生 VHDL 路径一致。各项日志保存在 JSON 的 cross_simulation.lowered。进一步在 Icarus 作单因素诊断，保留原 testbench、输入和转换结果，只在诊断副本中把 `merge_notehb_dataless.v` 的组合进程由 `always @(*)` 改为启动时也求值的 `always_comb`。这项改动只用于定位仿真初始化差异。正式仿真和 OOC 都读取原始 HDL。

| 程序 / 配置 | 原 Icarus 的沿前信号 | 同拍原生 XSim | 组合进程改动后的 Icarus | 证据 |
|---|---|---|---|---|
| if_loop_1 / P | 第 1 拍 control_merge1_outs_valid=x | 0 | 101 拍，逐字通过 | [Icarus VCD](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpga20_auto-0gil7brp/icarus-wave-56cxigfy/handshake.vcd) · [单因素回放](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpga20_auto-0gil7brp/icarus-startup-7hqj58f1/vvp.log) |
| insertion_sort / M | 第 4 拍 A_loadEn=x | 1 | 1671 拍，逐字通过 | [Icarus VCD](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_auto-bk7orucd/icarus-wave-q654akn1/handshake.vcd) · [单因素回放](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_auto-bk7orucd/icarus-startup-mcfzlckw/vvp.log) |
| jacobi_1d_imper / M | 第 2 拍 lazy_fork1_outs_0_valid=x | 0 | Duplicate B_end | [Icarus VCD](../../runs/dynamatic_benchmark_20261202/jacobi_1d_imper/on_merges_auto-dbmvnmp7/icarus-wave-9m7v9aum/handshake.vcd) · [单因素回放](../../runs/dynamatic_benchmark_20261202/jacobi_1d_imper/on_merges_auto-dbmvnmp7/icarus-startup-56snbqyn/vvp.log) |

原 `if_loop_1/P` 共读 100 次，第 100 拍后端口停止活动。其控制合并器在第一拍已输出未知的 valid，第 101 拍 Icarus 的 out0_valid 为 0，原生 XSim 为 1。单因素回放同时恢复了返回值和所有数组。因此本输入上的 500,000 拍超时不能归因为激进缓冲产生了硬件死锁。

原生 LSQ 的另一项故障有直接 RTL 证据。队列清空、收到 ctrlEnd 且当拍没有新组分配时，`TEMP_GEN_MEM` 触发 `memEndValid <= TEMP_GEN_MEM or memEndValid`。在这些 core 中只有复位清除此位。当某个内存先结束、其他必需通道仍未完成时，持续为高的 ready 会在相邻上升沿接受两个结束 token。下表按 VCD 上升沿之前的稳定值统计有效握手，读写次数截至 testbench 报错。

| M 配置 | 重复端口与拍号 | 对应 LSQ 启动拍 / 结束拍 | 各内存 loadEn / storeEn 次数 | 出错时未完成的端口 | 原始驱动 |
|---|---|---|---|---|---|
| jacobi_1d_imper | B_end，2642、2643 | lsq2，1 / 2642、2643 | A 882 / 294，B 294 / 294 | A_end | [core](../../runs/dynamatic_benchmark_20261202/jacobi_1d_imper/on_merges_auto-dbmvnmp7/build/hdl/handshake_lsq_lsq2_core.vhd) 第 6043 行 |
| covariance | mean_end，131040、131041 | lsq3，1 / 131040、131041 | data 29700 / 900，symmat 0 / 928，mean 900 / 30 | symmat_end | [core](../../runs/dynamatic_benchmark_20261202/covariance/on_merges_auto-mqmaezef/build/hdl/handshake_lsq_lsq3_core.vhd) 第 6043 行 |
| gemver | x_end，23512、23513 | lsq2，1 / 23512、23513 | u1 900 / 0，v1 900 / 0，u2 900 / 0，v2 900 / 0，y 900 / 0，z 30 / 0，a 2700 / 900，w 30 / 29，x 960 / 60 | w_end | [core](../../runs/dynamatic_benchmark_20261202/gemver/on_merges_auto-6tun06da/build/hdl/handshake_lsq_lsq2_core.vhd) 第 8411 行 |
| kernel_2mm | tmp_end，17999、18000 | lsq3，1 / 17999、18000 | tmp 1000 / 1100，A 1000 / 0，B 1000 / 0，C 1000 / 0，D 100 / 1099 | D_end | [core](../../runs/dynamatic_benchmark_20261202/kernel_2mm/on_merges_auto-kbutdouv/build/hdl/handshake_lsq_lsq3_core.vhd) 第 6978 行 |

上述结果限定于单次原生事务。某些 LSQ 在最后一个待收端口上置位时，监视器会在首次握手后结束，这类通过项验证了本次事务的输出和周期，多事务连续启动能力仍待单独测试。

## 整数筛查与家族隔离

上游递归清单包含 147 个 C 文件，逐条记录路径、源与头文件哈希、浮点证据及去向。例如 `matching` 的返回类型是 float，`if_loop_mul` 使用浮点数组，`divergent_paths` 虽随头文件声明浮点别名，其实际参数与运算均为整数。`admm`、`backtrack`、`fixed`、`interpolate`、`lu` 也有源码级浮点证据。沿 typedef 找到实际使用浮点类型的代码，六个仅共享浮点声明的整数程序均执行四配置。原始变体和工具专项测试另列于清单，新增测量统一使用指定上游树。

保留原 C 和 main 的随机种子、调用次序与标量参数。GCC 使用 -O2 -fwrapv，新增候选同时检查 C 数组下标。调用前将原 main 未初始化的输出存储置零，并对相应 profiling 宿主采用相同初值。逐个对象见 golden.zero_initialized。KMP 的 char 按单元素零扩展再与字地址 RAM 核对。非零率只计返回值和实际输出数组，输入保持性另行逐字核对。

四列均须有终止记录，四份内存选择前 CF IR 及三份自动缓冲前 Handshake IR 分别一致，两份智能缓冲 profiler 向量须与原生输入一致。至少一个配置通过严格事务与非零校验即可取得程序资格。仅将两端通过的策略用于配对比较。正式集有 5 个程序四策全过。

在原 14 项上固定增加八个代表，覆盖二进制 GCD、迭代除法、枢轴消元、系数卷积、序列匹配、提前退出、逐像素变换和链式矩阵乘。其余合格项列作候补，不参与任一侧的训练或评估。细家族由源码的操作和依赖定义，A/B/C 仅作原主题标记。同家族的变体不可跨侧，冒烟过的两个程序留在 dev。本轮先测量基线再冻结家族划分。这里的 holdout 用于后续策略评估，基线成绩已经公开。

| 集合 | 细粒度算子家族 | 正式程序 |
|---|---|---|
| dev | 稠密矩阵向量乘与秩更新 | `atax`、`bicg`、`gemver`、`matvec` |
| dev | 稀疏矩阵向量乘 | `spmv` |
| dev | 中心化协方差 | `covariance` |
| dev | 有限卷积与系数点积 | `fir`、`polyn_mult` |
| dev | 二进制最大公约数 | `gcd` |
| dev | 迭代整数运算 | `iterative_division` |
| dev | 枢轴消元与三角递推 | `pivot` |
| holdout | 邻点模板 | `jacobi_1d_imper` |
| holdout | 矩阵乘与链式矩阵乘 | `kernel_2mm`、`kernel_3mm` |
| holdout | 反馈滤波 | `iir` |
| holdout | 原地比较排序 | `insertion_sort` |
| holdout | 序列查找与匹配 | `binary_search`、`kmp` |
| holdout | 条件归约与提前退出 | `if_loop_1`、`loop_path` |
| holdout | 逐像素变换 | `threshold`、`image_resize` |

**dev** 的通过配置间有周期或结构差异的程序为 `atax`、`bicg`、`fir`、`iterative_division`、`matvec`、`pivot`、`polyn_mult`、`spmv`。

**holdout** 的通过配置间有周期或结构差异的程序为 `binary_search`、`if_loop_1`、`iir`、`image_resize`、`insertion_sort`、`kmp`、`loop_path`、`threshold`。

### 四配置功能矩阵

| 程序 | 主题 | M | P | L | C | GCC 非零/输出 | 核对字数 | 归属 |
|---|---|---:|---:|---:|---:|---:|---:|---|
| atax | A | 3028 | CBC 超时 | CBC 超时 | 4725 | 40/40 | 460 | dev |
| bicg | A | 5405 | 909 | CBC 超时 | 5403 | 61/61 | 1021 | dev |
| covariance | A | 仿真失败 | CBC 超时 | CBC 超时 | 101315 | 1822/1830 | 1830 | dev |
| gemm | A | 浮点筛除 | 浮点筛除 | 浮点筛除 | 浮点筛除 | — | — | 筛除 |
| gemver | A | 仿真失败 | CBC 超时 | CBC 超时 | 23452 | 960/960 | 1140 | dev |
| jacobi_1d_imper | A | 仿真失败 | 仿真失败 | CBC 超时 | 1760 | 200/200 | 200 | holdout |
| kernel_2mm | A | 仿真失败 | CBC 超时 | CBC 超时 | 15998 | 200/200 | 500 | holdout |
| matvec | A | 60003 | 10006 | CBC 超时 | 60003 | 101/101 | 10201 | dev |
| fir | B | 6001 | 1004 | 1003 | 6001 | 1/1 | 2001 | dev |
| iir | B | 5995 | 3998 | 4997 | 5995 | 1001/1001 | 2001 | holdout |
| dct | B | 浮点筛除 | 浮点筛除 | 浮点筛除 | 浮点筛除 | — | — | 筛除 |
| cordic | B | 浮点筛除 | 浮点筛除 | 浮点筛除 | 浮点筛除 | — | — | 筛除 |
| histogram | C | 浮点筛除 | 浮点筛除 | 浮点筛除 | 浮点筛除 | — | — | 筛除 |
| gsum | C | 浮点筛除 | 浮点筛除 | 浮点筛除 | 浮点筛除 | — | — | 筛除 |
| gsumif | C | 浮点筛除 | 浮点筛除 | 浮点筛除 | 浮点筛除 | — | — | 筛除 |
| if_loop_add | C | 浮点筛除 | 浮点筛除 | 浮点筛除 | 浮点筛除 | — | — | 筛除 |
| insertion_sort | C | 1671 | CBC 超时 | CBC 超时 | 721 | 27/30 | 30 | holdout |
| binary_search | C | 239 | 80 | CBC 超时 | 239 | 1/1 | 102 | holdout |
| if_loop_1 | C | 201 | 101 | 99 | 201 | 1/1 | 101 | holdout |
| loop_array | C | 全零 19 | 全零 18 | 全零 18 | 全零 13 | 0/10 | 10 | 筛除 |
| matrix_power | C | 全零 734 | 全零 676 | CBC 超时 | 全零 2283 | 0/400 | 460 | 筛除 |
| gaussian | B | 仿真失败 | 仿真失败 | CBC 超时 | 仿真失败 | 78/401 | 421 | 筛除 |
| threshold | C | 6170 | 4085 | CBC 超时 | 3086 | 2723/3000 | 3000 | holdout |
| spmv | C | 149 | 54 | CBC 超时 | 149 | 5/11 | 52 | dev |
| matrix | A | 162004 | CBC 超时 | CBC 超时 | 162004 | 900/900 | 2700 | 合格候补 |
| kernel_3mm | A | 仿真失败 | CBC 超时 | CBC 超时 | 18002 | 300/300 | 700 | holdout |
| trisolv | A | 拍数上限 | CBC 超时 | CBC 超时 | 拍数上限 | 991/1000 | 1002000 | 筛除 |
| pivot | A | 585 | 102 | 102 | 585 | 983/1000 | 2000 | dev |
| triangular | A | 原生输入越界或参考执行失败 | 原生输入越界或参考执行失败 | CBC 超时 | 原生输入越界或参考执行失败 | — | — | 筛除 |
| ii_nested_int | A | 490 | 242 | CBC 超时 | 490 | 8/8 | 248 | 合格候补 |
| cnn | B | 拍数上限 | CBC 超时 | CBC 超时 | 拍数上限 | 222/234 | 327 | 筛除 |
| complexdiv | B | 40039 | 1075 | CBC 超时 | 40039 | 1000/2000 | 6000 | 合格候补 |
| factorial | B | 全零 392 | 全零 128 | 全零 158 | 全零 392 | 0/1 | 1 | 筛除 |
| gcd | B | 96 | CBC 超时 | CBC 超时 | 96 | 1/1 | 1 | dev |
| iterative_division | B | 4 | 2 | CBC 超时 | 4 | 1/1 | 1 | dev |
| iterative_sqrt | B | 43 | 35 | CBC 超时 | 43 | 1/1 | 1 | 合格候补 |
| newton_raphson | B | 1101 | 900 | CBC 超时 | 1101 | 1/1 | 1 | 合格候补 |
| image_resize | B | 1832 | 902 | CBC 超时 | 1832 | 900/900 | 900 | holdout |
| polyn_mult | B | 59318 | 10109 | CBC 超时 | 59217 | 101/101 | 301 | dev |
| sobel | B | 11133 | CBC 超时 | CBC 超时 | 11133 | 257/257 | 531 | 合格候补 |
| stencil_2d | B | 1517 | CBC 超时 | CBC 超时 | 1517 | 29/901 | 1811 | 合格候补 |
| video_filter | B | 5402 | 905 | CBC 超时 | 5402 | 2665/2700 | 2700 | 合格候补 |
| vector_rescale | B | 6001 | 1005 | 1005 | 6001 | 985/1000 | 1000 | 合格候补 |
| sumi3_mem | B | 10001 | 1008 | 1007 | 10001 | 1/1 | 1001 | 合格候补 |
| mul_example | B | 1001 | 109 | 109 | 1001 | 99/100 | 100 | 合格候补 |
| if_loop_2 | C | 201 | 101 | 100 | 201 | 1/1 | 101 | 合格候补 |
| if_loop_3 | C | 302 | 101 | CBC 超时 | 302 | 1/1 | 201 | 合格候补 |
| loop_path | C | 336 | 168 | 502 | 336 | 167/1000 | 3000 | holdout |
| if_convert | C | 1124 | 936 | 1122 | 1124 | 187/200 | 400 | 合格候补 |
| kmp | C | 5806 | CBC 超时 | CBC 超时 | 5465 | 1/5 | 1009 | holdout |
| while_loop_1 | C | 4509 | 3608 | 3608 | 1804 | 978/1000 | 2000 | 合格候补 |
| while_loop_2 | C | 846 | 677 | 677 | 338 | 990/1000 | 1000 | 合格候补 |
| while_loop_3 | C | 12 | 9 | 11 | 12 | 1/100 | 100 | 合格候补 |
| path_profiling | C | 仿真失败 | 仿真失败 | CBC 超时 | 842 | 40/40 | 60 | 合格候补 |
| simple_example_1 | C | 1 | 1 | 1 | 1 | 100/100 | 100 | 合格候补 |
| divergent_paths | C | 405 | 107 | 107 | 201 | 200/200 | 200 | 合格候补 |
| nested_conditionals_1 | C | 804 | 504 | 504 | 402 | 100/100 | 100 | 合格候补 |
| nested_conditionals_2 | C | 804 | 504 | CBC 超时 | 402 | 100/100 | 100 | 合格候补 |
| nested_loop | C | 2418 | 2011 | CBC 超时 | 2418 | 400/1000 | 3000 | 合格候补 |
| single_loop | C | 3008 | 2506 | 3007 | 3008 | 500/1000 | 3000 | 合格候补 |
| wrap_if | C | 804 | 504 | CBC 超时 | 402 | 200/200 | 200 | 合格候补 |

54/54 个整数候选的四路 CF 相同，54/54 个的三路自动 Handshake 相同。54/54 个候选的四份 CF 均无浮点类型。106/106 份可与 GCC 对照的 profiling 文件逐参数一致。JSON 的 configurations 记录缓冲数，comparisons 记录 RTL 变化及有效周期比与差值。

CBC 超时表示配置在 300 秒内未取得可用 RTL。原生 `triangular` 的 n=N 导致第二维索引越界，GCC 下标检测终止了参考执行。`factorial` 的原生输入产生 32 位回绕后的全零返回值。两者均保留四列筛查结果。

## Vivado 2025.2 OOC 物理对照

器件 xc7z020clg484-1，目标时钟 10 ns。沿用 paper_physical.tcl 的综合、布局、布线与时序命令。实现直接读取完整原始 HDL，检查未解析黑盒和完全布线。资源仅覆盖 kernel 顶层。100 MHz 执行时间要求零布线错误、WNS 与 WHS 同时非负，计算为周期 × 10 ns。自由 Fmax 估时为周期 × (10 − WNS) ns，是单次布线的外推。

| 程序 | 配置 | 周期 | WNS / WHS (ns) | LUT / FF | DSP / BRAM Tile | 100 MHz 时间 (ns) | 自由 Fmax 估时 (ns) | 路由报告 |
|---|---|---:|---:|---:|---:|---:|---:|---|
| atax | M | 3028 | -0.810 / +0.127 | 9033 / 2639 | 6 / 0 | 未闭合 | 32732.680 | [时序](../../runs/dynamatic_benchmark_20261202/atax/on_merges_auto-ooc-xr4c7utu/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/atax/on_merges_auto-ooc-xr4c7utu/post_route_util.rpt) |
| atax | C | 4725 | +1.417 / +0.096 | 1020 / 1058 | 6 / 0 | 47250 | 40554.675 | [时序](../../runs/dynamatic_benchmark_20261202/atax/on_merges_mc-ooc-r8bok52t/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/atax/on_merges_mc-ooc-r8bok52t/post_route_util.rpt) |
| bicg | M | 5405 | -0.785 / +0.097 | 8886 / 2514 | 6 / 0 | 未闭合 | 58292.925 | [时序](../../runs/dynamatic_benchmark_20261202/bicg/on_merges_auto-ooc-s9zripu6/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/bicg/on_merges_auto-ooc-s9zripu6/post_route_util.rpt) |
| bicg | P | 909 | -1.311 / +0.037 | 8722 / 2461 | 6 / 0 | 未闭合 | 10281.699 | [时序](../../runs/dynamatic_benchmark_20261202/bicg/fpga20_auto-ooc-xudbufi7/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/bicg/fpga20_auto-ooc-xudbufi7/post_route_util.rpt) |
| bicg | C | 5403 | +1.166 / +0.100 | 857 / 953 | 6 / 0 | 54030 | 47730.102 | [时序](../../runs/dynamatic_benchmark_20261202/bicg/on_merges_mc-ooc-ovanbpng/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/bicg/on_merges_mc-ooc-ovanbpng/post_route_util.rpt) |
| matvec | M | 60003 | +0.991 / +0.132 | 627 / 633 | 3 / 0 | 600030 | 540567.027 | [时序](../../runs/dynamatic_benchmark_20261202/matvec/on_merges_auto-ooc-478_nwwf/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/matvec/on_merges_auto-ooc-478_nwwf/post_route_util.rpt) |
| matvec | P | 10006 | +0.657 / +0.038 | 650 / 510 | 3 / 0 | 100060 | 93486.058 | [时序](../../runs/dynamatic_benchmark_20261202/matvec/fpga20_auto-ooc-xariom8l/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/matvec/fpga20_auto-ooc-xariom8l/post_route_util.rpt) |
| fir | M | 6001 | +1.893 / +0.134 | 355 / 421 | 3 / 0 | 60010 | 48650.107 | [时序](../../runs/dynamatic_benchmark_20261202/fir/on_merges_auto-ooc-hxf6fimk/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/fir/on_merges_auto-ooc-hxf6fimk/post_route_util.rpt) |
| fir | P | 1004 | +2.441 / +0.097 | 350 / 364 | 3 / 0 | 10040 | 7589.236 | [时序](../../runs/dynamatic_benchmark_20261202/fir/fpga20_auto-ooc-4b122iqx/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/fir/fpga20_auto-ooc-4b122iqx/post_route_util.rpt) |
| fir | L | 1003 | +0.902 / +0.097 | 325 / 370 | 3 / 0 | 10030 | 9125.294 | [时序](../../runs/dynamatic_benchmark_20261202/fir/fpl22_auto-ooc-zq4k2vqd/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/fir/fpl22_auto-ooc-zq4k2vqd/post_route_util.rpt) |
| iir | M | 5995 | +1.668 / +0.097 | 567 / 689 | 6 / 0 | 59950 | 49950.340 | [时序](../../runs/dynamatic_benchmark_20261202/iir/on_merges_auto-ooc-c4v7x2yy/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/iir/on_merges_auto-ooc-c4v7x2yy/post_route_util.rpt) |
| iir | P | 3998 | +2.260 / +0.097 | 614 / 634 | 6 / 0 | 39980 | 30944.520 | [时序](../../runs/dynamatic_benchmark_20261202/iir/fpga20_auto-ooc-c5jnzwf7/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/iir/fpga20_auto-ooc-c5jnzwf7/post_route_util.rpt) |
| iir | L | 4997 | +2.094 / +0.098 | 685 / 652 | 6 / 0 | 49970 | 39506.282 | [时序](../../runs/dynamatic_benchmark_20261202/iir/fpl22_auto-ooc-6lqvqvhs/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/iir/fpl22_auto-ooc-6lqvqvhs/post_route_util.rpt) |
| insertion_sort | M | 1671 | -3.523 / +0.125 | 10391 / 3083 | 0 / 0 | 未闭合 | 22596.933 | [时序](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_auto-ooc-_7ohcexo/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_auto-ooc-_7ohcexo/post_route_util.rpt) |
| insertion_sort | C | 721 | +0.012 / +0.118 | 1237 / 1511 | 0 / 0 | 7210 | 7201.348 | [时序](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_mc-ooc-t1id7mlk/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/insertion_sort/on_merges_mc-ooc-t1id7mlk/post_route_util.rpt) |
| binary_search | M | 239 | +0.067 / +0.132 | 769 / 858 | 0 / 0 | 2390 | 2373.987 | [时序](../../runs/dynamatic_benchmark_20261202/binary_search/on_merges_auto-ooc-v7xyj13j/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/binary_search/on_merges_auto-ooc-v7xyj13j/post_route_util.rpt) |
| binary_search | P | 80 | +0.077 / +0.190 | 722 / 550 | 0 / 0 | 800 | 793.840 | [时序](../../runs/dynamatic_benchmark_20261202/binary_search/fpga20_auto-ooc-ic2z_qln/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/binary_search/fpga20_auto-ooc-ic2z_qln/post_route_util.rpt) |
| if_loop_1 | M | 201 | +0.157 / +0.098 | 693 / 520 | 0 / 0 | 2010 | 1978.443 | [时序](../../runs/dynamatic_benchmark_20261202/if_loop_1/on_merges_auto-ooc-z_imt56z/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/if_loop_1/on_merges_auto-ooc-z_imt56z/post_route_util.rpt) |
| if_loop_1 | P | 101 | +0.043 / +0.098 | 593 / 447 | 0 / 0 | 1010 | 1005.657 | [时序](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpga20_auto-ooc-fc6j46us/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpga20_auto-ooc-fc6j46us/post_route_util.rpt) |
| if_loop_1 | L | 99 | -1.428 / +0.147 | 639 / 454 | 0 / 0 | 未闭合 | 1131.372 | [时序](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpl22_auto-ooc-c4g28gm9/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/if_loop_1/fpl22_auto-ooc-c4g28gm9/post_route_util.rpt) |
| loop_path | M | 336 | -0.671 / +0.198 | 457 / 323 | 0 / 0 | 未闭合 | 3585.456 | [时序](../../runs/dynamatic_benchmark_20261202/loop_path/on_merges_auto-ooc-xa2uppcs/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/loop_path/on_merges_auto-ooc-xa2uppcs/post_route_util.rpt) |
| loop_path | P | 168 | -1.311 / +0.202 | 451 / 363 | 0 / 0 | 未闭合 | 1900.248 | [时序](../../runs/dynamatic_benchmark_20261202/loop_path/fpga20_auto-ooc-lh3_p7ud/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/loop_path/fpga20_auto-ooc-lh3_p7ud/post_route_util.rpt) |
| loop_path | L | 502 | +2.442 / +0.162 | 464 / 403 | 0 / 0 | 5020 | 3794.116 | [时序](../../runs/dynamatic_benchmark_20261202/loop_path/fpl22_auto-ooc-pfw547ef/post_route_timing.rpt) · [资源](../../runs/dynamatic_benchmark_20261202/loop_path/fpl22_auto-ooc-pfw547ef/post_route_util.rpt) |

相同原始 HDL 清单的配置复用既有布线，JSON 记录源配置和报告目录。以下配对数只计不同原始 RTL。

| 程序 | 哈希相同的复用关系 | 功能门槛未通过或未生成 RTL |
|---|---|---|
| fir | C → M | — |
| bicg | — | L |
| atax | — | P, L |
| matvec | C → M | L |
| binary_search | C → M | L |
| if_loop_1 | C → M | — |
| iir | C → M | — |
| insertion_sort | — | P, L |
| loop_path | C → M | — |

在 19 对独立实现中，6 对的低周期配置丢失 100 MHz 签核，2 对按自由 Fmax 估时出现严格名次反转。

- `atax` 的 M / C 分别为 3,028 / 4,725 拍，WNS -0.810 / +1.417 ns，LUT 9,033 / 1,020（8.86 倍）。
- `bicg` 的 P / C 分别为 909 / 5,403 拍，WNS -1.311 / +1.166 ns，LUT 8,722 / 857（10.18 倍）。
- `if_loop_1` 的 L / P 分别为 99 / 101 拍，WNS -1.428 / +0.043 ns，LUT 639 / 593（1.08 倍）。
- `iir` 的 P / L 分别为 3,998 / 4,997 拍，WNS +2.260 / +2.094 ns，LUT 614 / 685（0.90 倍）。
- `insertion_sort` 的 M / C 分别为 1,671 / 721 拍，WNS -3.523 / +0.012 ns，LUT 10,391 / 1,237（8.40 倍）。
- `loop_path` 的 P / M 分别为 168 / 336 拍，WNS -1.311 / -0.671 ns，LUT 451 / 457（0.99 倍）。

## 运行记录与复现

沿用 Dynamatic `3206ef128e2a4727e7a67d7d0be0d4821ea8083d`、CBC 2.10.12 和本机 Vivado 2025.2。根分区采样最低 49.64 GiB，归档时 49.65 GiB，保护线 19 GiB。首次审核的完整 JSON 嵌入 reviewed_release，含先前的成功记录、失败记录与原始划分。各次尝试保留独立日志。[空间采样](../../runs/dynamatic_benchmark_20261202/space.tsv)

从仓库根目录运行。命令依次复核原始 HDL、组合进程初始化与 GHDL 转换产物，重跑六个 kernel，再补足 OOC 配置并生成归档。

```bash
b=experiments/dynamatic_benchmark/run_dynamatic_baselines.py
python3 "$b" --phase cross --jobs 5 --sim-timeout 360
python3 "$b" --phase startup --jobs 3
python3 "$b" --phase lowered --kernel covariance gemver jacobi_1d_imper kernel_2mm insertion_sort threshold --config on_merges_auto --sim-timeout 900
python3 "$b" --kernel covariance gemver jacobi_1d_imper kernel_2mm insertion_sort threshold --jobs 8
python3 experiments/dynamatic_benchmark/run_dynamatic_physical.py --jobs 4
python3 "$b" --phase collect
```

不带 --kernel 时基线脚本运行完整候选矩阵。默认仿真后端为原生 XSim，--backend iverilog 可单独复现旧路径。每份配置记录附编译阶段哈希、实际命令、终止原因与数组逐字统计。
