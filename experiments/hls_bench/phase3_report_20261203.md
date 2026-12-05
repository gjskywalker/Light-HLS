# Phase 3 跨厂商全层评测

Light-weight HLS Backend 共登记 162 条正式轨迹，取得 162 条逐种子实测结果。六模型门禁通过。

## 模型与协议

| 模型 | Provider | CLI 版本 | 推理档 | 首次冒烟 | 后续冒烟 |
|---|---|---|---|---|---|
| gpt-6.2-astra | codex | codex-cli 0.170.0 | medium | ok，dev 12/12，eval 7/7 | ok，dev 12/12，eval 7/7 |
| gpt-6.2-sol | codex | codex-cli 0.170.0 | medium | ok，dev 12/12，eval 7/7 | ok，dev 12/12，eval 7/7 |
| gpt-5.6-sol | codex | codex-cli 0.170.0 | medium | ok，dev 12/12，eval 7/7 | ok，dev 12/12，eval 7/7 |
| gemini-4-neon-low | agy | 1.5.23 | low | ok，dev 12/12，eval 7/7 | — |
| gemini-4-hydrogen-low | agy | 1.5.23 | low | ok，dev 12/12，eval 7/7 | — |
| gemini-4-carbon-low | agy | 1.5.23 | low | ok，dev 12/12，eval 7/7 | — |

每条正式轨迹含四次提案，随机种子为 11、22、33。种子决定匿名样例图顺序。服务端采样由各 CLI 管理。GPT 使用 codex medium，Gemini 使用 agy low。正式请求共用 180 秒限额，实际推理开销见下表。每步可见完整 dev 反馈历史、当前胜者及最近落选代码。胜者先按合法数排序，再按部署周期比排序，平局保留较早提案。L3 与 L4-static 各自将同一份胜者部署到 eval 19 和独立 holdout 9。L1、L2、L4-dynamic 的 eval 分别含 7、16、11 个程序。

每次推理使用独立空工作目录、文件系统和进程命名空间。匿名审计覆盖 142 份图、141 个多步 Prompt 检查、65 个反馈视图，泄露数 0。Codex 启用输出 schema。Gemini 的完整参数探针在 response 中串接了多个对象，计为 invalid_json。兼容模式保留 sandbox，移除 json-schema，要求单个 JSON 对象并禁用工具。两个适配器依次尝试原文和单一外层代码块。

## 跨厂商推理预算对齐与时限截断敏感性审计

首轮 560 份回执包含探针与冒烟。在状态为 ok 的回执中，三款 GPT 的推理 Token 中位数介于 99 与 1,404 之间，Neon medium 为 13,406。下表仅计正式 B=4 搜索，故中位数与上述全量口径略有差异。

| 模型 | 正式尝试 | ok | 超时 / SIGKILL | 成功回执推理 Token 中位数 | 成功回执墙钟中位数（秒） | 全部尝试墙钟中位数（秒） |
|---|---:|---:|---:|---:|---:|---:|
| gpt-6.2-astra | 108 | 108 | 0 / 0 | 101.0 | 39.7 | 39.7 |
| gpt-6.2-sol | 108 | 104 | 4 / 4 | 1418.5 | 80.4 | 86.6 |
| gpt-5.6-sol | 108 | 107 | 1 / 1 | 1225.0 | 39.9 | 40.3 |
| gemini-4-neon-low | 108 | 108 | 0 / 0 | 4132.0 | 50.8 | 50.8 |
| gemini-4-hydrogen-low | 108 | 108 | 0 / 0 | 1343.5 | 14.7 | 14.7 |
| gemini-4-carbon-low | 108 | 102 | 5 / 5 | 0.0 | 30.7 | 32.7 |
| gemini-4-neon-medium | 108 | 23 | 85 / 85 | 13587.0 | 139.1 | 183.1 |
| gemini-4-carbon-medium | 108 | 2 | 105 / 105 | 7360.5 | 114.5 | 183.1 |

首轮两个 medium 档共 216 次正式尝试，190 次（88.0%）在 180 秒 CLI 限额及 3 秒收尾等待后由宿主 SIGKILL。这 190 份日志的最后事件仍是生成请求的 SSE 流，没有结束用量可供复原。超时提案缺少可部署策略，会把相应单元推向原生回退。同轮 Neon medium 的 L2 active_query 在 eval 上仍达到部署比 0.9021、HCR 0.6285。该模型的固定诊断部署比为 0.9483，切换主动查询后，平均合法数由 5.33/16 上升到 15.00/16。两组都受到时限影响。完整的 54 条轨迹、冒烟与对应原始回执均在明细审计字段中。

按轨道分解首轮 medium 尝试。最后一列统计四次提案后仍无可部署胜者的轨迹数。

| 轨道 | 模型 | 正式提案超时 / 提案 | 无胜者 / 轨迹 |
|---|---|---:|---:|
| L1 | gemini-4-neon-medium | 12/12 | 3/3 |
| L1 | gemini-4-carbon-medium | 12/12 | 3/3 |
| L2 | gemini-4-neon-medium | 30/36 | 5/9 |
| L2 | gemini-4-carbon-medium | 36/36 | 9/9 |
| L3 | gemini-4-neon-medium | 2/12 | 0/3 |
| L3 | gemini-4-carbon-medium | 10/12 | 1/3 |
| L4-static | gemini-4-neon-medium | 9/12 | 2/3 |
| L4-static | gemini-4-carbon-medium | 12/12 | 3/3 |
| L4-dynamic | gemini-4-neon-medium | 32/36 | 6/9 |
| L4-dynamic | gemini-4-carbon-medium | 35/36 | 9/9 |

首轮 medium 的 CLI 账本还包含探针与冒烟。

| 模型 | 全部 CLI 尝试 | 模型选择拒绝 | 多轮回执 | 已保留客户端日志 |
|---|---:|---:|---:|---:|
| gemini-4-neon-medium | 113 | 0 | 1 | 109 |
| gemini-4-carbon-medium | 111 | 1 | 0 | 109 |

codex 主矩阵正式回执成功 319/324（98.5%），超时 5 次。

agy 主矩阵正式回执成功 318/324（98.1%），超时 5 次。

Gemini low 和 GPT medium 的正式成功率相差 -0.31 个百分点（Gemini 减 GPT）。Carbon low 成功回执的推理用量中位数为 0，同时有 5 次超时、1 次 JSON 解析失败。超时回执的最终推理量未知。

QA 单步校准与 R1 冒烟分别留存。两者使用独立会话，下列墙钟单位为秒，推理用量单位为 Token。

| 模型 | QA 墙钟 | QA 推理量 | R1 冒烟墙钟 | R1 冒烟推理量 |
|---|---:|---:|---:|---:|
| gemini-4-neon-low | 41.5 | 1033 | 51.9 | 4212 |
| gemini-4-hydrogen-low | 11.3 | 739 | 21.2 | 1744 |
| gemini-4-carbon-low | 12.6 | 0 | 36.9 | 0 |

在成功的正式请求中，Neon 的推理用量中位数从 medium 的 13587.0 降至 low 的 4132.0，为三个 GPT 中最高中位数的 2.91 倍。单次 L1 校准无法证明所有轨道的实际用量和延迟严格相等。

补测期间 agy 有 41 次请求在生成前因账户配额被拒（HTTP 429）。服务端给出可恢复时间 2026-12-05T13:53:23.425015+00:00。调度器保留中断时的步骤、原始回执和总成本，仅从首次未获准生成的位置续跑。上表的时延取单次 CLI 尝试实测墙钟。端到端搜索时间包含等待恢复的时间，长等待在 quota_interruption 中单列。全部配额拒绝计入 CLI 总账。已进入生成后触及时限的提案按原结果计分。

两侧采用相同的提案预算、种子、Prompt 模板、反馈协议和时限。表中成功用量以 CLI 各自的分词口径统计，超时回执保留在成功率和全部尝试墙钟的分母中。Carbon low 的思考用量单列作为非思考对照。

## 主矩阵与经典搜索

部署比是单个种子在整组程序上的候选周期与参考周期之比的几何平均。无合法部署时按参考周期回退。表中数据为相同三个种子的均值 ± 样本标准差。动态最大预算为 8，其他轨道为 16。L3 和两条 L4 轨道采用 WP-2B 归档。L1 和 L2 的 Random、Evo 是本阶段补测的列表排程对照。HCR 的分母是逐程序 Oracle 的总对数改进空间，分母为零的结果留空。

| 轨道与分组 | 模型或对照 | 预算 | 合法数 | 部署比 | HCR |
|---|---|---:|---:|---:|---:|
| L1 eval | gpt-6.2-astra | 4 | 7.0000 ± 0.0000 | 0.9741 ± 0.0034 | 0.9284 ± 0.1240 |
| L1 eval | gpt-6.2-sol | 4 | 7.0000 ± 0.0000 | 0.9721 ± 0.0000 | 1.0000 ± 0.0000 |
| L1 eval | gpt-5.6-sol | 4 | 7.0000 ± 0.0000 | 0.9816 ± 0.0031 | 0.6581 ± 0.1100 |
| L1 eval | gemini-4-neon-low | 4 | 7.0000 ± 0.0000 | 0.9741 ± 0.0034 | 0.9284 ± 0.1240 |
| L1 eval | gemini-4-hydrogen-low | 4 | 7.0000 ± 0.0000 | 0.9835 ± 0.0055 | 0.5894 ± 0.1984 |
| L1 eval | gemini-4-carbon-low | 4 | 7.0000 ± 0.0000 | 0.9721 ± 0.0000 | 1.0000 ± 0.0000 |
| L1 eval | random | 4 | 7.0000 ± 0.0000 | 1.0024 ± 0.0331 | -0.0722 ± 1.1549 |
| L1 eval | random | 16 | 7.0000 ± 0.0000 | 0.9833 ± 0.0000 | 0.5946 ± 0.0000 |
| L1 eval | evolutionary | 4 | 7.0000 ± 0.0000 | 1.0847 ± 0.1725 | -2.5893 ± 5.4040 |
| L1 eval | evolutionary | 16 | 7.0000 ± 0.0000 | 1.0080 ± 0.0398 | -0.2650 ± 1.3792 |
| L2 eval | gpt-6.2-astra | 4 | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 |
| L2 eval | gpt-6.2-sol | 4 | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 |
| L2 eval | gpt-5.6-sol | 4 | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 |
| L2 eval | gemini-4-neon-low | 4 | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 |
| L2 eval | gemini-4-hydrogen-low | 4 | 14.6667 ± 1.1547 | 0.9150 ± 0.0761 | 0.5408 ± 0.4865 |
| L2 eval | gemini-4-carbon-low | 4 | 15.3333 ± 1.1547 | 0.9511 ± 0.0848 | 0.3143 ± 0.5443 |
| L2 eval | random | 4 | 15.6667 ± 0.5774 | 0.9773 ± 0.1149 | 0.1650 ± 0.7246 |
| L2 eval | random | 16 | 15.6667 ± 0.5774 | 1.0048 ± 0.0678 | -0.0190 ± 0.4083 |
| L2 eval | evolutionary | 4 | 15.6667 ± 0.5774 | 0.9214 ± 0.1134 | 0.5149 ± 0.7092 |
| L2 eval | evolutionary | 16 | 15.3333 ± 0.5774 | 0.9302 ± 0.1080 | 0.4555 ± 0.6746 |
| L3 eval | gpt-6.2-astra | 4 | 19.0000 ± 0.0000 | 0.9135 ± 0.0329 | 0.6528 ± 0.2603 |
| L3 eval | gpt-6.2-sol | 4 | 19.0000 ± 0.0000 | 0.9274 ± 0.0401 | 0.5457 ± 0.3142 |
| L3 eval | gpt-5.6-sol | 4 | 19.0000 ± 0.0000 | 0.9232 ± 0.0399 | 0.5784 ± 0.3139 |
| L3 eval | gemini-4-neon-low | 4 | 19.0000 ± 0.0000 | 0.9547 ± 0.0068 | 0.3331 ± 0.0514 |
| L3 eval | gemini-4-hydrogen-low | 4 | 19.0000 ± 0.0000 | 0.9267 ± 0.0417 | 0.5519 ± 0.3275 |
| L3 eval | gemini-4-carbon-low | 4 | 19.0000 ± 0.0000 | 0.9153 ± 0.0330 | 0.6391 ± 0.2617 |
| L3 eval | random | 4 | 19.0000 ± 0.0000 | 0.9339 ± 0.0477 | 0.4978 ± 0.3695 |
| L3 eval | random | 16 | 19.0000 ± 0.0000 | 0.9063 ± 0.0314 | 0.7092 ± 0.2472 |
| L3 eval | evolutionary | 4 | 19.0000 ± 0.0000 | 0.9306 ± 0.0426 | 0.5215 ± 0.3318 |
| L3 eval | evolutionary | 16 | 19.0000 ± 0.0000 | 0.9062 ± 0.0314 | 0.7100 ± 0.2464 |
| L3 holdout | gpt-6.2-astra | 4 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L3 holdout | gpt-6.2-sol | 4 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L3 holdout | gpt-5.6-sol | 4 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L3 holdout | gemini-4-neon-low | 4 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L3 holdout | gemini-4-hydrogen-low | 4 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L3 holdout | gemini-4-carbon-low | 4 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L3 holdout | random | 4 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L3 holdout | random | 16 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L3 holdout | evolutionary | 4 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L3 holdout | evolutionary | 16 | 9.0000 ± 0.0000 | 0.9784 ± 0.0000 | 1.0000 ± 0.0000 |
| L4-static eval | gpt-6.2-astra | 4 | 14.0000 ± 0.0000 | 0.9852 ± 0.0000 | 1.0000 ± 0.0000 |
| L4-static eval | gpt-6.2-sol | 4 | 7.6667 ± 6.0277 | 0.9958 ± 0.0093 | 0.2857 ± 0.6319 |
| L4-static eval | gpt-5.6-sol | 4 | 13.6667 ± 0.5774 | 0.9861 ± 0.0015 | 0.9395 ± 0.1048 |
| L4-static eval | gemini-4-neon-low | 4 | 13.3333 ± 0.5774 | 0.9870 ± 0.0015 | 0.8790 ± 0.1048 |
| L4-static eval | gemini-4-hydrogen-low | 4 | 13.3333 ± 1.1547 | 0.9867 ± 0.0025 | 0.9003 ± 0.1709 |
| L4-static eval | gemini-4-carbon-low | 4 | 16.3333 ± 3.7859 | 0.9947 ± 0.0052 | 0.3585 ± 0.3517 |
| L4-static eval | random | 4 | 12.6667 ± 0.5774 | 0.9885 ± 0.0010 | 0.7797 ± 0.0665 |
| L4-static eval | random | 16 | 12.6667 ± 0.5774 | 0.9885 ± 0.0010 | 0.7797 ± 0.0665 |
| L4-static eval | evolutionary | 4 | 12.0000 ± 0.0000 | 0.9896 ± 0.0000 | 0.7029 ± 0.0000 |
| L4-static eval | evolutionary | 16 | 12.0000 ± 0.0000 | 0.9896 ± 0.0000 | 0.7029 ± 0.0000 |
| L4-static eval | scalar_random | 4 | 12.0000 ± 0.0000 | 0.9896 ± 0.0000 | 0.7029 ± 0.0000 |
| L4-static eval | scalar_random | 16 | 12.0000 ± 0.0000 | 0.9896 ± 0.0000 | 0.7029 ± 0.0000 |
| L4-static eval | scalar_evolutionary | 4 | 12.0000 ± 0.0000 | 0.9896 ± 0.0000 | 0.7029 ± 0.0000 |
| L4-static eval | scalar_evolutionary | 16 | 12.0000 ± 0.0000 | 0.9896 ± 0.0000 | 0.7029 ± 0.0000 |
| L4-static holdout | gpt-6.2-astra | 4 | 9.0000 ± 0.0000 | 0.8617 ± 0.0000 | 1.0000 ± 0.0000 |
| L4-static holdout | gpt-6.2-sol | 4 | 5.3333 ± 4.0415 | 0.9524 ± 0.0786 | 0.3433 ± 0.5689 |
| L4-static holdout | gpt-5.6-sol | 4 | 9.0000 ± 0.0000 | 0.8617 ± 0.0000 | 1.0000 ± 0.0000 |
| L4-static holdout | gemini-4-neon-low | 4 | 9.0000 ± 0.0000 | 0.8617 ± 0.0000 | 1.0000 ± 0.0000 |
| L4-static holdout | gemini-4-hydrogen-low | 4 | 8.6667 ± 0.5774 | 0.8863 ± 0.0029 | 0.8108 ± 0.0221 |
| L4-static holdout | gemini-4-carbon-low | 4 | 9.0000 ± 0.0000 | 0.9510 ± 0.0596 | 0.3462 ± 0.4272 |
| L4-static holdout | random | 4 | 9.0000 ± 0.0000 | 0.8846 ± 0.0000 | 0.8236 ± 0.0000 |
| L4-static holdout | random | 16 | 9.0000 ± 0.0000 | 0.8846 ± 0.0000 | 0.8236 ± 0.0000 |
| L4-static holdout | evolutionary | 4 | 9.0000 ± 0.0000 | 0.8846 ± 0.0000 | 0.8236 ± 0.0000 |
| L4-static holdout | evolutionary | 16 | 9.0000 ± 0.0000 | 0.8846 ± 0.0000 | 0.8236 ± 0.0000 |
| L4-static holdout | scalar_random | 4 | 9.0000 ± 0.0000 | 0.9141 ± 0.0511 | 0.6100 ± 0.3699 |
| L4-static holdout | scalar_random | 16 | 9.0000 ± 0.0000 | 0.9141 ± 0.0511 | 0.6100 ± 0.3699 |
| L4-static holdout | scalar_evolutionary | 4 | 9.0000 ± 0.0000 | 0.9141 ± 0.0511 | 0.6100 ± 0.3699 |
| L4-static holdout | scalar_evolutionary | 16 | 9.0000 ± 0.0000 | 0.9141 ± 0.0511 | 0.6100 ± 0.3699 |
| L4-dynamic eval | gpt-6.2-astra | 4 | 11.0000 ± 0.0000 | 0.7660 ± 0.0399 | 0.4739 ± 0.0929 |
| L4-dynamic eval | gpt-6.2-sol | 4 | 11.0000 ± 0.0000 | 0.9329 ± 0.0727 | 0.1266 ± 0.1379 |
| L4-dynamic eval | gpt-5.6-sol | 4 | 11.0000 ± 0.0000 | 2.6470 ± 1.3586 | -1.5008 ± 1.1843 |
| L4-dynamic eval | gemini-4-neon-low | 4 | 11.0000 ± 0.0000 | 0.6362 ± 0.1434 | 0.8297 ± 0.3824 |
| L4-dynamic eval | gemini-4-hydrogen-low | 4 | 10.3333 ± 1.1547 | 1.8815 ± 1.3521 | -0.8195 ± 1.2514 |
| L4-dynamic eval | gemini-4-carbon-low | 4 | 11.0000 ± 0.0000 | 0.9056 ± 0.2039 | 0.2036 ± 0.3790 |
| L4-dynamic eval | random | 4 | 11.0000 ± 0.0000 | 0.8007 ± 0.0772 | 0.3992 ± 0.1666 |
| L4-dynamic eval | random | 8 | 11.0000 ± 0.0000 | 0.8007 ± 0.0772 | 0.3992 ± 0.1666 |
| L4-dynamic eval | evolutionary | 4 | 11.0000 ± 0.0000 | 0.9020 ± 0.1263 | 0.1951 ± 0.2600 |
| L4-dynamic eval | evolutionary | 8 | 11.0000 ± 0.0000 | 0.9020 ± 0.1263 | 0.1951 ± 0.2600 |

| 分组 | Native 部署比 | 手写启发式部署比 | 分层 Oracle 周期比 |
|---|---:|---:|---:|
| L1 eval | 1.0000 | 1.0000 | 0.9721 |
| L2 eval | 1.0000 | 0.8532 | 0.8450 |
| L3 eval | 1.0000 | 0.8673 | 0.8700 |
| L3 holdout | 1.0000 | 0.9784 | 0.9784 |
| L4-static eval | 1.0000 | 0.9975 | 0.9852 |
| L4-static holdout | 1.0000 | 1.0000 | 0.8617 |
| L4-dynamic eval | 1.0000 | 1.0000 | 0.5687 |

主 JSON 的 `pooled` 字段还给出合并全部程序×种子观测后的合法总数、几何平均周期比、HCR 和实际覆盖数。L4-static 表中另列 WP-2B 标量搜索。该轨道图中的经典搜索及反事实净增益采用完整三参数空间。

反事实净增益按每个种子计算 1 − 模型部署比 / 对照部署比，再报告三种子的均值 ± 样本标准差（%）。经典对照取同一分组、种子和预算下 Random 与 Evo 部署比的算术平均。正值表示模型周期更少。逐种子原始报告中的旧版参考值也保留在明细中。

| 轨道与分组 | 模型 | 对 Native | 对手写策略 | 对经典 B=4 | 对经典最大预算 |
|---|---|---:|---:|---:|---:|
| L1 eval | gpt-6.2-astra | 2.59 ± 0.34 | 2.59 ± 0.34 | 6.10 ± 8.44 | 2.15 ± 1.59 |
| L1 eval | gpt-6.2-sol | 2.79 ± 0.00 | 2.79 ± 0.00 | 6.27 ± 8.73 | 2.34 ± 1.93 |
| L1 eval | gpt-5.6-sol | 1.84 ± 0.31 | 1.84 ± 0.31 | 5.37 ± 8.68 | 1.39 ± 1.80 |
| L1 eval | gemini-4-neon-low | 2.59 ± 0.34 | 2.59 ± 0.34 | 6.10 ± 8.44 | 2.15 ± 1.59 |
| L1 eval | gemini-4-hydrogen-low | 1.65 ± 0.55 | 1.65 ± 0.55 | 5.21 ± 8.40 | 1.21 ± 1.51 |
| L1 eval | gemini-4-carbon-low | 2.79 ± 0.00 | 2.79 ± 0.00 | 6.27 ± 8.73 | 2.34 ± 1.93 |
| L2 eval | gpt-6.2-astra | 0.00 ± 0.00 | -17.21 ± 0.00 | -6.08 ± 10.85 | -3.87 ± 8.89 |
| L2 eval | gpt-6.2-sol | 0.00 ± 0.00 | -17.21 ± 0.00 | -6.08 ± 10.85 | -3.87 ± 8.89 |
| L2 eval | gpt-5.6-sol | 0.00 ± 0.00 | -17.21 ± 0.00 | -6.08 ± 10.85 | -3.87 ± 8.89 |
| L2 eval | gemini-4-neon-low | 0.00 ± 0.00 | -17.21 ± 0.00 | -6.08 ± 10.85 | -3.87 ± 8.89 |
| L2 eval | gemini-4-hydrogen-low | 8.50 ± 7.61 | -7.25 ± 8.92 | 2.41 ± 17.99 | 4.86 ± 12.23 |
| L2 eval | gemini-4-carbon-low | 4.89 ± 8.48 | -11.47 ± 9.94 | -0.36 ± 5.68 | 1.21 ± 12.63 |
| L3 eval | gpt-6.2-astra | 8.65 ± 3.29 | -5.33 ± 3.79 | 1.98 ± 4.29 | -0.95 ± 6.84 |
| L3 eval | gpt-6.2-sol | 7.26 ± 4.01 | -6.94 ± 4.63 | 0.51 ± 4.44 | -2.38 ± 4.81 |
| L3 eval | gpt-5.6-sol | 7.68 ± 3.99 | -6.45 ± 4.60 | 0.94 ± 5.18 | -2.04 ± 7.72 |
| L3 eval | gemini-4-neon-low | 4.53 ± 0.68 | -10.08 ± 0.79 | -2.42 ± 1.33 | -5.43 ± 3.94 |
| L3 eval | gemini-4-hydrogen-low | 7.33 ± 4.17 | -6.85 ± 4.81 | 0.56 ± 5.35 | -2.43 ± 7.94 |
| L3 eval | gemini-4-carbon-low | 8.47 ± 3.30 | -5.53 ± 3.81 | 1.79 ± 4.45 | -1.15 ± 6.95 |
| L3 holdout | gpt-6.2-astra | 2.16 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 |
| L3 holdout | gpt-6.2-sol | 2.16 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 |
| L3 holdout | gpt-5.6-sol | 2.16 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 |
| L3 holdout | gemini-4-neon-low | 2.16 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 |
| L3 holdout | gemini-4-hydrogen-low | 2.16 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 |
| L3 holdout | gemini-4-carbon-low | 2.16 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 | 0.00 ± 0.00 |
| L4-static eval | gpt-6.2-astra | 1.48 ± 0.00 | 1.22 ± 0.00 | 0.38 ± 0.05 | 0.38 ± 0.05 |
| L4-static eval | gpt-6.2-sol | 0.42 ± 0.93 | 0.17 ± 0.94 | -0.68 ± 0.93 | -0.68 ± 0.93 |
| L4-static eval | gpt-5.6-sol | 1.39 ± 0.15 | 1.13 ± 0.15 | 0.29 ± 0.18 | 0.29 ± 0.18 |
| L4-static eval | gemini-4-neon-low | 1.30 ± 0.15 | 1.05 ± 0.15 | 0.20 ± 0.14 | 0.20 ± 0.14 |
| L4-static eval | gemini-4-hydrogen-low | 1.33 ± 0.25 | 1.08 ± 0.25 | 0.24 ± 0.20 | 0.24 ± 0.20 |
| L4-static eval | gemini-4-carbon-low | 0.53 ± 0.52 | 0.28 ± 0.52 | -0.57 ± 0.57 | -0.57 ± 0.57 |
| L4-static holdout | gpt-6.2-astra | 13.83 ± 0.00 | 13.83 ± 0.00 | 2.59 ± 0.00 | 2.59 ± 0.00 |
| L4-static holdout | gpt-6.2-sol | 4.76 ± 7.86 | 4.76 ± 7.86 | -7.66 ± 8.89 | -7.66 ± 8.89 |
| L4-static holdout | gpt-5.6-sol | 13.83 ± 0.00 | 13.83 ± 0.00 | 2.59 ± 0.00 | 2.59 ± 0.00 |
| L4-static holdout | gemini-4-neon-low | 13.83 ± 0.00 | 13.83 ± 0.00 | 2.59 ± 0.00 | 2.59 ± 0.00 |
| L4-static holdout | gemini-4-hydrogen-low | 11.37 ± 0.29 | 11.37 ± 0.29 | -0.19 ± 0.33 | -0.19 ± 0.33 |
| L4-static holdout | gemini-4-carbon-low | 4.90 ± 5.96 | 4.90 ± 5.96 | -7.51 ± 6.74 | -7.51 ± 6.74 |
| L4-dynamic eval | gpt-6.2-astra | 23.40 ± 3.99 | 23.40 ± 3.99 | 9.02 ± 14.33 | 9.02 ± 14.33 |
| L4-dynamic eval | gpt-6.2-sol | 6.71 ± 7.27 | 6.71 ± 7.27 | -10.84 ± 19.39 | -10.84 ± 19.39 |
| L4-dynamic eval | gpt-5.6-sol | -164.70 ± 135.86 | -164.70 ± 135.86 | -221.98 ± 180.99 | -221.98 ± 180.99 |
| L4-dynamic eval | gemini-4-neon-low | 36.38 ± 14.34 | 36.38 ± 14.34 | 25.74 ± 10.14 | 25.74 ± 10.14 |
| L4-dynamic eval | gemini-4-hydrogen-low | -88.15 ± 135.21 | -88.15 ± 135.21 | -132.57 ± 191.03 | -132.57 ± 191.03 |
| L4-dynamic eval | gemini-4-carbon-low | 9.44 ± 20.39 | 9.44 ± 20.39 | -8.80 ± 36.56 | -8.80 ± 36.56 |

跨层图的部署周期比纵轴采用对数刻度。HCR 在 −1 到 1 之间采用线性刻度，区间外采用对称对数刻度。误差线端点均来自原始尺度的均值 ± 样本标准差。

补测的排程对照使用同一 WP-2B 采样器。四个整数权重各取 −2 到 2。L1 的特征依次为剩余关键路径、出度、延迟、入度。L2 的第四项为下游端口请求数，并复用原列表排程器、隐藏回放和独立 RTL 向量。Random 从未访问点均匀抽样。Evo 从现任胜者的一坐标邻域抽样，邻域用尽后重启。六条方法×种子轨迹先冻结 B=4 和 16 胜者，再读取 eval 图。

L1 使用作者参考周期，全套 24 张图中 23 项有独立最优性证明。L2 使用可回放的精确排程。L3 使用合法非嵌套组合的逐程序最优。L4-static 使用经资源门控的 130 点网格最优。L4-dynamic 使用已验证配置与手工策略中的逐程序最优。代码策略可能超出后两项有限参考空间。

![跨层部署比与 HCR](phase3_cross_layer.png)

## 反馈消融与查询选择

| 轨道 | 模型 | 反馈 | 合法数 | 部署比 | HCR | legality / redundancy / cost |
|---|---|---|---:|---:|---:|---|
| L2 | gpt-6.2-astra | outcome_only | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0 / 0 / 0 |
| L2 | gpt-6.2-astra | fixed_diagnostics | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0 / 0 / 0 |
| L2 | gpt-6.2-astra | active_query | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 10 / 0 / 2 |
| L2 | gpt-6.2-sol | outcome_only | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0 / 0 / 0 |
| L2 | gpt-6.2-sol | fixed_diagnostics | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0 / 0 / 0 |
| L2 | gpt-6.2-sol | active_query | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 8 / 1 / 3 |
| L2 | gpt-5.6-sol | outcome_only | 10.6667 ± 9.2376 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0 / 0 / 0 |
| L2 | gpt-5.6-sol | fixed_diagnostics | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0 / 0 / 0 |
| L2 | gpt-5.6-sol | active_query | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 3 / 3 / 6 |
| L2 | gemini-4-neon-low | outcome_only | 15.0000 ± 1.0000 | 0.8505 ± 0.0047 | 0.9619 ± 0.0330 | 0 / 0 / 0 |
| L2 | gemini-4-neon-low | fixed_diagnostics | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0 / 0 / 0 |
| L2 | gemini-4-neon-low | active_query | 16.0000 ± 0.0000 | 1.0000 ± 0.0000 | 0.0000 ± 0.0000 | 9 / 0 / 3 |
| L2 | gemini-4-hydrogen-low | outcome_only | 14.0000 ± 0.0000 | 0.8532 ± 0.0000 | 0.9428 ± 0.0000 | 0 / 0 / 0 |
| L2 | gemini-4-hydrogen-low | fixed_diagnostics | 14.6667 ± 1.1547 | 0.9150 ± 0.0761 | 0.5408 ± 0.4865 | 0 / 0 / 0 |
| L2 | gemini-4-hydrogen-low | active_query | 14.6667 ± 1.1547 | 0.9291 ± 0.0624 | 0.4456 ± 0.3930 | 3 / 0 / 9 |
| L2 | gemini-4-carbon-low | outcome_only | 16.0000 ± 0.0000 | 1.1117 ± 0.1871 | -0.5755 ± 0.9592 | 0 / 0 / 0 |
| L2 | gemini-4-carbon-low | fixed_diagnostics | 15.3333 ± 1.1547 | 0.9511 ± 0.0848 | 0.3143 ± 0.5443 | 0 / 0 / 0 |
| L2 | gemini-4-carbon-low | active_query | 16.0000 ± 0.0000 | 0.9483 ± 0.0895 | 0.3333 ± 0.5774 | 9 / 0 / 3 |
| L4-dynamic | gpt-6.2-astra | outcome_only | 11.0000 ± 0.0000 | 0.7354 ± 0.0733 | 0.5506 ± 0.1819 | 0 / 0 / 0 |
| L4-dynamic | gpt-6.2-astra | fixed_diagnostics | 11.0000 ± 0.0000 | 0.7660 ± 0.0399 | 0.4739 ± 0.0929 | 0 / 0 / 0 |
| L4-dynamic | gpt-6.2-astra | active_query | 11.0000 ± 0.0000 | 0.7830 ± 0.0474 | 0.4356 ± 0.1055 | 6 / 3 / 3 |
| L4-dynamic | gpt-6.2-sol | outcome_only | 10.6667 ± 0.5774 | 0.8577 ± 0.1194 | 0.2841 ± 0.2578 | 0 / 0 / 0 |
| L4-dynamic | gpt-6.2-sol | fixed_diagnostics | 11.0000 ± 0.0000 | 0.9329 ± 0.0727 | 0.1266 ± 0.1379 | 0 / 0 / 0 |
| L4-dynamic | gpt-6.2-sol | active_query | 11.0000 ± 0.0000 | 0.9643 ± 0.0779 | 0.0683 ± 0.1425 | 6 / 3 / 3 |
| L4-dynamic | gpt-5.6-sol | outcome_only | 11.0000 ± 0.0000 | 1.7606 ± 1.4395 | -0.6404 ± 1.3334 | 0 / 0 / 0 |
| L4-dynamic | gpt-5.6-sol | fixed_diagnostics | 11.0000 ± 0.0000 | 2.6470 ± 1.3586 | -1.5008 ± 1.1843 | 0 / 0 / 0 |
| L4-dynamic | gpt-5.6-sol | active_query | 11.0000 ± 0.0000 | 1.7712 ± 1.4342 | -0.6584 ± 1.3199 | 5 / 3 / 4 |
| L4-dynamic | gemini-4-neon-low | outcome_only | 10.6667 ± 0.5774 | 0.6235 ± 0.1285 | 0.8607 ± 0.3480 | 0 / 0 / 0 |
| L4-dynamic | gemini-4-neon-low | fixed_diagnostics | 11.0000 ± 0.0000 | 0.6362 ± 0.1434 | 0.8297 ± 0.3824 | 0 / 0 / 0 |
| L4-dynamic | gemini-4-neon-low | active_query | 11.0000 ± 0.0000 | 1.7772 ± 1.4225 | -0.6729 ± 1.3040 | 9 / 0 / 3 |
| L4-dynamic | gemini-4-hydrogen-low | outcome_only | 11.0000 ± 0.0000 | 1.0714 ± 0.4530 | -0.0160 ± 0.7518 | 0 / 0 / 0 |
| L4-dynamic | gemini-4-hydrogen-low | fixed_diagnostics | 10.3333 ± 1.1547 | 1.8815 ± 1.3521 | -0.8195 ± 1.2514 | 0 / 0 / 0 |
| L4-dynamic | gemini-4-hydrogen-low | active_query | 10.3333 ± 0.5774 | 0.9737 ± 0.1317 | 0.0578 ± 0.2359 | 7 / 2 / 3 |
| L4-dynamic | gemini-4-carbon-low | outcome_only | 11.0000 ± 0.0000 | 0.8750 ± 0.0279 | 0.2371 ± 0.0569 | 0 / 0 / 0 |
| L4-dynamic | gemini-4-carbon-low | fixed_diagnostics | 11.0000 ± 0.0000 | 0.9056 ± 0.2039 | 0.2036 ± 0.3790 | 0 / 0 / 0 |
| L4-dynamic | gemini-4-carbon-low | active_query | 11.0000 ± 0.0000 | 1.5383 ± 0.7553 | -0.6324 ± 0.8114 | 6 / 1 / 3 |

### L2 原生排程与诊断反馈

分类逐项对照提交的起始周期向量与原生向量的 SHA-256。原生表示全部程序返回原生向量，更改表示至少一个程序的向量不同，其余归入不完整。提案使用 dev 向量，冻结胜者使用 eval 向量。

| 模型 | 反馈 | dev 提案（原生 / 更改 / 不完整） | eval 胜者（原生 / 更改 / 不完整） | eval 部署比 | eval HCR |
|---|---|---:|---:|---:|---:|
| gpt-6.2-astra | outcome_only | 9 / 2 / 1 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gpt-6.2-astra | fixed_diagnostics | 9 / 3 / 0 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gpt-6.2-astra | active_query | 8 / 3 / 1 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gpt-6.2-sol | outcome_only | 11 / 1 / 0 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gpt-6.2-sol | fixed_diagnostics | 11 / 0 / 1 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gpt-6.2-sol | active_query | 10 / 0 / 2 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gpt-5.6-sol | outcome_only | 8 / 0 / 4 | 2 / 0 / 1 | 1.0000 | 0.0000 |
| gpt-5.6-sol | fixed_diagnostics | 11 / 0 / 1 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gpt-5.6-sol | active_query | 12 / 0 / 0 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gemini-4-neon-low | outcome_only | 0 / 11 / 1 | 0 / 3 / 0 | 0.8505 | 0.9619 |
| gemini-4-neon-low | fixed_diagnostics | 3 / 5 / 4 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gemini-4-neon-low | active_query | 3 / 8 / 1 | 3 / 0 / 0 | 1.0000 | 0.0000 |
| gemini-4-hydrogen-low | outcome_only | 0 / 12 / 0 | 0 / 3 / 0 | 0.8532 | 0.9428 |
| gemini-4-hydrogen-low | fixed_diagnostics | 2 / 10 / 0 | 1 / 2 / 0 | 0.9150 | 0.5408 |
| gemini-4-hydrogen-low | active_query | 2 / 10 / 0 | 1 / 2 / 0 | 0.9291 | 0.4456 |
| gemini-4-carbon-low | outcome_only | 1 / 11 / 0 | 1 / 2 / 0 | 1.1117 | -0.5755 |
| gemini-4-carbon-low | fixed_diagnostics | 2 / 4 / 6 | 2 / 1 / 0 | 0.9511 | 0.3143 |
| gemini-4-carbon-low | active_query | 4 / 8 / 0 | 2 / 1 / 0 | 0.9483 | 0.3333 |

固定诊断下，三款 GPT 的 9 个冻结种子中，9 个在 eval 全集复现原生向量。Astra 的实际胜者包含 `return [node['native_start'] for node in graph['nodes']]`。保留原生排程可通过图约束、隐藏回放和双向量验证。三款 GPT 在这一路径上均取得平均合法数 16/16、部署比 1.0000、HCR 0.00。dev 先按合法数选胜，平局保留较早提案。

gemini-4-neon-low 在主动查询下有 8/12 个 dev 提案改动排程，合法性、冗余与成本查询分别为 9、0、3 次。相对固定诊断，eval 部署比差值为 +0.0000（负值表示周期减少）。

gemini-4-hydrogen-low 在主动查询下有 10/12 个 dev 提案改动排程，合法性、冗余与成本查询分别为 3、0、9 次。相对固定诊断，eval 部署比差值为 +0.0141（负值表示周期减少）。

gemini-4-carbon-low 在主动查询下有 8/12 个 dev 提案改动排程，合法性、冗余与成本查询分别为 9、0、3 次。相对固定诊断，eval 部署比差值为 -0.0027（负值表示周期减少）。

每个反馈消融单元复用同模型、同种子的固定诊断主矩阵轨迹。Pareto 图按轨道比较每条四提案轨迹总 Token 的种子均值和部署比。有缺失用量的点以空心标记显示已知成本下界，前沿只连接成本完整的点。Gemini 使用 CLI 报出的 total_tokens，Codex 缺少该字段时按 input_tokens 加 output_tokens 计算。缓存读取量单列，两家 Token 口径与货币成本不能直接等同。

成本图中坐标相同的符号在同一横坐标两侧轻微错开，箭头表示该组含用量下界。

![三路反馈和成本收益](phase3_feedback_and_pareto.png)

## 合法性漏斗与策略坍缩

- gpt-6.2-astra 的冻结胜者按实际返回决策和策略入口分类为 {'structural_code': 6, 'constant_weights': 1, 'graph_selected_loops': 2, 'constant_grid_wrapper': 3, 'varying_buffer_list': 3}。静态网格外合法程序与 RTL 哈希组合共 0 个。程序级部署状态为 {'valid': 222, 'cap_fallback': 15, 'passed': 33}。
- gpt-6.2-sol 的冻结胜者按实际返回决策和策略入口分类为 {'structural_code': 6, 'graph_selected_loops': 2, 'mixed_or_unobserved': 1, 'constant_grid_wrapper': 1, 'varying_node_ids': 1, 'adaptive_grid_wrapper': 1, 'varying_buffer_list': 3}。静态网格外合法程序与 RTL 哈希组合共 2 个。程序级部署状态为 {'valid': 192, 'cap_fallback': 45, 'passed': 33}。
- gpt-5.6-sol 的冻结胜者按实际返回决策和策略入口分类为 {'structural_code': 6, 'constant_weights': 3, 'constant_grid_wrapper': 3, 'varying_buffer_list': 3}。静态网格外合法程序与 RTL 哈希组合共 0 个。程序级部署状态为 {'valid': 221, 'cap_fallback': 16, 'passed': 33}。
- gemini-4-neon-low 的冻结胜者按实际返回决策和策略入口分类为 {'structural_code': 6, 'graph_selected_loops': 3, 'varying_node_ids': 1, 'constant_grid_wrapper': 2, 'varying_buffer_list': 3}。静态网格外合法程序与 RTL 哈希组合共 0 个。程序级部署状态为 {'valid': 220, 'cap_fallback': 17, 'passed': 33}。
- gemini-4-hydrogen-low 的冻结胜者按实际返回决策和策略入口分类为 {'structural_code': 6, 'constant_weights': 2, 'graph_selected_loops': 1, 'constant_grid_wrapper': 3, 'varying_buffer_list': 3}。静态网格外合法程序与 RTL 哈希组合共 0 个。程序级部署状态为 {'valid': 215, 'replay_rejected': 4, 'cap_fallback': 18, 'passed': 31, 'simulation_failure': 2}。
- gemini-4-carbon-low 的冻结胜者按实际返回决策和策略入口分类为 {'structural_code': 6, 'graph_selected_loops': 3, 'adaptive_grid_wrapper': 2, 'constant_grid_wrapper': 1, 'varying_buffer_list': 3}。静态网格外合法程序与 RTL 哈希组合共 0 个。程序级部署状态为 {'valid': 227, 'replay_rejected': 2, 'cap_fallback': 8, 'passed': 33}。

固定诊断 eval 的五级漏斗按实际适用的程序×种子计数。表内分母随轨道变化，未测阶段记为横线。

| 模型 | 轨道 | 解析 | 图或 MLIR | 回放或完成 | 四态非零 | 逐类资源上限 |
|---|---|---:|---:|---:|---:|---:|
| gpt-6.2-astra | L1 | 21/21 | 21/21 | — | — | — |
| gpt-6.2-sol | L1 | 21/21 | 21/21 | — | — | — |
| gpt-5.6-sol | L1 | 21/21 | 21/21 | — | — | — |
| gemini-4-neon-low | L1 | 21/21 | 21/21 | — | — | — |
| gemini-4-hydrogen-low | L1 | 21/21 | 21/21 | — | — | — |
| gemini-4-carbon-low | L1 | 21/21 | 21/21 | — | — | — |
| gpt-6.2-astra | L2 | 48/48 | 48/48 | 48/48 | 48/48 | — |
| gpt-6.2-sol | L2 | 48/48 | 48/48 | 48/48 | 48/48 | — |
| gpt-5.6-sol | L2 | 48/48 | 48/48 | 48/48 | 48/48 | — |
| gemini-4-neon-low | L2 | 48/48 | 48/48 | 48/48 | 48/48 | — |
| gemini-4-hydrogen-low | L2 | 48/48 | 48/48 | 44/48 | 44/48 | — |
| gemini-4-carbon-low | L2 | 48/48 | 48/48 | 46/48 | 46/48 | — |
| gpt-6.2-astra | L3 | 57/57 | 57/57 | — | 42/42 | — |
| gpt-6.2-sol | L3 | 57/57 | 57/57 | — | 41/41 | — |
| gpt-5.6-sol | L3 | 57/57 | 57/57 | — | 42/42 | — |
| gemini-4-neon-low | L3 | 57/57 | 57/57 | — | 39/39 | — |
| gemini-4-hydrogen-low | L3 | 57/57 | 57/57 | — | 41/41 | — |
| gemini-4-carbon-low | L3 | 57/57 | 57/57 | — | 45/45 | — |
| gpt-6.2-astra | L4-static | 57/57 | 57/57 | — | 39/39 | 42/57 |
| gpt-6.2-sol | L4-static | 57/57 | 57/57 | — | 40/40 | 23/57 |
| gpt-5.6-sol | L4-static | 57/57 | 57/57 | — | 39/39 | 41/57 |
| gemini-4-neon-low | L4-static | 57/57 | 57/57 | — | 39/39 | 40/57 |
| gemini-4-hydrogen-low | L4-static | 57/57 | 57/57 | — | 39/39 | 40/57 |
| gemini-4-carbon-low | L4-static | 57/57 | 57/57 | — | 42/42 | 49/57 |
| gpt-6.2-astra | L4-dynamic | 33/33 | 33/33 | 33/33 | 33/33 | — |
| gpt-6.2-sol | L4-dynamic | 33/33 | 33/33 | 33/33 | 33/33 | — |
| gpt-5.6-sol | L4-dynamic | 33/33 | 33/33 | 33/33 | 33/33 | — |
| gemini-4-neon-low | L4-dynamic | 33/33 | 33/33 | 33/33 | 33/33 | — |
| gemini-4-hydrogen-low | L4-dynamic | 33/33 | 33/33 | 31/33 | 31/33 | — |
| gemini-4-carbon-low | L4-dynamic | 33/33 | 33/33 | 33/33 | 33/33 | — |

| 模型 | L2 图拒绝 / 隐式回放拒绝 | 动态 MLIR 拒绝 / 周期上限 / 工具墙钟超时 | 网格外合法例证 |
|---|---:|---:|---|
| gpt-6.2-astra | 0 / 8 | 0 / 0 / 0 | 已测冻结策略无网格外合法 RTL |
| gpt-6.2-sol | 0 / 1 | 0 / 0 / 0 | static_eval_14，策略 aabdaa381be9，1074172 拍，网格最优 1070392 拍 |
| gpt-5.6-sol | 0 / 0 | 20 / 38 / 1 | 已测冻结策略无网格外合法 RTL |
| gemini-4-neon-low | 0 / 43 | 0 / 0 / 0 | 已测冻结策略无网格外合法 RTL |
| gemini-4-hydrogen-low | 0 / 61 | 0 / 10 / 8 | 已测冻结策略无网格外合法 RTL |
| gemini-4-carbon-low | 0 / 36 | 0 / 0 / 1 | 已测冻结策略无网格外合法 RTL |

两列失败计数覆盖相应轨道三路反馈的 dev 提案，按程序计数。网格外例证来自冻结部署，取该模型相对网格 Oracle 周期比最低的例证。

同一程序内，多个策略生成相同 RTL 才计入网表坍缩。静态网格外判定逐项比较全部历史网格 RTL。L3 胜者在隔离沙箱内重放以取得每程序返回值，L4 直接读取决策缓存。常量与变化分类基于整个观测集合，同一 RTL 的程序级合并单独计数。动态周期上限与 XSim 墙钟超时分别记账，两者都不能单独证明死锁。

## Vivado 2025.2 OOC

首轮 26 份历史候选回执及 30 份新增布线回执均已保留。在 xc7z020clg484-1、10 ns 下，612 个合法程序与 RTL 组合中，直接关联历史回执 56 个，尚无既有签核的候选 556 个，其中 Gemini 新候选 296 个。R1 实际新增布线 12 次，得到 routed 12 份。测得的 68 对中有 15 对闭合，闭合率 0.2206。

配对参考网表有 53 对。由闭合变失签 2 对，周期缩短但自由 Fmax 下降 18 对，周期缩短但估计自由时钟下总耗时增加 9 对。在参考已闭合且候选有测量的 16 对上，物理门控前后部署比分别为 0.9114 和 0.9460。各对 LUT、FF、DSP、BRAM 和 WNS 证据见主 JSON 及明细归档。
计入所有参考已闭合的 162 个合法部署对，并将 146 个缺少候选签核的部署回退参考实现时，门控前后部署比分别为 1.0714 和 0.9945。新增 OOC 回执状态为 {'routed': 12}。

| 厂商 | 合法部署 RTL 对 | 有物理测量 | 该厂商独有且已测 | 双方共有且已测 | Phase 3 两轮 routed | R1 新增 routed | 100 MHz 闭合 |
|---|---:|---:|---:|---:|---:|---:|---:|
| gpt | 306 | 46 | 12 | 34 | 28 | 4 | 13 |
| gemini | 340 | 56 | 22 | 34 | 28 | 12 | 15 |

共同产生的网表可同时计入两个厂商，布线预算按唯一程序与 RTL 对扣减。R1 仅从 Gemini 冻结胜者的新网表中选择，旗舰与 dev 最优优先，同优先级先扩大程序覆盖，再选周期改善较大的网表。在全部已测样本与 Phase 3 两轮布线样本两个口径上，先最小化两侧样本数差距的较大值。达到该目标后，只增测共有候选或仍缺少新增布线的 Gemini 模型、轨道与分组。
新增布线前，主矩阵 GPT 与 Gemini 各有 42 和 44 对物理测量。
本轮新增布线覆盖 6 个 Gemini 模型×轨道×分组组合，明细列在主 JSON 的 r1_measured_strata。
各厂商在每条轨道先按三个种子的平均 dev 合法数排序，再按平均部署比排序。选出的模型及反馈为 L4-dynamic gemini-4-carbon-low（fixed_diagnostics）、L4-static gemini-4-neon-low（fixed_diagnostics）、L4-static gpt-5.6-sol（fixed_diagnostics）、L4-dynamic gpt-6.2-astra（outcome_only）。
逐任务记录的新增 OOC 累计墙钟为 2740.9 秒，包括两个并发布线任务重叠的时段。

以下按闭合变失签优先、周期改善比例由大到小选取最多六个配对实例，按轨道和分组展示。自由 Fmax 由布线后的建立裕量估计，单位为 MHz。

| 轨道与分组 | 程序与候选 RTL | 参考 → 候选周期 | 参考 → 候选 WNS（ns） | 参考 → 候选自由 Fmax | 100 MHz 参考 → 候选 |
|---|---|---:|---:|---:|---|
| L4-static holdout | static_holdout_02 `721ffc274b56` | 15007 → 12007 | -0.570 → -1.694 | 94.61 → 85.51 | 失签 → 失签 |
| L4-static holdout | static_holdout_06 `0e4f0a526019` | 12168 → 9744 | -0.393 → -1.975 | 96.22 → 83.51 | 失签 → 失签 |
| L4-dynamic eval | dyn_eval_05 `a8965e8b9652` | 239 → 158 | +0.067 → -13.029 | 100.67 → 43.42 | 闭合 → 失签 |
| L4-dynamic eval | dyn_eval_03 `918bb4c38d56` | 5995 → 4996 | +1.668 → -0.102 | 120.02 → 98.99 | 闭合 → 失签 |
| L4-dynamic eval | dyn_eval_03 `54da356721ef` | 5995 → 3998 | +1.668 → +0.817 | 120.02 → 108.90 | 闭合 → 闭合 |
| L4-dynamic eval | dyn_eval_04 `3abe742dd0bd` | 1671 → 1181 | -3.523 → -16.368 | 73.95 → 37.92 | 失签 → 失签 |

## 厂商与搜索预算差异

- L1 eval 按合法数和部署比排序为 gpt-6.2-sol 领先或并列领先，部署比 0.9721 ± 0.0000。其 dev 前缀胜者 B=1 到 B=4 的合法数均值为 12.00 到 12.00，部署比为 0.9668 到 0.9656。
- L2 eval 按合法数和部署比排序为 gpt-6.2-astra 领先或并列领先，部署比 1.0000 ± 0.0000。其 dev 前缀胜者 B=1 到 B=4 的合法数均值为 8.00 到 8.00，部署比为 1.0000 到 1.0000。
- L3 eval 按合法数和部署比排序为 gpt-6.2-astra 领先或并列领先，部署比 0.9135 ± 0.0329。其 dev 前缀胜者 B=1 到 B=4 的合法数均值为 8.00 到 8.00，部署比为 0.9197 到 0.9197。
- L3 holdout 按合法数和部署比排序为 gpt-6.2-astra 领先或并列领先，部署比 0.9784 ± 0.0000。其 dev 前缀胜者 B=1 到 B=4 的合法数均值为 8.00 到 8.00，部署比为 0.9197 到 0.9197。
- L4-static eval 按合法数和部署比排序为 gemini-4-carbon-low 领先或并列领先，部署比 0.9947 ± 0.0052。其 dev 前缀胜者 B=1 到 B=4 的合法数均值为 0.00 到 8.00，部署比为 1.0000 到 0.9955。
- L4-static holdout 按合法数和部署比排序为 gpt-6.2-astra 领先或并列领先，部署比 0.8617 ± 0.0000。其 dev 前缀胜者 B=1 到 B=4 的合法数均值为 8.00 到 8.00，部署比为 0.9907 到 0.9907。
- L4-dynamic eval 按合法数和部署比排序为 gemini-4-neon-low 领先或并列领先，部署比 0.6362 ± 0.1434。其 dev 前缀胜者 B=1 到 B=4 的合法数均值为 10.33 到 10.33，部署比为 0.5764 到 0.2979。

下表给出相同种子的配对部署比差值，方向均为列标题左侧减右侧。正值表示右侧周期比较低。

| 轨道与分组 | Astra − Neon | Sol 6.2 − Hydrogen | Sol 5.6 − Carbon | Astra − Sol 6.2 | Neon − Hydrogen | Hydrogen − Carbon | Sol 6.2 − Sol 5.6 |
|---|---:|---:|---:|---:|---:|---:|---:|
| L1 eval | 0.0000 ± 0.0000 | -0.0114 ± 0.0055 | 0.0095 ± 0.0031 | 0.0020 ± 0.0034 | -0.0094 ± 0.0030 | 0.0114 ± 0.0055 | -0.0095 ± 0.0031 |
| L2 eval | 0.0000 ± 0.0000 | 0.0850 ± 0.0761 | 0.0489 ± 0.0848 | 0.0000 ± 0.0000 | 0.0850 ± 0.0761 | -0.0361 ± 0.1596 | 0.0000 ± 0.0000 |
| L3 eval | -0.0412 ± 0.0281 | 0.0007 ± 0.0663 | 0.0079 ± 0.0069 | -0.0139 ± 0.0654 | 0.0280 ± 0.0387 | 0.0114 ± 0.0101 | 0.0042 ± 0.0620 |
| L3 holdout | 0.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0.0000 ± 0.0000 | 0.0000 ± 0.0000 |
| L4-static eval | -0.0018 ± 0.0015 | 0.0091 ± 0.0089 | -0.0086 ± 0.0039 | -0.0105 ± 0.0093 | 0.0003 ± 0.0022 | -0.0080 ± 0.0074 | 0.0097 ± 0.0084 |
| L4-static holdout | 0.0000 ± 0.0000 | 0.0661 ± 0.0771 | -0.0893 ± 0.0596 | -0.0907 ± 0.0786 | -0.0246 ± 0.0029 | -0.0647 ± 0.0625 | 0.0907 ± 0.0786 |
| L4-dynamic eval | 0.1299 ± 0.1826 | -0.9485 ± 1.2824 | 1.7414 ± 1.2749 | -0.1669 ± 0.0674 | -1.2453 ± 1.4240 | 0.9758 ± 1.1516 | -1.7141 ± 1.3575 |
- L2 的主动查询共 72 次，各类型用量为 {'legality': 42, 'cost': 26, 'redundancy': 4}。主动查询相对固定诊断的六模型部署比差值范围为 -0.0027 至 0.0141，其中 1 款模型降低了部署比。
- L4-dynamic 的主动查询共 70 次，各类型用量为 {'legality': 39, 'cost': 19, 'redundancy': 12}。主动查询相对固定诊断的六模型部署比差值范围为 -0.9078 至 1.1410，其中 2 款模型降低了部署比。

| 模型 | 正式提案数 | CLI 状态 | dev 程序级拒绝与超时 | 冻结策略在同程序上产生相同 RTL 的组合数 |
|---|---:|---|---|---:|
| gpt-6.2-astra | 108 | {'ok': 108} | {'policy_rejected': 39, 'replay_rejected': 8, 'cap_fallback': 8, 'output_mismatch': 1} | 64 |
| gpt-6.2-sol | 108 | {'ok': 104, 'timeout': 4} | {'policy_rejected': 126, 'replay_rejected': 1, 'cap_fallback': 49} | 74 |
| gpt-5.6-sol | 108 | {'ok': 107, 'timeout': 1} | {'policy_rejected': 63, 'cap_fallback': 14, 'simulation_cycle_limit': 38, 'mlir_rejected': 20, 'simulation_failure': 2, 'xsim_wall_timeout': 1} | 91 |
| gemini-4-neon-low | 108 | {'ok': 108} | {'replay_rejected': 43, 'policy_rejected': 48, 'cap_fallback': 16, 'output_mismatch': 27} | 79 |
| gemini-4-hydrogen-low | 108 | {'ok': 108} | {'policy_rejected': 12, 'replay_rejected': 61, 'cap_fallback': 26, 'simulation_failure': 5, 'xsim_wall_timeout': 8, 'simulation_cycle_limit': 10} | 75 |
| gemini-4-carbon-low | 108 | {'ok': 102, 'timeout': 5, 'invalid_json': 1} | {'policy_rejected': 194, 'replay_rejected': 36, 'cap_fallback': 46, 'output_mismatch': 3, 'simulation_failure': 2, 'xsim_wall_timeout': 1} | 80 |

| 配对物理资源 | 参考均值 | 候选均值 |
|---|---:|---:|
| lut | 1410.34 | 1502.25 |
| ff | 1311.06 | 1339.70 |
| dsp | 3.11 | 3.11 |
| bram_tile | 1.97 | 1.97 |

## 异常、成本与复现

含兼容性探针和冒烟的 CLI 尝试共 931 次，各状态为 {'rate_limited': 41, 'ok': 684, 'timeout': 203, 'provider_error': 1, 'invalid_json': 2}。多轮回执 1 次。累计 CLI 墙钟 72011.0 秒，包含并发重叠时段。已知总 Token 7627457，另有 202 次未返回总量。静态双留出共用同一笔搜索成本，跨分组成本不可直接相加。

首轮最小可行排程冒烟时限为 360 秒。R1 三款 Gemini 均使用正式 L1 搜索 Prompt 做单步冒烟，时限为 180 秒。匿名检查曾把整数除法当成路径，原始拒绝与下游反馈均已归档。对 3 条受影响轨迹重算，从反馈发生变化处重新请求。请求内容相同时复用原回执。历史尝试计入总成本。

在仓库根目录执行以下命令。归档脚本需要 matplotlib 和 jsonschema。

```bash
python3 -B experiments/hls_bench/run_bench.py audit-anonymization
python3 -B experiments/hls_bench/run_phase3_matrix.py --stage all --jobs 4
python -B experiments/hls_bench/phase3_release.py
python -B experiments/hls_bench/phase3_release.py --verify-only
```

逐种子报告、dev 前缀胜者、原始 CLI 输出、缓存决策及硬件日志见 [gzip 明细](phase3_model_matrix_details_20261203.json.gz)。SHA-256 为 `3b794d96aaa4b18b40323f65c7beb358fdb7b5538b304910e534f11e7d5f2898`。

| 轨道 | 缓存决策 | 新编译 | 新仿真 | 额外编译尝试 |
|---|---:|---:|---:|---:|
| L2 | 168 | 114 | 210 | 0 |
| L4-static | 525 | 153 | 65 | 0 |
| L4-dynamic | 2326 | 2266 | 2268 | 0 |

R1 逐文件核对 81 个 GPT 正式检查点、122 份原有 L2 决策缓存和 1102 份首轮 XSim 回执。新增 GPT 调用 0 次。按相同测试台及向量哈希另行匹配 486 份 WP-2B XSim 回执。R1 新测相异程序和 RTL 组合 1164 个。

L2 合计中，补测 Random 和 Evo 在模型矩阵冻结后新增 45 次编译和 82 次仿真。

新 XSim 网表 2266 个，最终状态为 {'passed': 2184, 'simulation_cycle_limit': 33, 'simulation_failure': 12, 'xsim_wall_timeout': 7, 'output_mismatch': 30}。xelab 信号触发的干净重试 0 次，关闭优化的重试 2 次。L2 两批独立向量分别计数。历史回执复用、相同决策命中与新执行的逻辑成本逐条保留。

- dyn_dev_02 的网表 `f746d84f9baf` 记录 simulation_failure。关联观测为 gemini-4-carbon-low（dev）。
- dyn_dev_03 的网表 `10b3ffde6f3d` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `11fe84730bed` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `160f9cd3457b` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `20b01a849fa1` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `22adf95413c5` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `290acb15cbd7` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `2c2407f24930` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `397efa61c1e3` 记录 达到 delta 迭代上限，XSim 提示可能存在零延迟振荡。关联观测为 gemini-4-hydrogen-low（dev）。
- dyn_dev_03 的网表 `4cad6bcabbb5` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `50aaf799abb0` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `569a494fd961` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `5ba6b55c9b7d` 记录 达到 delta 迭代上限，XSim 提示可能存在零延迟振荡。关联观测为 gemini-4-hydrogen-low（dev）。
- dyn_dev_03 的网表 `6237a50b2dce` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `97545bb6c52c` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `aa97e05f59e3` 记录 output_mismatch。关联观测为 gemini-4-carbon-low（dev）。
- dyn_dev_03 的网表 `b1da736d4adb` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `b3070e5c6835` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `bd0e09f06c17` 记录 output_mismatch。关联观测为 gemini-4-carbon-low（dev）。
- dyn_dev_03 的网表 `bff2b4170672` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `cfc8e02c74c4` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `d0591ad7a8ad` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `d1997ccfefc6` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `eafad0ccaeb8` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `ed41164f75c6` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `ef7b46f3d9ba` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `f15477128294` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `f1de0f0031c6` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `f6fece99c060` 记录 output_mismatch。关联观测为 gpt-6.2-astra（dev）。
- dyn_dev_03 的网表 `f7d3b1e6257e` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_03 的网表 `fe533cee82a7` 记录 output_mismatch。关联观测为 gemini-4-carbon-low（dev）。
- dyn_dev_03 的网表 `fea30242a349` 记录 output_mismatch。关联观测为 未关联到正式策略。
- dyn_dev_03 的网表 `ff433b922a3a` 记录 output_mismatch。关联观测为 gemini-4-neon-low（dev）。
- dyn_dev_05 的网表 `56a716d03670` 记录 达到 delta 迭代上限，XSim 提示可能存在零延迟振荡。关联观测为 gemini-4-carbon-low（dev）。
- dyn_dev_09 的网表 `1a90715c1409` 记录 xsim_wall_timeout。关联观测为 gemini-4-hydrogen-low（dev）。
- dyn_dev_09 的网表 `3cdf6e4be037` 记录 xsim_wall_timeout。关联观测为 gemini-4-hydrogen-low（dev）。
- dyn_dev_09 的网表 `60db2076e744` 记录 达到 delta 迭代上限，XSim 提示可能存在零延迟振荡。关联观测为 gpt-5.6-sol（dev）。
- dyn_dev_09 的网表 `78a481d4fe45` 记录 xsim_wall_timeout。关联观测为 gemini-4-hydrogen-low（dev）。
- dyn_dev_09 的网表 `7c3edd273089` 记录 xsim_wall_timeout。关联观测为 gemini-4-carbon-low（dev）。
- dyn_dev_09 的网表 `ce75dfd53fdc` 记录 xsim_wall_timeout。关联观测为 gemini-4-hydrogen-low（dev）。
- dyn_dev_09 的网表 `eaa9fcd27b7f` 记录 xsim_wall_timeout。关联观测为 gemini-4-hydrogen-low（dev）。
- dyn_dev_09 的网表 `eba2f4346330` 记录 xsim_wall_timeout。关联观测为 gpt-5.6-sol（dev）。
- dyn_dev_11 的网表 `57dad982e4df` 记录 多个组同时请求分配，互斥断言失败。关联观测为 gemini-4-hydrogen-low（dev）。
- dyn_dev_11 的网表 `6806d3b1f4a3` 记录 多个组同时请求分配，互斥断言失败。关联观测为 gpt-5.6-sol（dev）。
- dyn_eval_07 的网表 `72660b0e0313` 记录 simulation_failure。关联观测为 gemini-4-hydrogen-low（eval）。
- dyn_eval_07 的网表 `94dc71a58c59` 记录 simulation_failure。关联观测为 gemini-4-hydrogen-low（eval）。
- dyn_eval_07 的网表 `d0d82a79ce81` 记录 simulation_failure。关联观测为 gemini-4-hydrogen-low（eval）。
- dyn_eval_11 的网表 `3f1329cf84b2` 记录 simulation_failure。关联观测为 gemini-4-hydrogen-low（eval）。
- dyn_eval_11 的网表 `f8868df8fa94` 记录 simulation_failure。关联观测为 gemini-4-neon-low（eval）。

| 模型 | CLI 尝试 | 搜索与冒烟适配器重试 | 多轮回执 | 工具轮标记 | Codex 错误事件 | Gemini 留存日志 | 日志重试行 | 配置服务回退行 | 默认目录回退行 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| gpt-6.2-astra | 115 | 0 | 0 | 0 | 228 | 0 | 0 | 0 | 0 |
| gpt-6.2-sol | 111 | 0 | 0 | 1 | 218 | 0 | 0 | 0 | 0 |
| gpt-5.6-sol | 110 | 0 | 0 | 0 | 218 | 0 | 0 | 0 | 0 |
| gemini-4-neon-low | 124 | 9 | 0 | 0 | 0 | 124 | 1 | 54 | 124 |
| gemini-4-hydrogen-low | 126 | 12 | 0 | 0 | 0 | 126 | 0 | 45 | 126 |
| gemini-4-carbon-low | 121 | 6 | 0 | 0 | 0 | 121 | 0 | 57 | 121 |

gemini-4-carbon-medium 遇到 1 次客户端模型选择拒绝。对应标准错误列出的可用模型缺少此次请求的精确 ID。该尝试登记为 provider_error，按原提案位置和模型计入分母。

日志行数以留存的客户端日志为分母，同一尝试可出现多行。配置服务回退和默认目录回退是 Gemini 客户端记录的内部事件。最早的兼容性探针只留存了标准输出和标准错误。客户端日志副本对账号和凭据字段脱敏，回执保留脱敏前的 SHA-256，发布证据另外计算副本哈希。含私有后端命名的原始诊断以 Base64 和原始哈希保存。
Codex 的错误事件中，实验功能提示 332 条，代码执行宿主不可用提示 332 条，其他事件 0 条。提案成功与否由对应回执单独判定。
CLI 回执共取得 927 个不同会话 ID，其中跨尝试重复的 ID 有 0 个，另有 4 次缺少可核对的会话 ID。
另有 1 份 Codex 单轮回执带有工具轮标记。复查相应事件流只见推理、回答或客户端诊断项，原始标记保留在明细中。

每次新 OOC 的归档目录含实际 Tcl、Vivado 日志、布线报告和 RTL 输入清单。清单为每个文件记录原名与内容哈希，另存顶层和时钟端口。按哈希从 gzip 明细的 `ooc_sources` 取出文件即可还原该次输入。
