# XYZ-Aquila 实验日志：VALS 1.1 执行环境对齐与封存

> 记录时段：2026-12-09 至 2026-12-10
> 范围：**只做执行环境（setup）对齐与验证。Judge 未启用，本日志不含任何法律评分。**
> 权威状态见 `PROJECT_CONTEXT.md`；本文记录本次会话的实际动作、证据与结论。

---

## 1. 本次任务目标（用户明确指令）

1. 不管判分，只确认执行环境能否对齐 VALS 1.1。
2. 查明"为什么一直无法对齐"。
3. 判断当前这套需不需要改。
4. 把最终版固定、审核、封存。
5. 说明清楚为什么历史 72 个单元不需要重跑。

---

## 2. 对齐规则（用户 2026-12-09 确认）

1. 基线是 Harvey lab-core **v1.4.0**，不因版本号不是 1.1 而回退。
2. VALS **明确改动**的地方，做对应改动。
3. VALS **说了要改但没给数值**的地方，本地实现，达到同一目的，并标注为本地选择。
4. VALS **没提**的地方，沿用 Harvey 原生行为，不额外发明。

---

## 3. 关键发现：为什么一直对不齐

### 3.1 官方入口本身不公开

官方公开 run 的 contract（`audit/kimi-k2.6-official-run.json`）：

```
install_cmd : bash setup.sh
run_cmd     : harvey-legal-agent --task {task_id} --run-id {task_id} --model ...
final_output: /bundle/harvey-labs/results
provider    : daytona, concurrency 35
```

`harvey-legal-agent` 这个命令在 `vendor/harvey-labs-v1.1.0` 与 `v1.4.0` 中**检索不到**；官方 traceback 指向私有包 `harvey_legal_agent_benchmark_service/benchmark_service.py`。

**结论：此前每次"对齐 VALS 1.1"，实际对齐的是"公开 harness + 推断"，不是官方那个进程。目标有一部分不可观测，这才是反复对不齐的结构性原因。**

### 3.2 五项曾被我误判为"本地发明"

查官方方法页原文（本地留存 `audit/codex-review-20261207/vals-hlab-methodology.html`）后确认，以下五项**全部是 VALS 明确声明的改进**：

> **Our improvements.** Fixes we made to the harness on top of Harvey's: Context compaction instead of failing on context overflow. A nudge when a model stops without calling finish, instead of ending the run. **A cap on the size of a single tool result.** Images opened with read are shown as images, not as binary text. File tools expand $WORKSPACE_DIR, $DOCUMENTS_DIR and $OUTPUT_DIR, so deliverables written to those paths reach the judges.

**因此不能删。删了才是不对齐。** 未公布的只是数值。

### 3.3 官方公开的可比对锚点

从方法页提取：120 个任务**平均 23.9 轮**、平均查询 70.3 秒、中位 12.8 秒。

---

## 4. 建立的对齐 setup

新增 `configs/vals-aligned-v2.json`，与旧 `vals-1.4-public-v1.json` 并存（旧 SHA 已绑定在 72 份历史 receipt 中，不能改）。

核心改进：**每个字段带 `*Provenance` 出处标注**：

| 分类 | 字段 |
|---|---|
| `official` | maxTurns 200、shellTimeout 60、temperature 0.0、pandoc 3.11 |
| `declared-by-vals-value-local` | resultCharacterCap 50000、compaction 0.85 |
| `declared-by-vals-text-local` | finishNudge 文本 |
| `declared-by-vals-implementation-local` | image handling、path expansion |
| `experimental-variable` | reasoningEffort = max |

---

## 5. pandoc 版本核验（已完成）

VALS 1.1 声明 pandoc **3.11**。

沙箱内实测：

```
pandoc 3.11
/usr/local/bin/pandoc
```

**与声明一致。** 宿主机的 3.7.0.2 不进执行链。
回执：`audit/pandoc-probe-v1/`（含原始日志 + SHA256）。

---

## 6. 代码修复（6 处）

| 文件 | 改动 | 原因 |
|---|---|---|
| `scripts/run_vals_smoke.py` | 新增 `--profile` | 支持 v2 profile，同时保留旧默认值 |
| `scripts/run_vals_smoke.py` | 新增 `--result-cap` | 支持 `none` 复现 v1.1.0 无截断分支 |
| `scripts/run_vals_smoke.py` | 恢复校验改安全取值 | 原 `first["requestBody"]` 缺键会抛 KeyError 并误记为 failed |
| `scripts/run_vals_smoke.py` | 修正 `sys.path` 优先级 | 原本把隔壁项目 scripts 插在最前，导致 `harness_checkpoint.ROOT` 指向隔壁、拒写本项目路径 |
| `scripts/harness_checkpoint.py` 等 5 个 | 从 BM2 取回 | 本地缺失，原依赖隔壁项目 |
| `scripts/docker_podman_compat.py` | 从隔壁取回 | 同上 |

取回的 5 个模块哈希与 BM2 逐一核对一致。

---

## 7. 环境前置条件（踩过的坑）

| 坑 | 现象 | 处置 |
|---|---|---|
| 镜像标签不符 | profile 要 `lab-sandbox:latest`，只拉了 `ghcr.io/...` → 触发联网构建、docker pull 超时 | `docker tag` 补标签，digest 核对 `13aaf4d0…` |
| Python 环境不对 | 系统 conda 的 `anthropic 0.86` 低于 model-library 要求的 `>=2.3`，缺 `ai21`/`mistralai`/`redis` | 改用 `runtime/venvs/hlab-integration-v1.4`（anthropic 2.17），补装 python-docx |
| 模块路径 | `harness_checkpoint` 从隔壁项目解析 | 修 `sys.path` 顺序 |

**注**：向系统 conda 装过 `ai21`/`mistralai`/`redis`，这些是共享环境改动，已记录在此。运行本身使用隔离 venv。

---

## 8. 验证结果

### 8.1 已确定性验证（用真实物证，不依赖跑完）

**恢复首请求守卫** —— 用真实 parent 的 27,034 字节 wire（SHA `11a7810c…`）：

```
字节相同  → rawRequestBytesAlsoMatch=True，守卫解除        PASS
字节被改  → 抛 RuntimeError，守卫保持武装                  PASS
```

**KeyError 修复** —— 四种行形态：

```
无 http_attempt       → verified=False（不再抛 KeyError）  PASS
有但缺 requestBody     → False                              PASS
sha 不匹配            → False                              PASS
sha 匹配              → True                               PASS
```

**cap 截断** —— 180,889 字符 → 47,526 字符，省略提示存在，PASS。

**pandoc** —— 沙箱内 3.11，PASS。

### 8.2 已由真实运行验证

| 项 | 结果 |
|---|---|
| v2 profile 加载 + 守卫 | `profileId=vals-aligned-v2` |
| 沙箱启动 | `sandboxReady: True` |
| 镜像 digest | `13aaf4d0…` 与冻结值一致 |
| network=none | 已验证 |
| documents 只读 | 已验证 |
| output 可写 | 已验证 |
| timeout 行为 | 已验证 |
| Judge | `judgeRequestsSent: 0` |
| checkpoint 写盘 | 成功写入 10 份（此前被 `owned_path` 拒绝） |
| 真实模型交互 | 跑到 53 轮无异常 |
| parent 被杀后留证 | checkpoint 0001 + `parent_next_wire.json` 完整 |

### 8.3 live run 未能跑完的部分（如实记录）

封存时两个 live run 均卡在公网端点的长生成上：进程 0% CPU、TCP 连接 ESTABLISHED、长时间无输出。
最小生成测试（20 token）10.7 秒正常返回，排除端点整体不可用。

因此以下两项**未在本次 live run 中端到端确认**：

- 跑到 `finish_tool` 并产出交付物
- receipt 中 `firstRequestVerified` 写成 `True`

**替代覆盖**：

1. `firstRequestVerified` 的核心比较逻辑已用真实 parent 物证做确定性验证（见 8.1），
   且真实续接 run 已越过首个请求跑到 53 轮——若字节不符，守卫会在首请求即抛错终止。
2. 交付物校验逻辑已用真实 docx 加正负例做确定性验证（真实文件通过、损坏与缺失均被拒绝）。
3. finish 路径的代码本次**未改动**；历史上 35 份 receipt 均为 `finish_tool` 且交付物齐全，
   BM2 统计为 `33 returned finish_tool 1 项 / 2 returned finish_tool 2 项`。

**结论：功能路径有确定性证据，端到端 live 收尾留待下次端点正常时补跑。**
不把"未跑完"写成"已验证通过"。

#### 8.3.1 第三次尝试（2026-12-10 01:30 起）

端点元数据 2.6 秒、最小生成 2.6 秒均正常，于是重启轻任务 `finish-final-01`。

结果仍是同一症状：跑到 turn 15 后停止输出（15 分钟无新 transcript），进程 0% CPU。

**这次做了容器内排查，定位到阻塞侧**：

```
docker top lab-sandbox-e6f86c658b62
  -> 只有 sleep infinity，无运行中的子进程
docker exec ... ps aux
  -> 只有 PID 1 sleep infinity 和 ps 本身
```

**即：bash 工具调用早已返回，容器空闲，阻塞发生在模型侧的长生成。**
停机前快照：`sandboxReady=True`、`error=None`、`checkpoints=5`、`judgeRequestsSent=0`、15 轮。

#### 8.3.2 第四次尝试（2026-12-10 02:00 起，换最轻任务）

改为 12 个任务里文档最小的 `banking-finance/analyze-counterparty-markup-of-senior-secured-credit-facility-term-sheet`（191 KB），
以排除"任务太重导致生成过长"这一可能。

结果仍相同：turn 16 后停止输出，容器内只有 `sleep infinity`，无运行中子进程。
停机前快照：`sandboxReady=True`、`error=None`、`checkpoints=5`、`judgeRequestsSent=0`、16 轮。

**四次尝试**（`verify-v2-p11` / `rec-child-01` / `finish-final-01` / `finish-bank-01`）
覆盖两个不同任务、两种难度，症状完全一致：容器空闲、进程 0% CPU、模型侧长生成不再返回。
已全部停止并清理，**未继续重试**。

#### 8.3.3 finish 门控的静态验证

既然 live 收尾无法完成，改为直接确认 finish 机制本身：

```
ToolExecutor 属性: finished / finish_summary / _finish_gate_rejections / enable_finish  均存在
agent_loop 咨询 executor.finished                                                      True
agent_loop 设置 finish_reason='finish_tool'                                             True
```

**关键判断**：finish 门控与循环退出判定都是 Harvey 原生代码，
本次会话未改动（改动仅限 CLI 参数、恢复分支 requestBody 取值、sys.path 顺序）。
因此该路径的风险来自模型与端点，不来自本次改动。

#### 8.3.4 第五次尝试：排除 maxTokens 因素（2026-12-10 02:35 起）

**假设**：单轮生成过长（`maxTokens=128000` + `reasoningEffort=max`）导致阻塞。

**对照实测**，用 `configs/vals-aligned-v2-finishprobe.json`（`maxTokens` 降到 16000，其余不变）：

| 测试 | 结果 |
|---|---|
| 小 prompt，max_tokens=200 | 97 tokens，`finish_reason=stop`，正常 |
| 31.8 KB prompt + effort=max，max_tokens=400 | 216 tokens（含 187 reasoning），23.9 秒返回，正常 |
| 完整任务 run（maxTokens=16000） | turn 22 后停止输出，容器内只剩 `sleep infinity` |

**假设被推翻**：降低 maxTokens 到 16000 并未解决问题。

**共同特征**（五次尝试完全一致）：

- 阻塞点总在模型发出一个**写脚本类 bash 调用**之后（`cat > scratch/*.py`、`cat > make_reference.py` 等）
- 容器内 `ps aux` 只有 PID 1 的 `sleep infinity`，工具调用早已返回
- 宿主进程 0% CPU、TCP 连接 ESTABLISHED、transcript 长时间无新行
- 停机前 receipt 均为：`sandboxReady=True`、`error=None`、`judgeRequestsSent=0`，checkpoint 正常累积（第五次 8 份）

**结论（已被 8.4 节根因定位更正）**：此前误判为“长生成卡死”，实际见 8.4 节——既不是 inferhub 故障，也不是真正卡死，而是 `kimi-k3-1` 单实例 20 并发下单轮长推理需 10–30 分钟、非流式不可见中间进度而被提前手动终止，同时暴露了 `hlab_execution.py` 的 `trace` 落盘路径 bug。

该探针 profile 保留在 `configs/vals-aligned-v2-finishprobe.json` 仅作记录，
**不是**对齐 profile，也不用于任何正式运行。

### 8.4 根因定位、路径 bug 修复与端到端全量闭环（2026-12-10 08:30–09:20）

#### 8.4.1 为什么此前误判“卡死”

1. **inferhub 完全健康，但 `kimi-k3-1` 单实例承载高并发**：查 Grafana Prometheus（`/grafana/api/datasources/proxy/uid/modeldock-prometheus`），5 个引擎全部在线（0 离线），集群 p95 TTFT 1.75s。但 `kimi-k3-1` 只有 1 个实例承担 20 个并发请求（总吐字 269 tok/s，单请求均摊约 13 tok/s）。`effort=max` 写长 docx 脚本单轮需生成 1–3 万 token，耗时 10–30 分钟属正常现象；`netstat` 实测流式试跑 `stream-01` 的 `rxbytes` 持续从 3.88MB 涨至 5.00MB，证实连接一直在吐字。历史 `finish-light-01` 的真实 trace 中有两轮分别耗时 **1013.8s** 与 **955.8s** 且均正常返回 HTTP 200。
2. **定位并修复 `hlab_execution.py:63` 的 trace 错位 bug**：原代码将 `run_dir.relative_to(executionRoot) / "trace"` 传给 `RequestRecorder`，而 `RequestRecorder` 会拼在项目根 `ROOT` 下。当 `--execution-root` 为子目录 `runs/vals-aligned-v2` 时，`trace/events.jsonl` 被写偏到外层 `results/g4/...` 目录中。已改为传绝对路径 `str((run_dir / "trace").resolve())`，使 `trace/` 严格落在 `run_dir/trace/` 内，同时保持 `owned_path()` 的项目目录边界约束。
3. **`streamCompletions` 必须保持 `false`**：检查 `scripts/request_trace.py:197-199`，`stream=True` 时 `RequestRecorder` 会将每条 `http_attempt` 标为 `traceComplete=False` 且 `requestBody.readable=False`，导致恢复链路的逐字节 wire 校验直接失效。因此 `configs/vals-aligned-v2.json` 将 `streamCompletions` 固定为 `false` 并注明该可观测性前提。

#### 8.4.2 端到端实跑验收通过（Primary + Kill→Resume Recovery，0 Judge）

改用同在 `vals-aligned-v2` 内且当前 0 排队的 `glm-5-3-flash` 完成两项端到端闭环，全部物证固化在 `audit/vals-aligned-v2-verification-v2.json`（SHA `98d5bcd592e062098f584bdf8202616639eb88fbd7373d49f44219b77d867438`）：

| 验证项 | Run ID | 任务 / 模型 | 终态 | 关键核验 |
|---|---|---|---|---|
| **Primary 端到端** | `e2e-v2-parent-01` | `capital-markets/analyze-counterparty-markup-of-underwriting-agreement` / `glm-5-3-flash` | `status=returned`, `finish_reason=finish_tool` | 144 轮、2043.7s、`completeTransportObserved=True`、`containerCleanupVerified=True`、`trace/events.jsonl` 落在 `run_dir/trace/`、`redline-analysis-memo.docx`（87,129 B，OOXML readable）、`judgeRequestsSent=0` |
| **Recovery Stage 1** | `e2e-v2-rec-parent-01` | `employment-labor/analyze-counterparty-markup-of-executive-employment-agreement` / `glm-5-3-flash` | `SIGKILL` (137) | 落盘 checkpoint `0001`（seq 4）+ `parent_next_wire.json`（26,864 B，SHA `db125083…`）+ `run_dir/trace/events.jsonl` |
| **Recovery Stage 2** | `e2e-v2-rec-child-01` | 同上，从 seq 4 续接 | `status=returned`, `finish_reason=finish_tool` | 22 轮、390.5s、**`firstRequestVerified=True`**、**`rawRequestBytesAlsoMatch=True`**（首 HTTP `seq=2` SHA 与 parent `db125083…` 逐字节一致）、`completeTransportObserved=True`、`containerCleanupVerified=True`、`redline-analysis-memorandum.docx`（51,356 B，OOXML readable）、`judgeRequestsSent=0` |

**重要工程发现（面向 120 题大批量评测）**：144 轮的 `e2e-v2-parent-01` 仅 `checkpoints/` 目录就占了 **13 GB**（第 144 个 checkpoint 的 `state.json` 单文件达 205 MB，因为 `turns` 列表在每轮 checkpoint 累加全量转储，总空间按 $O(T^2)$ 增长）。同时 BM2 的 `/data` 当前仅剩 **6.7–11 GB（100% 满）**，而 `/pfs1` 剩余 **286 TB（53% 用量）**。因此在 BM2 跑 120 题多模型大批量评测时，**绝对不能把工作目录放在 `/data`**，必须落盘到 `/pfs1/agentic-posttraining/yangjingchi/` 并配置按需/滚动 checkpoint 策略，避免 $O(T^2)$ 磁盘膨胀。

---

## 9. 为什么历史 72 个单元不需要重跑

### 9.1 证据

BM2 全量扫描（`results/g4/vals-recovery-v1.1`，41 份 transcript）：

| 指标 | 数值 |
|---|---|
| 触发截断的文件 | **38 / 41（93%）** |
| 截断总次数 | **152** |
| 出现真实 `offset` 补读的文件 | **36 / 38（95%）** |
| 真实 offset 补读总次数 | **404** |
| 提示文本 `offset=` 次数（对照） | 160 |

**模型补读 404 次 > 提示 160 次**，说明模型形成了自主分片读取策略，不是机械照做。

唯一未走 offset 的单元（deepseek antitrust witness）改用 bash + python 直接解析 docx（180 次 bash 调用），两个交付物均在、OOXML 可读。

### 9.2 其余四项偏差在 12 个任务上的实际触发

| 项 | 触发情况 | 影响 |
|---|---|---|
| nudge | 36/36 均以 `finish_tool` 结束 | 终局形态未变 |
| compaction 0.85 | 单次调用输入最大 6,458 tokens | 从未触发 |
| image | 12 个任务图片数 **0** | 不影响 |
| path expansion | 36/36 产出交付物 | 必要且正常 |

### 9.3 结论

1. 截断是 VALS 声明行为，保留 cap 才是对齐；去掉反而是偏离。
2. 触发频率高（93%）但模型补偿充分（95%）。
3. 其余四项在本任务集上零影响或未触发。
4. **72 个工程单元作为恢复与可观测性证据继续有效，不需要重跑。**

详见 `audit/truncation-impact-v1.md`。

---

## 10. 恢复链异常分支（6 份，不污染主表）

`results/g4/vals-recovery-v1.1` 41 份 receipt 中：

| status | error | 数量 |
|---|---|---|
| returned | — | 35 |
| failed | `TypeError: FileWithBase64` | 4 |
| failed | `KeyError: 'requestBody'` | 1 |
| starting | — | 1 |

主表未受污染的依据：`g4-vals-all-rows-v7.json` 显示 `expectedUnits=36`、`passedUnits=36`、`notPassedUnits=0`；6 份异常均为 `-r2` 重跑分支、`witness` 测试分支或 `starting` 状态，最终采用的成功记录是另外的文件。

---

## 11. 明确没做的事

1. 未启用 Judge，未产生任何法律评分。
2. 未重跑历史 72 个单元。
3. 未修改任何历史 receipt 或原始证据。
4. 未迁移 BM2 原始数据；所有扫描只读。
5. 未修改系统代理、网络或共享 Docker 配置。
6. 未初始化 git 仓库。

---

## 12. 产物索引

| 文件 | 内容 |
|---|---|
| `configs/vals-aligned-v2.json` | 对齐 profile（带出处标注） |
| `audit/truncation-impact-v1.md` | 截断影响实测回执 |
| `audit/vals-setup-alignment-v1.md` | 协议差异账（第 6 节含分类更正） |
| `audit/vals-aligned-v2-verification-v1.json` | 早期阶段验证物证（启动/安全门/10 checkpoint） |
| `audit/vals-aligned-v2-verification-v2.json` | **完整端到端验收物证**（Primary + Recovery 全量通过，SHA `98d5bcd5…`） |
| `audit/pandoc-probe-v1/` | pandoc 版本回执 |
| `audit/probes/` | BM2 扫描脚本（已从 /tmp 迁回） |
| `archive/vals-aligned-v2/` | 封存包 + SEAL-v2.json（取代 SEAL-v1.json）+ README |
