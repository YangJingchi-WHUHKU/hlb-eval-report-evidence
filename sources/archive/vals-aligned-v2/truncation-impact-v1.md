# 工具结果截断与恢复链异常：实测核查回执 v1

> 日期：2026-12-09
> 范围：**执行环境证据核查，不涉及判分。** Judge 未启用，本文件不含任何法律正确率或 rubric 结论。
> 目的：回答"旧的 72 个 VALS 单元是否因 `resultCharacterCap` 需要重跑"。

---

## 1. 结论（先说）

**72 个工程单元不需要重跑。**

- 工具结果截断（cap=50000）在此任务集上是**高频正常现象**：41 份 recovery 轨迹中 38 份触发，共 152 次。
- 模型对截断的补偿行为**充分**：38 份截断文件中 36 份出现真实的 `read(offset=..., limit=...)` 补读调用，补读总数 404 次，超过提示文本数量（160 次），说明模型形成了自主的分片读取策略而非机械照做。
- 唯一未走 offset 路径的单元改用 bash + python 直接解析 docx（180 次 bash 调用），同样完成交付。
- 截断是 VALS 1.1 **明确声明**的设计（见第 5 节），保留 cap 才是对齐 VALS；去掉 cap 反而偏离。

---

## 2. 核查方法与数据来源

| 项 | 内容 |
|---|---|
| 主机 | BM2 裸金属（`bm2root` → 120.48.132.74:10024） |
| 数据根 | `/data/yangjingchi/official-evals-g4/work` |
| 扫描范围 | `results/g4/vals-v1.1`（37 份）、`results/g4/vals-recovery-v1.1`（41 份） |
| 扫描脚本 | `audit/trunc_scan_v1.py`、`audit/receipt_error_scan_v1.py`（本机留存同版本） |
| 判定字符串 | `characters omitted`（`_cut_result` 插入的固定提示） |
| 区分方法 | 提示文本中的 `offset=` 与真实工具调用的 `"offset":` 分开计数，避免把提示当补读 |

**一个重要事实**：primary 轨迹只有 37 份、每份约 5–6 KB，是"跑到首个 checkpoint 即被杀"的短记录；完整执行轨迹在 recovery 侧。因此完整行为统计以 recovery 为准。

---

## 3. 截断实测结果

### 3.1 总量

| 指标 | primary | recovery |
|---|---|---|
| transcript 文件数 | 37 | 41 |
| 触发截断的文件 | 0 | **38** |
| 截断总次数 | 0 | **152** |
| 出现真实 offset 补读的文件 | 0 | **36 / 38** |
| 真实 offset 补读总次数 | 0 | **404** |
| 提示文本 `offset=` 出现次数（对照） | 0 | 160 |

### 3.2 截断最重的单元

| 截断次数 | 真实 offset 补读 | 单元 |
|---|---|---|
| 12 | 6 | deepseek / corporate-ma / change-of-control-provisions |
| 8 | 24 | kimi / bankruptcy-restructuring / plan-of-reorganization |
| 7 | 30 | kimi / energy-natural-resources / concession-agreement |
| 7 | 12 | deepseek / bankruptcy-restructuring / plan-of-reorganization |
| 6 | 26 | kimi / data-privacy-cybersecurity / cross |
| 6 | 10 | kimi / corporate-ma / change-of-control-provisions |
| 6 | 0 | deepseek / antitrust-competition / hsr-strategy（`witness-v8-r2`，见第 4 节） |

### 3.3 截断提示实例

```
[5,871 characters omitted, from lines 338-380 of 559. To read them, call read with
 file_path="documents/lakeview-redline-asaoc.docx", offset=338, limit=43.]
[32,629 characters omitted, from lines 296-486 of 707. To read them, call read with
 file_path="documents/thornfield-draft-asaoc.docx", offset=296, limit=191.]
```

### 3.4 单个完整轨迹的补偿行为（本地可复核样本）

来源：`audit/cross-review-v1/results/g4/vals-recovery-v1.1/deepseek-v41-flash-1017/environmental-esg/.../receipt.json`（228 条消息，含完整 `messages`）

| 消息 | 行为 |
|---|---|
| msg 2 | `read` 两份文档 → 结果被截断 |
| msg 5 | `read` 同文件，`offset=330, limit=60`，跟随提示补读 |
| msg 8–15 | 改用 `bash` + python 解析 docx，全文写入 `work/redline_full.txt` |
| msg 17 起 | `sed -n` 分片读取 |
| msg 226 | `finish`，交付 149,808 字节 docx |

**结论：截断未造成信息丢失。**

---

## 4. 恢复链异常分支（6 份，均不污染主表）

`results/g4/vals-recovery-v1.1` 下 41 份 receipt 的状态分布：

| status | error | 数量 |
|---|---|---|
| returned | — | 35 |
| failed | `TypeError: Object of type FileWithBase64 is not JSON serializable` | 4 |
| failed | `KeyError: 'requestBody'` | 1 |
| starting | —（未跑起来） | 1 |

### 4.1 `KeyError: 'requestBody'`

- 单元：`deepseek / antitrust-competition / hsr-strategy / resume-g2-witness-v8-r2`
- 位置：`run_vals_smoke.py` 恢复校验段，`first_http_attempt(rows)` 返回值的 `["requestBody"]` 取值
- 现象：`rows` 传入的是 transcript 行，其中不含 `requestBody` 字段
- **业务结果本身正常**：两个交付物 `antitrust-risk-assessment-memo.docx`（82,152 B）与 `hsr-filing-strategy-memo.docx`（60,565 B）均存在且 OOXML 可读，`finish_reason=finish_tool`
- 该单元截断 6 次、`read` 11 次、`bash` 180 次 —— 走的是 bash 直解析路径，**不是模型漏读**

### 4.2 `TypeError: FileWithBase64`（4 份）

分布在 kimi 的 bridge-loan / compliance-gaps / employment-labor 与 glm 的 concession-agreement。

与 `PROJECT_CONTEXT.md` 已有记录一致：这是**观测日志序列化**问题，修复只改变日志表示，不改模型输入、采样、typed history 或下一请求。

### 4.3 不污染主表的依据

- `g4-vals-all-rows-v7.json`：`expectedUnits=36`、`passedUnits=36`、`notPassedUnits=0`
- 6 份异常要么带 `-r2` 重跑后缀、要么属于 `witness` 测试分支、要么停在 `starting`
- 最终采用的成功记录是另外的文件，历史失败原样保留、未被掩盖

---

## 5. 为什么保留 cap 才是对齐 VALS

VALS 官方方法页原文（本地留存：`audit/codex-review-20261207/vals-hlab-methodology.html`）：

> **Our improvements.** Fixes we made to the harness on top of Harvey's: Context compaction
> instead of failing on context overflow. A nudge when a model stops without calling finish,
> instead of ending the run. **A cap on the size of a single tool result.** Images opened with
> read are shown as images, not as binary text. File tools expand $WORKSPACE_DIR,
> $DOCUMENTS_DIR and $OUTPUT_DIR, so deliverables written to those paths reach the judges.

因此：

- cap 是 VALS 明确声明的改进项，**不是我们的本地发明**
- 原生 Harvey v1.1.0 无 cap，恰好是 VALS 说他们修掉的那个问题
- 去掉 cap 不是"对齐 VALS"，而是偏离
- 唯一未公布的是**数值**（50000 为本地选择），已在对齐 profile 中标注

---

## 6. 之前那份对齐文档的错误更正

`audit/vals-setup-alignment-v1.md` 中曾把 cap / nudge / compaction / image / path 五项归为"可能是我们自写的偏差"。**该判断错误**，已由第 5 节的官方原文推翻。五项全部为 VALS 明示项，正确分类见 `configs/vals-aligned-v2.json` 的 `*Provenance` 字段。

---

## 7. 本次未做的事

1. 未启用 Judge，未产生任何法律评分
2. 未重跑任何单元，未发起新的模型首答
3. 未修改历史 receipt、未覆盖原始证据
4. 未迁移 BM2 上的原始数据；扫描一律只读
5. 未修复 `KeyError`（将在 v2 版本上单独处理，不改历史记录）

---

## 8. 一句话结论

工具结果截断在 93% 的 recovery 轨迹上触发，但 95% 的情况下模型主动补读且交付合规，截断是 VALS 声明行为而非偏差；恢复链存在 1 处 `KeyError` 但只影响一条废弃 witness 分支。**旧的 72 个工程单元作为恢复与可观测性证据保持有效，不需要重跑。**
