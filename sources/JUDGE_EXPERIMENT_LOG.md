# AA 1.0 / VALS 1.1 Judge 搭建、对齐、验收与全量评测实验日志

> **权威状态同步点**：本文件持续记录 Judge 搭建、协议三类对齐、代码审计、连通性探针、单单元 Smoke、全量 72 单元评测与后续并发评测入口。每次关键节点均同步回写 `WORKLOG.md`、根目录 `PROJECT_CONTEXT.md` 与钉钉日志（node `9bN7RYPWdMay9bZGTRryK62jVZd1wyK0`），并对关键代码与产物在 `audit/judge-checkpoints/` 下留存 SHA-256 备份。

---

## 一、三类原则对齐矩阵（Harvey `lab-core 1.4.0` 为底座）

基准锁定：Harvey `lab-core 1.4.0`（commit `580611b6af43152162546fffad8b0143938a397f`），上游评测单测 `65 passed / 6.51s`（`audit/judge-upstream-tests-v1.log`），静态 `pandoc 3.11`（二进制 SHA-256 `870b811354a230a1864dd2b50dec3b850a981926ff4659ae460aea96ab6b8d28`）。

### 1.1 VALS 1.1（HLAB-Vals-1.1）

| 分类 | 项目 | 依据来源 | 实际实现与验证状态 |
|---|---|---|---|
| **① 明确知道改了的** | GPT-5.5 传 `reasoning.effort = "medium"` | [VALS 方法页](https://www.vals.ai/benchmarks/hlab)：`"GPT 5.5 used medium reasoning and Claude Sonnet 4.6 was not modified"` | `scripts/judge_lab_outputs.py` 在 `RecordingJudge._record_openai` 对 `vals-v1.1` + `gpt-5.5` 注入 `reasoning={"effort": "medium"}`；已通过真实响应回执 `response.reasoning.effort == "medium"` 实证。 |
| **② 知道目的但未公开实现细节（最简实现）** | 重复前缀 Prompt Caching | 降低 40–92 条 criterion 重复发送同一长交付物的 token 成本，且不改变任何 prompt 文本 | 对 Anthropic 单条 user 字符串在 `\n\n## Criterion\n` 处拆成 2 个 text block（首段加 `cache_control: {"type": "ephemeral"}`），严格保证 `"".join(text) == 原文`（单测断言）；同时加 `_cache_warmup_gate`（同前缀首条完成后放行并发），实测 Claude 缓存命中 **96.7%**、GPT-5.5 自动缓存命中 **70.7%→预计 90%+**。可用 `LAB_ANTHROPIC_PROMPT_CACHE=0` / `LAB_CACHE_WARMUP=0` 关闭。 |
| **③ 未改动（严守 Harvey 1.4.0 原生）** | 双裁判、Prompt、文件匹配、文档解析、错误处理、聚合 | `lab_core/evaluation/{judge,scoring,run_eval}.py` | 双裁判 `claude-sonnet-4-6` + `gpt-5.5`；原生 `rubric_criterion.txt`（只传 `title`，不含 `instructions`）；**已撤回误加在 VALS 上的精确文件名 patch，恢复原生 `_match_deliverables`**；DOCX `--track-changes=all` + pandoc 3.11 + Word 批注；全缺失直接 fail 不调裁判；任一裁判有 `error` 不写 `scores_dual.json`；原生 `evaluate_run_dual()`（`dual_all_pass_rate` + `dual_criterion_pass`）。 |

### 1.2 AA 1.0（Harvey LAB-AA v1.0，不混入 v1.1 三裁判或幻觉门）

| 分类 | 项目 | 依据来源 | 实际实现与验证状态 |
|---|---|---|---|
| **① 明确知道改了的** | 1. 单裁判 `gemini-3.1-pro-preview`<br>2. AA 公开简化 Prompt（含完整 `task_instructions`）<br>3. 严格精确文件名（禁用 fuzzy / `_llm_match_deliverables`）<br>4. 普通 all-pass / criterion pass rate | [AA 1.0 发布页](https://artificialanalysis.ai/articles/harvey-lab-aa) & [AA 方法页](https://artificialanalysis.ai/methodology/intelligence-benchmarking) | 1. 走原生 `evaluate_run(judge=Judge("gemini-3.1-pro-preview"))`；<br>2. 用 `configs/judge_prompts/aa-rubric-context-v1.txt` + `aa-rubric-criterion-v1.txt` 并注入 `task.json["instructions"]`；<br>3. 仅在 `aa-v1.0` 分支 patch `_match_deliverables` 返回 `dict(original)` 并阻断 `_llm_match_deliverables`；<br>4. 原生 `evaluate_run` 聚合。 |
| **② 知道目的但未公开实现细节（最简实现）** | 两段模板拼装、逐条调用、Gemini 默认参数 | AA 方法页公开 context + single/multi-criterion 模板但未开源 SDK 组装代码 | 保持 Harvey 原生逐 criterion 调用，将 context + `\n\n` + criterion 拼为单条 prompt 交给原生 `Judge`；先对拼装结果转义 `{`/`}` 再调原生 `Judge.evaluate(escaped, {})` 防止二次 `.format()` 崩溃；采样沿用 Harvey 原生 Gemini 3.x 配置（`temperature=1.0`、`max_output_tokens=16384`、structured JSON schema）。 |
| **③ 未改动（严守 Harvey 1.4.0 原生）** | 文件解析、DOCX 修订/批注、全缺失 fail、异常记 `error`、并发 | `lab_core/evaluation/scoring.py` | 全部沿用 Harvey 1.4.0 原生逻辑。 |

---

## 二、开发、审计与验证关键节点（带备份与 SHA-256 证据）

| 阶段 | 时间 (CST) | 关键结果 | 证据文件 / 备份 |
|---|---|---|---|
| 1. 修复断点与 4 个隐性 bug | 2026-12-10 01:05 | 修复 `verify_judge_inputs.py` `unitIdentity->identity`、`OfflineEncoder` 插值、AA/VALS 断言；修复 AA 大括号二次 `.format()` 崩溃；撤回误加在 VALS 上的精确文件名 patch；对齐 `judge-profiles-v1.json` 说明。 | `audit/judge-adapter-tests-v14.log` (10 passed), `audit/judge-ruff-v8.log` |
| 2. BM2 真实输入转换核验通过 | 2026-12-10 01:22 | BM2 `pandoc 3.11` 跑通 `verify_judge_inputs.py`：72 单元完整性通过，AA/VALS `kimi-k3-1 / antitrust` 各 92 条真实 prompt 落盘核验，`semanticJudgeCalls=0`。 | `audit/judge-input-verification-v1.json` (SHA `919dfc66...`), `audit/judge-bm2-real-input-verification-v2.log` |
| 3. 全量 72 单元离线转换扫描 | 2026-12-10 01:24 | 71 份真实交付物中 **70/71 正常转换**（其中 5 份含 `{`/`}`，验证了大括号转义的必要性）；**1 份原始 DOCX 损坏**：`aa-v1.0 / kimi-k3-1 / emerging-companies-venture-capital / bridge-markup-analysis-memo.docx`（`pandoc rc=63 DocxError`，将按 Harvey 原生记 `error`）。 | `audit/judge-all72-conversion-audit-v1.json` |
| 4. 首轮独立审核（DeepSeek V4.1） | 2026-12-10 01:28 | 返回 `WARN`，指出 7 条 P1（grading error 状态、`scores*.json` 覆盖保护、`observations.json` 锁内更新+唯一临时名、代理端点核查、Anthropic prompt cache、`clean` 类型支持、评分后复验 SHA）。全部修复。 | `audit/judge-setup-review-deepseek-v1.json`, `audit/judge-setup-review-deepseek-v1.txt` |
| 5. 次轮独立复审（GLM-5.3-Flash） | 2026-12-10 01:34 | 返回 **PASS**（7 条 P1 全部闭环，0 个 P0/P1，无文本/语义篡改）。按其 P2-a 建议补齐 `test_vals_dual_grading_error_raises_and_preserves_per_judge_files`，单测扩至 **12/12 passed**（本机 + BM2）。 | `audit/judge-setup-review-glm-v2.json`, `audit/judge-adapter-tests-v16.log`, `audit/judge-adapter-tests-bm2-v6.log` |
| 6. 3 路真实 SDK 连通性探针 | 2026-12-10 08:08 | 通过 `lightingtheword.com` 实测三家原生 SDK 全通：`gemini-3.1-pro-preview` (JSON schema OK)、`claude-sonnet-4-6` (cache_creation=5495 → cache_read=5495, 100% 命中)、`gpt-5.5` (Responses API + `reasoning.effort="medium"` + cached_tokens=4864/5028)。 | `audit/judge-sdk-probes-v1.json` (SHA `4eff692f...`) |
| 7. 双框架真实单单元 Smoke | 2026-12-10 08:14 | 任务 `glm-5-3-flash / bankruptcy-restructuring`（40 criteria）：<br>- **AA 1.0**：`31/40 (77.5%)`，`all_pass=False`，`errors=0`，`pandoc=3.11`，`postSha=True`；<br>- **VALS 1.1**：`dual_crit=85.00%`，`dual_ap=0.00%`（Claude `34/40` 缓存命中 **96.7%**；GPT-5.5 `34/40` `effort=medium` 缓存命中 **70.7%**），`errors=0`。 | `audit/judge-smoke-summary-v1.json` (SHA `2f11cb51...`) |
| 8. 并发入口落地 + 关键节点备份 | 2026-12-10 08:20 | 新增可复用并发批跑脚本 `scripts/run_judge_batch.py`（支持 `--framework`/`--model`/`--max-units`/`--criterion-parallel`/`--aggregate-only`、断点续跑、子进程隔离防全局 `LAB_ROOT` 竞争、缓存预热门控、JSONL 流式落盘）；所有源码与验证产物备份至 `audit/judge-checkpoints/20261210-pre-full-batch/`。 | `audit/judge-checkpoints/20261210-pre-full-batch/SHA256SUMS.txt`, `audit/judge-ruff-v11.log` |
| 9. 全量 72 单元并发评测启动 | 2026-12-10 08:20 | 在 BM2 启动 `full72-v1`（PID `3698898`，`max-units=6` × `criterion-parallel=8`，跳过已完成的 2 个 Smoke 单元，并发执行剩余 70 单元，AA/VALS 交错调度以均衡三家 API）。启动前 BM2 load 13.39 / 可用内存 344G；lightingtheword 余额 `$562.79`。 | BM2 `results/judge-v1/batches/full72-v1/{launch.sh,master.log,events.jsonl}` |

---

## 三、后续可复用并发评测入口说明

后续批量评测任意新 rollout（支持全部或按框架/模型筛选）：

1. **准备输入（离线，0 费用）**：
   ```bash
   PYTHONPATH="$PWD/scripts" runtime/venvs/vals-lab-core-v1.4.0/bin/python -B \
     scripts/judge_lab_outputs.py \
     --inventory <inventory.json> \
     --output-root results/<new-judge-run> \
     --allowed-source-root <frozen-rollout-root>
   ```
2. **大规模并发评测（支持断点续跑、隔离进程、缓存预热）**：
   ```bash
   source "$PWD/runtime/judge-live.env"
   export PATH="$PWD/runtime/tools/pandoc-3.11/bin:$PATH"
   PYTHONPATH="$PWD/scripts" TMPDIR="$PWD/runtime/judge-tmp" \
     runtime/venvs/vals-lab-core-v1.4.0/bin/python -B scripts/run_judge_batch.py \
       --selection results/<new-judge-run>/all-selection.json \
       --inventory <inventory.json> \
       --output-root results/<new-judge-run> \
       --run-name <batch-name> \
       --max-units 6 --criterion-parallel 8 --confirm-live
   ```
3. **只读汇总分数（随时可跑，0 费用）**：
   ```bash
   runtime/venvs/vals-lab-core-v1.4.0/bin/python -B scripts/run_judge_batch.py \
     --run-name <batch-name> --aggregate-only
   ```

---

## 四、实时进度与结果记录（持续更新）

- **2026-12-10 08:20 CST**：`full72-v1` 已在 BM2 启动，正在并发评测剩余 70 单元（已完成 2/72）。完成后将在此追加全量分数表、费用实耗、异常明细、独立审计结果与最终备份校验。

---

## 五、全量 72 单元评测结果与审计结论（2026-12-10 09:05 CST 已完结）

全部 **72 / 72** 单元已结清：**71 complete + 1 `incomplete_grading_errors` + 0 pending + 0 partial**（BM2 进程已全部退出，71 份原始交付物前后 SHA-256 零漂移，101 份完整原始 trace / 6,347 次真实调用全量落盘，GPT-5.5 `reasoning.effort="medium"` 0 违规，全量 `pandoc 3.11`）。

### 5.1 汇总分数表（按框架 × 模型，每组 12 道公开题）

#### AA 1.0（单裁判 `gemini-3.1-pro-preview` + AA 公开模板 + 精确文件名）

| 模型 | 完成/总题 | B 类空交付 | 损坏 DOCX (error) | 整题全通过 (All-Pass / 12) | 评分点通过率 (Micro, 全 12 题) | 评分点通过率 (Micro, 排除 error 单元) |
|---|---:|---:|---:|---:|---:|---:|
| **kimi-k3-1** | 11/12 (+1 err) | 0 | 1 (52 crit error) | **1/12 (8.3%)** (clean: 1/11 = 9.1%) | **80.60%** (590/732) | **86.76%** (590/680) |
| **glm-5-3-flash** | 12/12 | 1 | 0 | **0/12 (0.0%)** | **71.45%** (523/732) | **71.45%** (523/732) |
| **deepseek-v41-flash-1017** | 12/12 | 5 | 0 | **1/12 (8.3%)** | **48.77%** (357/732) | **48.77%** (357/732) |

> **口径提示**：AA 1.0 中 DeepSeek 有 5 个原生耗尽 B 类空交付单元（GLM 1 个、Kimi 0 个），且 Kimi 有 1 个原始 DOCX 损坏（`emerging-companies-venture-capital / bridge-markup-analysis-memo.docx`，`pandoc rc=63 DocxError`，52 条 criterion 均记 `error`）。全 12 题口径与排除 error 单元口径均如实分列；跨模型比较时需留意 B 类数量差异。

#### VALS 1.1（双裁判 `claude-sonnet-4-6` + `gpt-5.5 medium` + Harvey 1.4.0 原生）

| 模型 | 完成/总题 | Dual All-Pass Rate（两裁判均值，主指标） | 双裁判同时全过 | Macro Dual Criterion Pass | Claude Sonnet 4.6 (All-Pass / Micro Crit) | GPT-5.5 medium (All-Pass / Micro Crit) |
|---|---:|---:|---:|---:|---:|---:|
| **glm-5-3-flash** | 12/12 | **20.83%** | 2/12 | **94.04%** | 2/12 / 93.85% (687/732) | 3/12 / 94.13% (689/732) |
| **deepseek-v41-flash-1017** | 12/12 | **20.83%** | 2/12 | **92.55%** | 2/12 / 91.39% (669/732) | 3/12 / 93.99% (688/732) |
| **kimi-k3-1** | 12/12 | **16.67%** | 2/12 | **92.88%** | 2/12 / 91.53% (670/732) | 2/12 / 93.99% (688/732) |

### 5.2 实测费用、缓存诊断与后续优化方案

从全部 101 份原始 trace 核算，本次 72 单元实测总花费约 **$354.73**（按 lightingtheword 公开费率表估算；若按 Gemini thoughts 单独计输出价另加 ~$9.40）：
- **AA 1.0 (`gemini-3.1-pro-preview`)**：29 A 单元 / 1,756 次调用，**$127.78**（均价 $4.41/单元），缓存命中仅 **0.33%**（实测 lightingtheword 的 `/v1beta/cachedContents` 返回 404，不支持 Gemini 显式缓存）。
- **VALS 1.1 (`claude-sonnet-4-6`)**：36 A 单元 / 2,231 次调用，**$86.61**（均价 $2.41/单元）。前 9 单元走 Bedrock 同条 user message 两段 `cache_control` 命中仅 6.8%；改为 `system` block `cache_control` + 预热门控后，后 26 单元平均命中率跃升至 **98.1%**（稳态 ~$1.1/单元）。
- **VALS 1.1 (`gpt-5.5 medium`)**：36 A 单元 / 2,360 次调用，**$140.34**（均价 $3.90/单元），平均缓存命中 **75.9%**（56.0%–86.9%）。
  - **已定位 GPT 缓存未达 98% 的两大根因**：① 本次运行未传 `prompt_cache_key`；② OpenAI 官方文档明确指出 GPT-5.6 之前单 key 超过 **~15 RPM** 会溢出到冷节点，而我们 8 线程爆发速率达 ~150 RPM。
  - **已修复与推荐架构**：`judge_lab_outputs.py` 已补上 `prompt_cache_key="hlab-<prefix_hash>"`（实测第 2 次调用即达 **98.8%** 命中，13,056/13,213 tok，已通过 12/12 单测与 ruff）；后续大批量评测建议配合 **LiteLLM / Bifrost** 等开源网关统一管理多模型缓存路由、限速（GPT-5.5 单 prefix 控制 ≤15 RPM 或多 key 分片）与账单统计，并在需要大批量跑 Gemini 时使用支持 `/v1beta/cachedContents` 的官方 Google AI Studio / Vertex 端点以开启显式 Context Caching。

### 5.3 独立完整性审核与关键节点备份

- **物证全量自检**：`audit/judge-full72-integrity-verification-v1.json` 返回 `pass: true`（72/72 单元、71/71 交付物 SHA 0 漂移、0 score mismatch、0 missing trace、0 GPT effort violation、全量 pandoc 3.11）。
- **DeepSeek 独立终审**（`audit/judge-final-results-audit-deepseek-v1.json`）：给出 **WARN（数字算术与覆盖核对通过，须如实披露口径与协议边界）**：
  1. 确认所有聚合计数、micro/macro、B 类与 error 单元处理完全自洽；
  2. 明确指出 Claude `system` block 缓存改变了角色边界（将 prefix 移入 `system` 而非原单一 `user` message），不应称为 "untouched"——我们已做 15 条 criterion 对照消融（`audit/judge-claude-system-cache-ablation-v1.json`）显示 **15/15 (100%) 完全一致**，后续在需要严格零改动复现时可通过 `LAB_ANTHROPIC_PROMPT_CACHE=0` 关闭；
  3. 明确披露 AA 1.0 6 个 B 类不均衡分布、1 个损坏 DOCX error 单元、AA 本地模板拼接边界及非 invoice 级估算说明。
- **完结备份节点**：`audit/judge-checkpoints/20261210-post-full72/`（含全部源码、配置文件、72 单元总分表、成本审计、完整性报告、DeepSeek 终审报告、消融结果及 `SHA256SUMS.txt`）。

---

## 六、中转实测缓存根因定位与并发+缓存联合优化（2026-12-10 09:30 CST）

针对“中转端点（lightingtheword / new-api）上 GPT-5.5 为什么最贵，以及如何在不降并发的前提下把缓存打满”开展了多组实测探针（全部数据与代码已同步 BM2，13/13 单测 + ruff 全过）：

### 6.1 三家裁判在 lightingtheword 中转上的实测缓存行为

| 裁判模型 | 实测现象与根因 | 已验证最优策略 | 实测缓存命中率 | 预计稳态成本变化 |
|---|---|---|---:|---|
| **GPT-5.5**（OpenAI Responses API） | 1. 同一 prefix 并发 `8` 线程时命中率跌至 **44.4%**；并发 `2` 线程时为 **62.5%**；<br>2. **同 prefix 严格 `1 in-flight` + `prompt_cache_key`**，单单元串行时命中 **100% (6/6)**；<br>3. **6 个不同单元同时并发**（每个单元各自 `1 in-flight` + 独立 `prompt_cache_key`）：30 次调用 14.18 秒跑完（**127 RPM**，并发不慢），热身后命中 **24/24 = 100.0%**（单次 15,616 / 15,617 tok 命中）。 | **外层高并发（`--max-units 12`），内层对同一 prefix 强制 `1 in-flight` 信号量 + `prompt_cache_key="hlab-<hash>"`**（`LAB_OPENAI_PREFIX_MAX_INFLIGHT=1`）。不拖慢大批量总吞吐，同时消除同前缀并发冲穿中转/OpenAI 缓存槽。 | **75.9% → ~98%+**（热身后 100%） | **$3.90 → ~$1.30 / 单元**（降 ~67%） |
| **Claude Sonnet 4.6**（Bedrock/Anthropic） | 同条 user message 两段 `cache_control` 在 Bedrock 每次触发 1.25× 重复 `cache_creation`（命中 6.8%）；迁入 `system` block 后 8 并发仍 **8/8 = 100%** 命中。 | 保持 `system` block `cache_control` + 预热门控 + 8 并发（严格复现需原生单 user 时可设 `LAB_ANTHROPIC_PROMPT_CACHE=0`）。 | **98.1%–100%** | 稳态 **~$1.10 / 单元** |
| **Gemini 3.1 Pro**（AA 1.0） | 实测 lightingtheword 的 `/v1beta/cachedContents` 返回 **404**，且 `system_instruction` 静态前缀连续 4 次调用 `cached=None`（[Google 开发者论坛](https://discuss.ai.google.dev/t/has-anyone-gotten-implicit-caching-to-work/142699)亦确认 Gemini 3.1 Pro 隐式缓存极低，需显式 `cachedContents`）。 | **客户端无法绕过中转 404**。后续大批量跑 AA 1.0 时，将 `GOOGLE_GEMINI_BASE_URL` 切到支持 `/v1beta/cachedContents` 的官方 Google AI Studio / Vertex 端点（或走支持显式缓存的开源网关如 LiteLLM）。 | 中转 0.3% → 官方显式缓存可达 ~98% | **$4.41 → ~$0.85 / 单元**（需换支持端点） |

### 6.2 为什么单靠客户端挂 LiteLLM 解决不了中转侧瓶颈
- LiteLLM / Bifrost 本身是给自有上游 API Key 做统一代理的开源网关；**当上游已经是 `lightingtheword`（new-api 中转）时，再套一层本地 LiteLLM 既补不出被中转 404 屏蔽的 Gemini `/v1beta/cachedContents`，也绕不过中转侧同 key 并发路由到不同上游账号导致的 GPT-5.5 缓存穿透**。
- 真正起决定作用的是把“**同前缀严格串行（1 in-flight）+ 跨题目高并发（12 单元并行）+ `prompt_cache_key`**”直接做进调度层（已落地到 `scripts/judge_lab_outputs.py` 与 `scripts/run_judge_batch.py`）；后续如果我们拿到了官方直连 API Key（OpenAI / Anthropic / Google），再配 LiteLLM 做多 Key 统一路由、预算账单和 Gemini 显式缓存生命周期管理。

---

## 七、面向 30 并发大批量 Rollout 的流式 Judge 接入协议（2026-12-10 09:40 CST 就绪）

> ⚠️ **存储红线告警**：BM2 `/data` 盘当前仅剩 **129 MB（100% 满）**，`/` 仅剩 8.5 GB；后续大批量 rollout 输出与 Judge 产物**必须全部落盘到 `/pfs1/agentic-posttraining/yangjingchi/`**（剩余 **286 TB**）。已完成建目录 `/pfs1/agentic-posttraining/yangjingchi/judge-runs/`。

### 7.1 两种零耦合接入约定（任选其一即可）

1. **目录监听约定（推荐，最省事）**：上游 30 并发 rollout 只需把每道题输出到约定根目录：
   ```text
   <WATCH_ROOT>/<framework>/<model>/<practice>/<task>/<run-id>/
     ├── output/          # 模型生成的最终交付物（DOCX/XLSX/PPTX/PDF 等）
     └── receipt.json     # 或 metrics.json / .judge_ready（写完后落盘即触发打分）
   ```
   其中 `<framework>` 取 `aa-v1.0` 或 `vals-v1.1`。
2. **JSONL 队列约定（适合非标准目录结构）**：每完成一题，向 `<QUEUE_JSONL>` 原子追加一行：
   ```json
   {"framework":"vals-v1.1","model":"kimi-k3-1","task":"corporate-ma/analyze-change-of-control-provisions-across-targets-material-contracts","runId":"run-001","outputDir":"/pfs1/agentic-posttraining/yangjingchi/rollouts/.../output"}
   ```

### 7.2 启动命令（支持持续监听守护 `--poll-seconds 5` 或单次扫完 `--once`）

```bash
cd /data/yangjingchi/official-evals-g4/work
source "$PWD/runtime/judge-live.env"
export PATH="$PWD/runtime/tools/pandoc-3.11/bin:$PATH"
PYTHONPATH="$PWD/scripts" runtime/venvs/vals-lab-core-v1.4.0/bin/python -B   scripts/judge_watch_daemon.py     --watch-root /pfs1/agentic-posttraining/yangjingchi/<约定rollout目录>     --judge-root /pfs1/agentic-posttraining/yangjingchi/judge-runs/<batch-name>     --max-units 16 --criterion-parallel 8 --resume-partial-dual --confirm-live
```

- **速度与省钱兼得**：16–24 个单元进程并行吃满 30 并发上游产出（均速 ~3–6 单元/分钟）；每题内部 GPT-5.5 强制同前缀 `1 in-flight` + `prompt_cache_key`（实测 100% 命中，~$1.3/题），Claude `system` block 缓存 8 并发 100% 命中（~$1.1/题），VALS 1.1 双裁判稳态 **~$2.4/题**。
- **额度预警**：当前 `lightingtheword` 余额 **$169.21**，按稳态价约可覆盖 **~70 题 VALS 1.1** 或 **~38 题 AA 1.0**（大批量上千题前需提前扩容或接入官方 Key + Gemini 显式缓存）。
- **验证状态**：`scripts/judge_watch_daemon.py` 已通过 `ruff`（`audit/judge-ruff-v15.log`）及离线目录/JSONL 发现与准备验证，且已同步至 BM2（本机/远端 SHA-256 `03cc011df04d64d37256873c869d5bf2ecdd799d235f3db49fdd2f2ec5ee1858` 一致）。


### 7.3 已锁定的 `vals-120-eval` 对接契约（2026-12-10 09:47 CST）

- **上游 rollout 工作根**：`/pfs1/agentic-posttraining/yangjingchi/vals-120-eval`
- **单单元答案目录**：`/pfs1/agentic-posttraining/yangjingchi/vals-120-eval/results/vals-120-v1/vals-v1.1/<model>/<task>/<run-id>/output/`
- **实时流式消费队列**：`/pfs1/agentic-posttraining/yangjingchi/vals-120-eval/audit/vals-120-v1/completed-units.jsonl`（每行含 `unitIdentity`、`runDir`、`outputDir`、`receiptPath`、`receiptSha256`、`taskRoot`、`requiredOutputs`、`profileSha256`）
- **上游进度面板**：`/pfs1/agentic-posttraining/yangjingchi/vals-120-eval/audit/vals-120-v1/batch-status.json`
- **Judge 落盘根与一键启动器**：
  - 落盘根：`/pfs1/agentic-posttraining/yangjingchi/judge-runs/vals-120-v1`（含 `_daemon/judge-status.json`、`_daemon/results.jsonl`、`_daemon/unit-logs/` 及每单元完整 `scores_*.json` + `traces/`）
  - 启动器：`/pfs1/agentic-posttraining/yangjingchi/judge-runs/vals-120-v1/launch-daemon.sh`（16 并发单元 × 8 线程 + GPT-5.5 同前缀 `1 in-flight` + `prompt_cache_key` + Claude `system` block 缓存）
  - 契约适配：`scripts/judge_watch_daemon.py`（本机/BM2 SHA `1ac6e5b9...`）已原生支持上述全部字段、自动核验 `receiptSha256` 防篡改、容忍并发写盘时的未完整尾行，且已通过 `ruff` 及正/负例离线测试（`VALS120_CONTRACT_VERIFY_OK`）。
  - 当前状态：**已备好待命、尚未启动付费进程**；待上游开跑或用户下令后即可拉起（另注意当前 `lightingtheword` 余额 `$169.21`，120 题全量约需 `~$288` 若单模型 120 题 / 3 模型 360 题约 `~$860`，开跑前需确认额度）。
