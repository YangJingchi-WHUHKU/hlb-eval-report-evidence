# HLB Eval | Supporting Evidence

55 个源文件，包含 setup、Judge、72 单元成绩/费用与完整性审计；完整 SHA-256 见 [SHA256SUMS.txt](SHA256SUMS.txt)。

公开范围仅限配置、实现、结果汇总与审计证据；不含原始模型对话、原始答卷和凭据。

## 文件入口

- [完整材料包（ZIP）](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/hlb-eval-report-evidence-v1.zip)
- [源文件 SHA-256 总清单](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/SHA256SUMS.txt)
- [Setup 端到端验收](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/archive/vals-aligned-v2/vals-aligned-v2-verification-v2.json)
- [Setup 封存说明](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/archive/vals-aligned-v2/README.md)
- [Setup 封存校验](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/archive/vals-aligned-v2/SEAL-v2.json)
- [Setup 完整日志](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/archive/vals-aligned-v2/EXPERIMENT_LOG_2026-12-09.md)
- [Governance / Judge 工作日志](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/JUDGE_EXPERIMENT_LOG.md)
- [72 单元成绩](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/audit/judge-checkpoints/20261210-post-full72/judge-scores-summary-full72-v2.json)
- [72 单元完整性验收](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/audit/judge-checkpoints/20261210-post-full72/judge-full72-integrity-verification-v1.json)
- [Judge 费用审计](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/audit/judge-checkpoints/20261210-post-full72/judge-full72-cost-audit-v1.json)
- [Judge 最终实现](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/scripts/judge_lab_outputs.py)
- [Judge 批量入口](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/scripts/run_judge_batch.py)
- [流式评分入口](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/scripts/judge_watch_daemon.py)
- [Judge 最终备份哈希](https://github.com/YangJingchi-WHUHKU/hlb-eval-report-evidence/blob/v1/sources/audit/judge-checkpoints/20261210-post-full72/SHA256SUMS.txt)

## 数据迁移

- [BM2 两个项目数据根迁移至 PFS：内容校验、原路径链接与清理回执](MIGRATION.md)。
- [迁移结构化回执](migration-receipt.json)：源与目标零内容差异，5 个 AA 原始文件哈希复核通过。未公开大批原始模型对话、答卷或凭据。

## 原生源文件

全部源文件位于 `sources/`，目录结构与实验项目一致。源路径与逐文件哈希见 `source-manifest.json`。
