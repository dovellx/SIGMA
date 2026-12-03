# Proposal: Judgment Kernel MVP、独立 Ledger 与事件治理协议

> **变更类型**：`architecture` / `capability`

## Why

SIGMA 规划中的工具安全门禁（`tool.risk` / `tool.approval`）、上下文准入与遗忘（`tool.admission` / `context.forget`）、防过早停止验证（`turn.completion`）、多 Agent 编排治理以及三层记忆门控，都依赖同一套可插拔的双系统裁决内核、追加式 Shadow Ledger 与携带多 Agent 身份三元组的事件流契约。当前仓库仅有原 Tau 的主循环、会话树与局部诊断 `run_id`，缺少统一裁决引擎、单条/小批量确定性回放能力与跨 Agent 事件溯源字段；若直接在业务钩子中零散硬编码规则或 LLM 调用，将导致无法按 `shadow → active` 渐进验证、难以做零网络确定性回归，也会为后续多 Agent 与评测适配埋下耦合债务。

## What Changes

- **新建可移植裁决内核包 `src/sigma_kernel/`（严格叶节点架构，仅依赖 Python 3.12 stdlib + `pydantic`，零 `tau_*` / `anyio` / UI / CLI / 路径硬编码依赖）**：
  - 定义强类型声明式决策契约 `DecisionSpec`（同步回调、`@dataclass(frozen=True, slots=True)`）、三类问题与回答原语（`boolean` / `choice` / `score`，支持可选问题级 `capability` 覆盖；`choice` 默认强制校验包含逃生选项）、`Capability` / `CacheImpact` / `LatencyClass` 元属性、封闭 `JudgeErrorKind` 词表，以及 `mypy --strict` 友好的策略原语（`three_zone`、`pick_choice`、`score_level`、`score_at_least`、单成员 `Enum` 哨兵 `ABSTAIN`、`neutral_answer`）。
  - 实现 `DecisionEngine`：明确 `modes > default_mode=="off" > built_in_modes > default_mode` 全序优先级、`acts_in_shadow` 语义与 `off` 在 `build_state` 之前全入口零开销短路（覆盖 `decide`/`decide_shadow_async`/`decide_soft`/`decide_hard`/`decide_many` 且整批不写账）；拆分为无副作用评估 `_evaluate` 与单点落盘 `_record` 支撑四类无歧义入口（`decide`、`decide_shadow_async`、`decide_soft` 原子 `caller_timed_out` 判 `late`、`decide_hard` 无双写硬取消）与批量 `decide_many`（含取消时兄弟任务收敛）；统一执行两阶段脱敏流水线（`build_state → to_json_value 归一化 → 阶段一静态形制脱敏与规范 SHA-256 摘要 → 阶段二环境变量密文脱敏 → JudgeRequest`），使回放摘要不受运行机环境变量影响；支持按点路由（`set_judge_for`）、fail-open 异常隔离（含 `build_state`/`questions_for`/`policy` 隔离，绝不吞没 `asyncio.CancelledError` 或父 `CancellationToken` 取消）与幂等 `aclose(drain_timeout_s)` 后台任务收尾（含 `_closed` 防重入与任务异常回收）。
  - 实现分层裁决与调度组件：`RuleJudgeProvider`（进程内快路径，未命中交由下一层）、`LLMJudgeProvider`（通过极简 `JudgeModelClient` 协议适配任意 `tau_ai` `ModelProvider` 与 `FakeProvider`，严格 JSON 解析并校验非有限浮点/`bool`/概率分布，并在 `tau_coding` 提供专用轻量 Judge Provider 工厂以关闭重试与按底层能力限制思考/输出预算）、Capability-only `CascadeJudge`（仅按能力信任与故障级联，禁止按低置信度升级到大模型，明确混合故障降级与错误优先级，预留 `CalibrationCurve` 与 ONNX/Laya/Jev 协议槽位）、与 `DecisionEngine` 共享单调时钟且基于纯同步无锁临界区动态重排的 `JudgeQueue`、统一凭据脱敏 `redact_patterns_json` / `redact_known_json`，以及确定性替身 `FakeJudgeProvider` 与整联回放 `ReplayJudgeProvider`。
- **建立追加式独立 Ledger 持久化与闭环反馈契约**：
  - 定义 `LedgerRecord = JudgmentRecord | JudgmentOutcomeRecord`：`JudgmentRecord`（`sigma.decision` v1，完整包含 UUIDv4 `id`、UTC ISO-8601 `Z` 格式 `timestamp`、`agent_id / parent_id / run_id / session_id`、`origin`、封闭词表 `source` / `reason`、`has_judged` / `judged` / `differs`、`queued_ms`、`late`、`tiers`、`answers: dict[str, Answer] | None`、冻结 Schema 的 `BatchSummary` 及 `<=8` 项回放明细、`state_digest` + `questions_digest` 与默认关闭的脱敏 `state`/`questions`）和完整 Schema 的 `JudgmentOutcomeRecord`（`sigma.outcome` v1：`permission / mark / followed / refetch`）。
  - 实现 `LedgerSink` 协议（接收 `LedgerRecord`）、`MemoryLedger`（定长 FIFO 环形缓冲 + `decisions()` 视图）、`JsonlLedger`（构造期零磁盘 I/O、首次 `append()` 延迟建目录与文件、通过 `threading.Lock` + `asyncio.to_thread` + 跨进程文件锁原子写单行）与 `CompositeLedger`；写失败不阻断裁决但 MUST 递增错误计数、记录最近错误并输出 `JudgeWarning(type="ledger_write_failed")`。
  - 在 `tau_coding` 会话适配层按 `JsonlSessionStorage.path` 同目录派生 `<stem>.ledger.jsonl`（默认会话 `default.jsonl` → `default.ledger.jsonl`，新建会话 `{id}.jsonl` → `{id}.ledger.jsonl`），无文件内存会话仅挂载内存 `MemoryLedger` 不落盘；在 `SessionManager.validate_session_id` 中保留 `*.ledger` 后缀与 `"archive"` 防止自定义 `--session-id` 与旁路账本同路径碰撞；在 `CodingSession` 会话切换（`resume` / `new_session` / `_adopt_replacement`）时自动重绑旁路账本与事件桥接。
- **扩展统一事件流与扩展钩子协议（包含可见 wire 扩展）**：
  - 在 `src/tau_agent/events.py` 引入公共基类 `BaseAgentEvent(WireModel)`，为全部 `AgentEvent` 与 `src/tau_coding/events.py` 的 `SessionOwnEvent` 增加可选字段 `agent_id`、`parent_id`、`run_id`（wire 别名 `agentId`、`parentId`、`runId`；直接构造事件默认为 `None`）。
  - 在 `AgentHarness` 同步入口初始化 `_active_run_id` 并在 `_run()` 单次填空白盖章（fill-if-None）同时覆盖 `yield`、`_notify`（含 `finally` 取消修复消息），且通过 per-run 事件队列将运行中 `emit_event()` 注入的 `JudgmentRecordedEvent` 实时合流到 `_run()` 异步生成器 `yield` 流（确保抵达 `--mode json`、`--mode rpc` 与 TUI），同时对订阅者异常做单点隔离且绝不覆写迟到 `JudgmentRecordedEvent` 原三元组。
  - 在 `CodingSession` 仅在确认启动新 Agent Run 时生成单一 `run_id`（`continue_()` 先守卫 `is_running`；运行中 `steer`/`follow_up` 复用 `_active_run_id`；独立于 TUI 内部整数计数器 `_prompt_run_id`），通过统一的 `_stamp_session_event()` 覆盖全部 `SessionOwnEvent`（含 4 处 `SessionAgentEndEvent` 透传、overflow/failover 重试、`_active_turn_index` 追踪与 `build_judgment_context()`），贯穿至 `AgentSettledEvent`。
  - 在 `src/tau_agent/events.py` 新增明确全字段签名的脱敏裁决事件 `JudgmentRecordedEvent`（`type="judgment_recorded"`，不含 `state`/`questions`），由 `tau_coding` 侧 `EventEmittingLedgerSink`（仅处理 `JudgmentRecord`、忽略 `JudgmentOutcomeRecord`）映射构造后经 `AgentHarness.emit_event()` 广播，保持 `sigma_kernel` 零 `tau_*` 依赖。
  - 在 `src/tau_coding/extensions/api.py` 与 `src/tau_coding/extensions/runtime.py` 将 `"judgment_recorded"` 纳入 `AGENT_EVENT_TYPES`，并为扩展侧 `TurnStartEvent` / `TurnEndEvent` 补充并透传 `agent_id / parent_id / run_id`。
  - 在 `src/tau_coding/rpc.py` 仅对流式 `BaseAgentEvent` 载荷启用 `exclude_none=True`（递归省略事件及其嵌套模型中的所有 `None` 字段，不影响非事件 RPC 响应字典），并在 `RpcServer.run()` 与 `cli.py` 全部退出路径用 `try ... finally` 兜底 `session.aclose()`。
- **应用层最小端到端接线与打包配置同步**：
  - 在 `tau_coding` 会话层挂载可选 `DecisionEngine`（显式区分会话自有与外部注入所有权，并在 `_close_owned_resources()` 最前阶段排空自有引擎）、独立旁路 Ledger、`tau_ai` Judge Provider 工厂与 `TauAiJudgeModelClient` 薄适配器。
  - 更新 `pyproject.toml` 将 `src/sigma_kernel`（含 PEP 561 `py.typed`）纳入 wheel 打包与 `mypy --strict` 检查，并增加覆盖 `src/sigma_kernel/` 与 `src/tau_agent/` 的 AST 白名单导入与程序化路径构造红线测试。

## Delta vs. 现有代码

| 处置方式 | 目标文件 / 模块 | 说明 |
| --- | --- | --- |
| **新增模块** | `src/sigma_kernel/`（`types.py`、`policy.py`、`decision.py`、`providers.py`、`cascade.py`、`queue.py`、`redact.py`、`ledger.py`、`engine.py`、`__init__.py`、`py.typed`）及 `tests/test_sigma_kernel_*.py` | 独立叶节点裁决内核与 Ledger 包，**仅依赖 Python 3.12 stdlib + `pydantic`**，严禁导入 `tau_*`、`anyio`、`textual`、`rich`、`typer` 或构造本地配置路径。 |
| **扩展复用** | `src/tau_agent/events.py`、`src/tau_agent/harness.py`、`src/tau_agent/__init__.py` | 抽取 `BaseAgentEvent` 扩展 `agent_id / parent_id / run_id`，新增全字段明确类型的 `JudgmentRecordedEvent`；在 `AgentHarness` 同步入口赋值 `_active_run_id`、单次填空白盖章、支持 `emit_event` 隔离广播并与 `_run()` 异步生成器队列合流。 |
| **扩展复用** | `src/tau_coding/judgment.py`（新增）、`src/tau_coding/events.py`、`src/tau_coding/session.py`、`src/tau_coding/session_manager.py`、`src/tau_coding/rpc.py`、`src/tau_coding/cli.py`、`src/tau_coding/extensions/api.py`、`src/tau_coding/extensions/runtime.py`、`pyproject.toml`、`tests/test_package_metadata.py` | 新增 `judgment.py`（`create_judge_provider`、`TauAiJudgeModelClient`、`EventEmittingLedgerSink`、`sidecar_ledger_path_for_storage`）；`session_manager.py` 禁止 `*.ledger` / `"archive"` 自定义 ID；`session.py` 统一 `SessionOwnEvent` 盖章、`run_id` 与 `_active_turn_index`、`resume`/`new_session`/`_adopt_replacement` 账本与桥接重绑、引擎所有权与 `_close_owned_resources()` 优先排空；`rpc.py`/`cli.py` 补齐事件 `exclude_none=True` 与退出 `try...finally` 兜底 `session.aclose()`；`extensions/{api,runtime}.py` 登记 `judgment_recorded` 并透传扩展 Turn 三元组；`pyproject.toml` 与包元数据测试纳入 `sigma_kernel` 及 `py.typed`。 |
| **保留不动** | `src/tau_ai/`、`src/tau_agent/loop.py`、`src/tau_agent/session/`、`src/tau_coding/tools.py`、`src/tau_coding/tui/`、`src/tau_coding/rendering/plain.py`、`src/tau_coding/rendering/transcript.py` | 不修改 `tau_ai` 与 `loop.py` 逐处 `yield`，不改动会话 JSONL 树格式与回放，不改动 TUI 交互与 `_prompt_run_id` 计数器。 |
| **删除替换** | 无 | 纯增量内核与协议基座建设，不引入冗余兼容层或僵尸代码。 |

## Capabilities

### New Capabilities

- `judgment-kernel`: 定义 `sigma_kernel` 声明式决策点契约、`boolean`/`choice`/`score` 原语与策略阈值边界、`off`/`shadow`/`active` 全序优先级与全入口零开销短路、四类执行入口与无双写硬超时、封闭 `JudgeErrorKind` 与回调异常隔离、`RuleJudge` + `LLMJudge`（含 `tau_coding` 轻量 Provider 工厂与严格 JSON 校验）+ Capability-only `CascadeJudge`、共享时钟无锁 `JudgeQueue` 与取消传播（含父 `CancellationToken` 检测）、脱敏与规范摘要流水线、幂等后台收尾及严格叶节点架构边界。
- `judgment-ledger`: 定义追加式 `JudgmentRecord`（`sigma.decision` v1）与 `JudgmentOutcomeRecord`（`sigma.outcome` v1）完整 Schema、`LedgerRecord` / `LedgerSink` 协议、批量 `BatchSummary` 裁剪边界、延迟建文件与跨进程锁原子 JSONL 写、多 Sink 容错与写失败可观测性、基于 `JsonlSessionStorage.path` 的 `<stem>.ledger.jsonl` 旁路文件（含 `*.ledger` ID 保留、会话切换重绑与内存会话语义），以及基于 `(state_digest, questions_digest)` 的整联 FIFO 确定性回放契约。
- `agent-event-protocol`: 定义跨 Agent 身份三元组在 `AgentEvent`、`SessionOwnEvent` 与扩展 `TurnStartEvent`/`TurnEndEvent` 中的字段、单点盖章与单次 run `run_id` 生命周期契约（含 `CodingSession` 全量 `SessionOwnEvent` 盖章与 `SessionAgentEndEvent` 透传）、`AgentHarness.emit_event()` 订阅者隔离与 `_run()` 异步生成器合流发射脱敏 `JudgmentRecordedEvent` 的边界，以及 `--mode json` 与 `--mode rpc` 事件流 wire 递归 `exclude_none=True` 序列化契约。

### Modified Capabilities

<!-- 无既有 openspec/specs/（cli-identity / workspace-paths）的行为契约发生变化 -->

## Out of Scope（非目标）

- **不实现业务安全门禁与权限运行模式**：不接入 `tool.risk`、`tool.approval`、`safe / auto-judge / yolo` 模式切换、无头 `ask` fail-closed 拦截逻辑或 TUI 审批弹窗（归属后续 `03-tool-safety-and-modes`）。
- **不实现上下文指针存储与遗忘/压缩机制**：不引入 `sigma_memory`、L1 `PointerStore`、`recall` 工具、`tool.admission`、`context.forget` 或 `transform_context` 钩子。
- **不实现 `finish_turn` 防过早停止验证或业务 Prompt 改写**：不引入 `turn.completion` / `turn.continue`。
- **不覆盖大批量（`batch.size > 8`）逐项回放与按层级子集局部回放**：为控制账本文件体积与回放复杂度，`decide_many` 超过 8 项的批次不保留逐项摘要与回答；`ReplayJudgeProvider` 仅面向整条引擎级联的全请求 `(state_digest, questions_digest)` 回放，不支持在修改 `RuleJudge` 规则后对剩余 LLM 问题子集做局部回放。
- **不修改 `src/tau_ai/` Provider 协议**：不对 `ModelProvider.stream_response` 增加按次重试/思考参数，也不修改 `OpenAICodexProvider` 等底层协议（底层不支持的思考/输出上限由外层硬超时与 `CancellationToken` 兜底）。
- **不实现独立 `sigma ledger` CLI 报表命令或在线校准曲线拟合工具**：MVP 仅落好 Ledger 持久化与回放基座。
- **不接入本地 ONNX / Laya / Jev 专有推理服务，也不实现多 Agent 编排器与子 Agent 调度**。

## Impact

- **代码与打包**：新增独立叶节点包 `src/sigma_kernel/`（含 `py.typed`）；小幅扩展 `src/tau_agent/`（`events.py`、`harness.py`）与 `src/tau_coding/`（新增 `judgment.py`，扩展 `events.py`、`session.py`、`session_manager.py`、`rpc.py`、`cli.py`、`extensions/api.py`、`extensions/runtime.py`）；更新 `pyproject.toml` 与 `tests/test_package_metadata.py`。
- **兼容性与可见协议变化**：
  - **Python 构造兼容**：直接构造任意既有 `AgentEvent`、`SessionOwnEvent` 或扩展 `TurnStartEvent`/`TurnEndEvent` 仍可省略三元组参数（均默认为 `None`）。
  - **Wire 协议变化**：经 `AgentHarness` / `CodingSession` 运行期间，通过 `--mode json` 与 `--mode rpc` 流出的每条事件（含 `agent_end`、compaction、auto-retry、judgment_recorded 与 `agent_settled`）都会携带 `"agentId"` 与 `"runId"`（子 Agent 另带 `"parentId"`），且 RPC 对 `BaseAgentEvent` 及其嵌套模型递归省略值为 `None` 的可选字段（与 `--mode json` 对齐，不影响非事件 RPC 命令响应中显式返回的 `null`）。既有消费端若对 RPC 事件 JSON 做精确键集合相等断言或依赖事件内显式 `null` 可选字段，需同步适配。
  - **Session ID 保留后缀**：自定义 `--session-id` 禁止以 `.ledger` 结尾（不区分大小写）或使用 `"archive"`，避免与旁路账本同路径冲突。
  - **零开销默认与会话树无侵扰**：未挂载引擎或 `default_mode="off"` 时，所有执行入口均在 `build_state` 之前即短路返回，零额外模型调用、状态构造与磁盘 I/O；`JsonlLedger` 首次写盘前零文件系统副作用；既有会话 `.jsonl` 文件、`/tree` 分支导航、Compaction 与工具历史修复行为完全不受影响。
- **验证门禁**：不新增第三方运行时依赖；所有核心测试沿用仓库 `@pytest.mark.anyio` 惯例，使用 `FakeJudgeProvider`、`ReplayJudgeProvider`、`tau_ai.fake.FakeProvider` 与极简门控 `ModelProvider` 替身并借助共享单调时钟实现零网络、零墙钟抖动的确定性验证，通过 `uv run pytest`、`ruff`、`mypy --strict` 与 `openspec validate 02-judgment-kernel-mvp --strict`。
