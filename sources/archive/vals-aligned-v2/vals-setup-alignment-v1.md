# VALS 1.1 setup 对齐规则与差异账（v1）

> 日期：2026-12-09
> 范围：**只做执行环境（setup）对齐，不做判分。** Judge 未授权，本文不评价任何 grader。
> 权威状态见 `PROJECT_CONTEXT.md`；本文只回答"我们的 setup 与 VALS 1.1 差在哪、为什么这么处理"。

---

## 1. 对齐规则（用户 2026-12-09 确认）

四条，按优先级：

1. **基线是 Harvey lab-core v1.4.0。** 不因为版本号不是 1.1 就回退。
2. **VALS 明确改动过的地方，做对应改动。**
3. **VALS 说了要改、但没给实现细节的地方，我们按自己的方式实现，达到同一目的，并标注为本地选择。**
4. **VALS 没提的地方，默认沿用 Harvey 原生行为，不额外发明。**

这四条取代此前"追求完全等价、对不齐就是失败"的目标设定。原因是 VALS 公开材料中有若干项只有类别没有数值（下称 `[U]`），完全等价在信息上不可达，继续按那个标准推进必然反复卡住。

---

## 2. 为什么保留 v1.4.0 而不是退回 v1.1.0

不是因为 1.4 更新，而是因为 **1.4 提供了 VALS 明确要求、而 1.1.0 不具备的能力**：

- `--max-result-chars`（单个 tool result 的 size cap）在 v1.4 才加入，v1.1.0 的 `ToolExecutor` 没有这个路径。
- 核对的源码事实：`lab_core/harness/agent_loop.py` 与 `lab_core/harness/system_prompt.md` 在 v1.1.0 与 v1.4.0 之间**逐字节相同**（SHA256 比对一致）。也就是说，agent 循环语义与系统提示词这两项最关键的模型输入，跨版本没有漂移。
- 差异集中在 `tools.py`（read 的文件类型处理、结果截断能力）和适配器层（v1.4 新增 meta/xai）。

因此"基于 1.4"只在工具层与 provider 层与 1.1 不同，而循环与提示词同源。这是可以写进报告的事实，不是自我安慰。

---

## 3. 三栏差异账

标记：`[H]` Harvey 源码事实，`[V]` VALS 明示，`[U]` 公开材料未给出，`[E]` 本地实测。

### A 栏：已对齐（有源码证据）

| 项 | 依据 |
|---|---|
| `max_turns = 200` | `[H]` `vendor/harvey-labs-v1.1.0/lab_core/harness/run.py:255`；与 `configs/vals-1.4-public-v1.json` 一致 |
| `shell_timeout = 60s` | `[H]` 同上 `:257`；profile 一致 |
| `temperature = 0.0` | `[H]` 同上 `:256`；profile 一致 |
| skills = docx / pptx / xlsx | `[H]` 两个版本 `lab_core/harness/skills/` 均为这三项；`run_vals_smoke.py:137` 取交集 |
| agent loop 语义 | `[H]` `agent_loop.py` 两版本 SHA256 相同 |
| 系统提示词 | `[H]` `system_prompt.md` 两版本 SHA256 相同 |
| finish 工具 | `[H]` 原生具备，两版本一致 |
| 工具集（六个 workspace 工具 + finish） | `[H]` `agent_loop.py` 文档串明示 |
| Model-library 接入 | `[V]` VALS 明示换用 model-library；`[E]` `scripts/hlab_model_library.py` 已实现 thin adapter |
| 沙箱隔离 | `[H]` network=none、documents 只读、输出可写；`[E]` `run_vals_smoke.py:120-130` 每单元实检 |

### B 栏：VALS 明示要改、数值自定（本地选择）

这几项是此前"对不齐"的实际来源：VALS 说了要有，但公开材料没给数值，旧目标却要求精确相等。

| 项 | VALS 声明 | 我们的实现 | 位置 | 处置 |
|---|---|---|---|---|
| 单个 tool result 上限 | `[V]` 有 cap，`[U]` 无数值 | 50000 字符 | `run_vals_smoke.py:134` → `max_result_chars` | 保留，标注 `local-cap-choice-50000` |
| 未调 finish 时 nudge | `[V]` 有 nudge，`[U]` 无 prompt/次数 | 注入一段固定文本后重新发起一次 chat | `hlab_model_library.py:250-261` | 保留，标注 `local-nudge-v1` |
| context compaction | `[V]` 有，`[U]` 无阈值 | Model-library hook，阈值 0.85 | `configs/vals-1.4-public-v1.json` | 保留，标注 `local-overflow-v1` |
| 图片以图像而非二进制文本进入上下文 | `[V]` 明示 | 自写 image 转换 | `run_vals_smoke.py:134` `image_support=True` | 保留，标注 `local-image-v1` |
| `$WORKSPACE_DIR` / `$DOCUMENTS_DIR` / `$OUTPUT_DIR` 在文件工具中展开 | `[V]` 明示 | 自写 path expansion | profile `pathExpansionSource` | 保留，标注 `local-path-expansion-v1` |

**nudge 实现的一个必须说明的细节**（`[E]` `hlab_model_library.py:250-261`）：当前实现是往 typed history 追加一条 `TextInput`，然后**在同一次 `chat()` 内递归调用一次模型**。它不会增加 agent loop 的 turn 计数，但**确实多一次模型请求**——用量和耗时都会体现。旧版 `run_agent(user_prompt="", max_turns=1)` 那种另起一轮的写法已经不复用。

### C 栏：VALS 未提及 → 默认沿用 Harvey

| 项 | 取值 | 依据 |
|---|---|---|
| 沙箱实现 | 原生镜像 `lab-sandbox:latest`，本机 docker | `[H]` 原生默认；未引入 Valkyrie provider 语义 |
| 安全参数 | cap_drop=ALL / no-new-privileges / documents 只读 | `[H]` `sandbox.py` |
| 任务装载、交付物解析 | 原生 `load_task` / `validate_task_config` | `[H]` `run.py` |
| 工具 JSON schema | 原生定义，不做二次加工 | `[H]` `tools.py` |
| 终止判定 | 原生 `finish_reason` 四值 | `[H]` `agent_loop.py` |

### D 栏：不可知（写清楚，不猜）

| 项 | 状态 |
|---|---|
| `harvey-legal-agent` 的实际内部行为 | 该命令在 `harvey-labs-v1.1.0` 与 `v1.4.0` 中检索不到；官方 traceback 指向私有包 `harvey_legal_agent_benchmark_service/benchmark_service.py`。无法确认它相对 `python -m lab_core.harness.run` 是否还有额外处理 |
| B 栏各项的官方真实数值 | 公开材料未给出，只能类比对等 |
| 官方 `max_tokens` | 未给出；我们的 adapter 默认 128000 |
| 官方 sandbox 内的 pandoc 版本 | 见下节待核 |

---

## 4. 两个待核项（本次新发现）

### 4.1 pandoc 版本

- `[V]` VALS 1.1 明示使用 **Pandoc 3.11**。
- `[E]` 本机宿主 pandoc 为 **3.7.0.2**。
- **但不能据此判定不符**：v1.4 CHANGELOG 写明是**沙箱镜像内**安装 pandoc 3.11，宿主版本不进入执行链。
- 待核：`lab-sandbox:latest` 镜像内 `pandoc --version` 实际值。这是直接影响 .docx 解析结果的项，值得单独取回一份回执。

### 4.2 reasoning effort

- `[E]` 官方公开运行记录的抽样参数为 `reasoning_effort = null`（模型名自带 `-thinking`）。
- `[E]` 我们的 profile 为 `reasoningEffort = "max"`。
- 这**不是文本层面的不明确**，是官方那次运行的实际取值与我们的不同。
- 但两者不可直接比：官方用的模型标识本身含 thinking 后缀，我们接入的 kimi-k3-1 / glm-5-3-flash / deepseek-v41-flash-1017 需要通过 effort 参数控制思考深度。
- 处置建议：**在报告里单列为"模型接入方式差异"，不混进 setup 对齐表**。若要做模型水平对比，effort 必须作为实验变量显式声明，不能默默设成 max。

---

## 5. 明确不做的事

1. 不接入 Valkyrie。理由是它对模型输入无贡献：官方 contract 里它只承担 `install_cmd` / `run_cmd` 执行、sandbox provider、egress allowlist、并发。
2. 不为了"看起来像官方"去写一个 `harvey-legal-agent` 同名包装。名称不产生语义。
3. 不改 grader、不启用 Judge、不因 redline 相关变更调整评分路径。v1.4 已把"judge 读取 docx 时显示修订"变为默认（CHANGELOG PR181），该项属判分范畴，不在本文范围。
4. 不回退到 v1.1.0。理由见第 2 节。
5. 不把本文的 B 栏项目描述为"已证明的官方默认行为"。

---

## 6. 一句话结论

我们的执行环境是 **以 Harvey lab-core v1.4.0 为基座、按 VALS 1.1 明示项补齐、其中 5 项因官方未公布数值而采用本地实现** 的等价实现。agent 循环、系统提示词、turn/timeout/temperature/skills 有源码级同一性证据；cap / nudge / compaction / image / path 五项为本地选择，已逐项标注；`harvey-legal-agent` 内部行为不可知。**这不是"完整 VALS 1.1"，也不应被写成那样。**
