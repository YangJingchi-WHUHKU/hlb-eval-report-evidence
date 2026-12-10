# vals-aligned-v2 封存包（SEAL v2 — 端到端全量闭环）

封存时间：2026-12-10
校验方式：`SEAL-v2.json` 记录全部封存文件的 bytes + SHA256，落盘后已独立复算，**全部一致，0 异常**。

---

## 1. 这是什么

VALS 1.1 **执行环境**（setup）的最终对齐实现、配套代码修复、Primary + Kill→Resume Recovery 双端到端闭环验收物证与完整实验日志。

**范围**：只做执行环境与恢复保真验证。Judge 未启用（`judgeRequestsSent=0`）。**不含任何法律正确率、rubric 得分或模型排名。**

---

## 2. 对齐规则

1. 基线 Harvey lab-core **v1.4.0**
2. VALS 明确改动处 → 对应改动
3. VALS 说了但没给数值 → 本地实现，标注为本地选择
4. VALS 没提 → 沿用 Harvey 原生

**关键更正**：cap / nudge / compaction / image / path 五项全部是 VALS 官方声明项（"Our improvements. Fixes we made to the harness on top of Harvey's…"），**不是本地发明，不能删**。未公布的只有数值，已在 `vals-aligned-v2.json` 中逐项标注。

**传输模式说明**：`streamCompletions` 固定为 `false`。`request_trace.py:197-199` 在 `stream=True` 时会将每条 `http_attempt` 标为 `traceComplete=False`、`requestBody.readable=False`，破坏逐字节恢复证明。非流式不影响模型 prompt 与采样语义。

---

## 3. 端到端验证结果（全部 PASS）

详见 `vals-aligned-v2-verification-v2.json`（SHA `98d5bcd5…`）：

| 验证项 | 任务 / 模型 | 终态 | 核心证据 |
|---|---|---|---|
| **Primary 端到端** | `capital-markets/analyze-counterparty-markup-of-underwriting-agreement` / `glm-5-3-flash` | `status=returned`, `finish_reason=finish_tool` | 144 轮、2043.7s、`completeTransportObserved=True`、`containerCleanupVerified=True`、`trace/events.jsonl` 落在 `run_dir/trace/`、`redline-analysis-memo.docx`（87,129 B，OOXML readable）、`judgeRequestsSent=0` |
| **Recovery Stage 1** | `employment-labor/analyze-counterparty-markup-of-executive-employment-agreement` / `glm-5-3-flash` | `SIGKILL` (137) | 固化 checkpoint `0001`（seq 4）+ `parent_next_wire.json`（26,864 B，SHA `db125083…`）+ `run_dir/trace/events.jsonl` |
| **Recovery Stage 2** | 同上，从 seq 4 续接 | `status=returned`, `finish_reason=finish_tool` | 22 轮、390.5s、**`firstRequestVerified=True`**、**`rawRequestBytesAlsoMatch=True`**（首 HTTP `seq=2` SHA 与 parent `db125083…` 逐字节一致）、`completeTransportObserved=True`、`containerCleanupVerified=True`、`redline-analysis-memorandum.docx`（51,356 B，OOXML readable）、`judgeRequestsSent=0` |
| **确定性验证** | 沙箱 pandoc / 恢复守卫 / KeyError 4 形态 / cap 截断 / OOXML 正负例 | 全部 PASS | pandoc 3.11；27,034B wire 相同放行/篡改抛错；180,889→47,526 截断；损坏/缺失 docx 拒绝 |

---

## 4. 代码修复汇总

- `scripts/run_vals_smoke.py`：新增 `--profile`、`--result-cap`、`streamCompletions` profile 读取（默认 `false`）、恢复校验安全取 `requestBody`、修正 `sys.path` 本地优先。
- `scripts/hlab_execution.py`：`RequestRecorder` 传绝对路径 `(run_dir / "trace").resolve()`，修复嵌套 `--execution-root` 下 `trace/events.jsonl` 写偏到外层 `results/g4/` 的 bug。
- `scripts/harness_checkpoint.py` 等 5 个模块从 BM2 取回并逐一 SHA 校验；`scripts/docker_podman_compat.py` 补齐。

---

## 5. 为什么历史 72 个单元不需要重跑

依据见 `truncation-impact-v1.md` 与 `EXPERIMENT_LOG_2026-12-09.md` 第 9 节：
- 截断在 38/41（93%）轨迹上触发，但 36/38（95%）模型主动 `read(offset=...)` 补读，补读 404 次 > 提示 160 次；唯一未走 offset 的单元改用 bash+python 直解析（180 次 bash）且交付合规。
- nudge / compaction / image / path 四项在本任务集上零触发或零影响。
- cap 是 VALS 声明行为，保留才是对齐。

---

## 6. 校验命令

```bash
cd research/official-evals
python3 - <<'EOF'
import hashlib, json, os
root = "archive/vals-aligned-v2"
seal = json.load(open(f"{root}/SEAL-v2.json"))
bad = [f["path"] for f in seal["files"]
       if hashlib.sha256(open(os.path.join(root, f["path"]), "rb").read()).hexdigest() != f["sha256"]]
print("files:", len(seal["files"]), "| BAD:", bad if bad else "none")
EOF
```
