# HLB Eval 数据迁移归档

## 迁移结果

2026-12-10，BM2 的两个项目数据根已从本机 `/data` 迁入 PFS，旧目录已替换为经过验证的软链接。仅处理下列项目目录，没有清空整个 `/data`，也没有删除其他人的数据或任务。

| 范围 | 原目录（目前为软链接） | PFS 实际目录 | 原始数据量 |
|---|---|---|---:|
| AA | `/data/yangjingchi/harvey-lab-public-evaluation/rollout-execution-v1` | `/pfs1/agentic-posttraining/yangjingchi/hlb-eval-evacuation-20261210/aa-rollout-execution-v1` | 30,732,847,516 B |
| VALS/工程与 Judge | `/data/yangjingchi/official-evals-g4/work` | `/pfs1/agentic-posttraining/yangjingchi/hlb-eval-evacuation-20261210/g4-work` | 184,096,410,514 B |
| **合计** | — | — | **214,809,258,030 B** |

## 校验与清理证据

- **G4**：完整 `rsync --checksum` 比对通过，`rsync_rc=0`、`FUNCTIONAL_DIFFERENCES=0`。随后确认无活跃文件占用，建立并验证 PFS 链接，再删除旧副本。原始路径下 `audit/g4-vals-all-rows-v7.json` 与 `results/judge-v1/all-selection.json` 的 SHA-256 与既有验收记录一致。
- **AA**：以互不重叠的七组并发校验覆盖整个目录，七组均返回 `rsync_rc=0`、零内容差异。DeepSeek 又按四个任务组做了追加复验，相关记录保留。完成校验、建立链接和删除旧副本后，再对物证清单中的五个 AA 原始文件核算 SHA-256，全部一致。
- **磁盘**：AA 删除前后可用空间从 641,829,507,072 B 增至 673,294,479,360 B，增加 **31,464,972,288 B**（约 29.3 GiB）。观测时 `/data` 约有 628 GB（十进制约数）可用，其他清理任务也在同时进行，不能把全机释放空间全部归属于本次迁移。

## 审计边界

- 公开链接只包含配置、实现、结果与审计摘要，不包含大批原始模型对话、答卷或凭据。全部原始实验文件保存在上述 PFS 位置，不以 GitHub 摘要替代全量备份。
- “零差异”指源目录与 PFS 目标的内容比较结果，不表示连接、鉴权和控制流程没有遇到过错误。早期的串行校验中断及空日志读取异常未作为通过依据；最终使用完整分组回执复核。
- G4 清理日志中的早期 `Avail` 字段属于表头取值问题；可用空间以直接 `df` 回读为准。AA 使用量与释放量则按实际字节数记录。

## 文件入口

- [材料包说明与核心证据](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/README.md)
- [完整材料包（55 个源文件）](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/releases/download/v1/hlb-eval-report-evidence-v1.zip)
- [源文件 SHA-256 清单](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/releases/download/v1/SHA256SUMS.txt)
- [Setup 端到端与恢复验收](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/archive/vals-aligned-v2/vals-aligned-v2-verification-v2.json)
- [Setup 封存哈希](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/archive/vals-aligned-v2/SEAL-v2.json)
- [Judge 完整日志](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/JUDGE_EXPERIMENT_LOG.md)
- [72 单元评分](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/audit/judge-checkpoints/20261210-post-full72/judge-scores-summary-full72-v2.json)
- [完整性审计](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/audit/judge-checkpoints/20261210-post-full72/judge-full72-integrity-verification-v1.json)
- [费用审计](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/audit/judge-checkpoints/20261210-post-full72/judge-full72-cost-audit-v1.json)
