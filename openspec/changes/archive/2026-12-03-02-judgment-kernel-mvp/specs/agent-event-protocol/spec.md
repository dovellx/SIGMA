# agent-event-protocol Specification

## Purpose

定义 SIGMA 跨 Agent 身份三元组（`agent_id`、`parent_id`、`run_id`）在核心事件、会话事件与扩展钩子中的统一协议、单点盖章与单次运行生命周期契约、宿主层桥接发射脱敏 `JudgmentRecordedEvent` 并合流至前端流的边界，以及 `--mode json` / `--mode rpc` 事件流 wire 序列化规范。

## ADDED Requirements

### Requirement: Unified multi-agent identity fields across agent, session, and extension events
`tau_agent` 全部 `AgentEvent` 与 `tau_coding` 全部 `SessionOwnEvent` MUST 继承 `BaseAgentEvent(WireModel)`，声明可选字段 `agent_id: str | None = None`、`parent_id: str | None = None`、`run_id: str | None = None`（JSON 别名 `agentId`/`parentId`/`runId`，兼容双格式反序列化）。扩展 `TurnStartEvent`/`TurnEndEvent` MUST 增加同名字段并由 `ExtensionRuntime._on_agent_event` 原样透传；直接构造上述任意事件省略三元组 MUST 向后兼容。

#### Scenario: Existing event and extension dataclass construction remains backward-compatible
- **WHEN** 不传身份参数直接构造 `AgentStartEvent()`、`AgentSettledEvent()` 或扩展侧 `TurnStartEvent(turn_index=0, timestamp=1)`
- **THEN** 构造均成功且三元组字段均为 `None`

#### Scenario: Extension turn hooks preserve identity triad from AgentHarness events
- **GIVEN** 扩展订阅了 `turn_start` 与 `turn_end` 事件，且 `AgentHarness` 以 `agent_id="worker-1"`、`parent_id="main"` 运行
- **WHEN** `ExtensionRuntime._on_agent_event` 将核心 `TurnStartEvent` / `TurnEndEvent` 适配为扩展侧 dataclass 并分发
- **THEN** 扩展处理函数收到的 `TurnStartEvent` 与 `TurnEndEvent` 均完整携带 `agent_id="worker-1"`、`parent_id="main"` 及该次运行的 `run_id`

### Requirement: Single-point fill-missing event stamping in AgentHarness
`AgentHarnessConfig` MUST 支持 `agent_id: str = "main"` 与 `parent_id: str | None = None`，且 `prompt()`/`prompt_message()`/`continue_()` MUST 支持 `run_id: str | None = None` 并在同步入口即赋值 `_active_run_id`（消除异步生成器首行前空窗）。`_run()` MUST 对每条主循环事件单次执行 fill-if-None 盖章并以同一实例依次 `_notify` 与 `yield`，在 `finally` 先推送取消修复 `_notify` 消息再按 `self._current_signal is signal` 复位状态。

#### Scenario: All yielded events and cancel-repair notifications carry the run triad
- **GIVEN** 创建 `AgentHarness(AgentHarnessConfig(..., agent_id="worker-2", parent_id="main"))` 并挂载订阅者
- **WHEN** 运行期间工具执行被取消，触发 `finally` 中的中断工具结果修复并通过 `_notify` 推送修复消息
- **THEN** 正常 yield 的全部事件以及取消后仅推送给订阅者的修复 `MessageStartEvent`/`MessageEndEvent` 均携带 `agent_id="worker-2"`、`parent_id="main"` 与同一个 `run_id`

### Requirement: Live emit_event stream merging and isolated subscriber broadcast
`AgentHarness.emit_event(event)` MUST 先执行 fill-if-None 盖章（绝不覆写已存在的非 `None` 字段），以单监听器异常隔离方式广播给订阅者；当 `_run()` 处于活跃且未关闭状态时，MUST 将该事件合流注入 `_run()` 异步生成器的 `yield` 输出流（不重复触发 `_notify`），使 `--mode json`、`--mode rpc` 与 TUI 前端流能实时接收；run 结束或关闭后仅通知常驻订阅者，绝不向已关闭生成器写数据。

#### Scenario: Mid-run emit_event merges into frontend stream without duplicate notifications
- **GIVEN** `AgentHarness` 正在运行且同时挂载了订阅者与前端异步流消费者
- **WHEN** 运行期间通过 `emit_event` 注入 `JudgmentRecordedEvent`
- **THEN** 该事件实时经 `_run()` 异步生成器 `yield` 抵达前端流且每个订阅者恰好只收到一次通知

#### Scenario: Late JudgmentRecordedEvent preserves original run_id and isolates subscriber errors
- **GIVEN** `run_1` 期间经 `decide_soft` 发起的裁决在 `run_1` 结束且 `run_2` 已启动后才迟到完成，且其中 1 个订阅者抛异常
- **WHEN** 宿主桥接器将携带 `run_id="run_1"` 的 `JudgmentRecordedEvent` 交由 `AgentHarness.emit_event` 广播
- **THEN** 其余健康订阅者均收到 `run_id="run_1"` 的事件（不被覆写为 `None` 或 `"run_2"`），故障订阅者不阻断广播也不污染 `ledger_errors`

### Requirement: Single-run run_id creation, propagation, and turn tracking in CodingSession
在 `CodingSession` 中，仅当 `prompt()` 或 `continue_()`（入口先守卫 `not self._harness.is_running`）确认启动新 Agent Run 时才生成 `run_id` 并绑定 `_active_run_id`（`finally` 按 `self._active_run_id == run_id` 条件清理），贯穿 flush、auto-compact、主运行、overflow 重试、route failover（传 `run_id`）、auto-name、Ledger 与诊断直至 `AgentSettledEvent`。运行中 `steer`/`follow_up` MUST 复用 `_active_run_id`；单次 run MUST 追踪 0-based `_active_turn_index` 并提供 `build_judgment_context()`。

#### Scenario: Prompt run correlates retry, failover, ledger, diagnostics, and agent_settled under one run_id
- **WHEN** `CodingSession.prompt(...)` 经历主执行、裁决记录、overflow compaction / route failover 重试直至发出 `AgentSettledEvent`
- **THEN** 主执行事件、重试事件、裁决事件、`JudgmentRecord.run_id`、`AgentCallDiagnosticContext.run_id` 与最终 `AgentSettledEvent.run_id` 完全相同，且 `build_judgment_context()` 准确冻结当前 `turn_index`

#### Scenario: Mid-run steer, follow_up, and reentrant continue_ protect active run_id
- **GIVEN** `CodingSession.prompt("task")` 正在以 `run_id="run-1"` 运行
- **WHEN** 运行期间调用 `steer`、`follow_up` 或误调 `continue_()`
- **THEN** `steer`/`follow_up` 复用的 `QueueUpdateEvent.run_id` 与诊断 ID 均为 `"run-1"`；重入 `continue_()` 抛错且不清空 `_active_run_id`

### Requirement: Unified SessionOwnEvent stamping and SessionAgentEndEvent triad forwarding
`CodingSession` MUST 提供统一 fill-if-None `_stamp_session_event()` 覆盖全部直接构造的 `SessionOwnEvent`，包括将所有替换 `AgentEndEvent` 生成的 `SessionAgentEndEvent` 强制透传原 `(agent_id, parent_id, run_id)`，以及为 run 内发出的 `CompactionStart/EndEvent`、`AutoRetryStart/EndEvent`、`QueueUpdateEvent`、`AgentSettledEvent`、`ThinkingLevelChangedEvent` 与 `SessionInfoChangedEvent` 盖章。

#### Scenario: SessionAgentEndEvent and session-emitted run events retain full identity triad
- **WHEN** `CodingSession.prompt(...)` 触发主执行结束、overflow compaction、auto-retry 与最终 `agent_settled`
- **THEN** 前端流收到的 `SessionAgentEndEvent`、`Compaction*Event`、`AutoRetry*Event` 与 `AgentSettledEvent` 均完整携带同一 `run_id` 及会话 `agent_id`/`parent_id`

### Requirement: Isolation of idle session operations and TUI prompt counter from run_id
空闲态独立会话操作（手动 `compact()`、`branch_to_entry()`、`resume()`、`new_session()`、`set_model()`、`set_thinking_level()` 等）不属于运行中的 Agent Run，各自生成独立诊断 `run_id` 且空闲态发出的 `SessionOwnEvent`（如 `ThinkingLevelChangedEvent`）的 `run_id` MUST 为 `None`（保留会话 `agent_id`/`parent_id`）。TUI 内部整数计数器 `_prompt_run_id` MUST 保持独立，不得与字符串 `run_id` 混用。

#### Scenario: Idle session operations do not reuse a finished prompt run_id
- **WHEN** 某次 `prompt()` 以 `AgentSettledEvent` 结束后，用户在空闲态发起独立 `compact()` 或切换 thinking level
- **THEN** 空闲态 `ThinkingLevelChangedEvent.run_id` 为 `None`（`agent_id` 保持会话身份），独立 `compact()` 的诊断 `run_id` 与前一次已结束的 `prompt()` 不同

### Requirement: Sanitized JudgmentRecordedEvent schema and extension registration
`tau_agent.events.AgentEvent` MUST 新增 `JudgmentRecordedEvent(BaseAgentEvent)`（`type="judgment_recorded"`）并注册到 `AGENT_EVENT_TYPES`，仅含 15 个脱敏摘要字段（`ledger_id`/`spec_id`/`spec_version`/`mode`/`source`/`outcome`/`judged`/`differs`/`reason`/`provider_id`/`model_id`/`latency_ms`/`queued_ms`/`late`/`batch_size`，类型与词表同 `JudgmentRecord`），严禁含 `state`/`questions`。

#### Scenario: JudgmentRecordedEvent enforces sanitized schema and matches JudgmentRecord vocabulary
- **WHEN** 构造并序列化 `JudgmentRecordedEvent`，并与 `JudgmentRecord` 共享字段及封闭词表交叉核对
- **THEN** 全部 15 字段满足精确类型与默认值（`mode`/`source` 为对应 `Literal`、`outcome`/`judged` 为 `JSONValue`、`reason`/`provider_id`/`model_id`/`batch_size` 可为 `None`、`latency_ms`/`queued_ms` 为 `float`、`late` 默认 `False`），不含 `state`/`questions`，额外字段被 `extra="forbid"` 拒绝

### Requirement: Host-bridged JudgmentRecordedEvent emission without core coupling
`JudgmentRecordedEvent` MUST 由 `tau_coding` 桥接 `EventEmittingLedgerSink` 仅从已归一化的 `JudgmentRecord` 映射构造（对 `JudgmentOutcomeRecord` 静默忽略）后经当前 `AgentHarness.emit_event` 推送；`sigma_kernel` MUST NOT 依赖或直接发射 `tau_agent` 事件。

#### Scenario: Host bridge emits sanitized JudgmentRecordedEvent to subscribers and frontend stream
- **GIVEN** `CodingSession` 通过桥接 `EventEmittingLedgerSink` 连接开启 `record_state=True` 的 `DecisionEngine`
- **WHEN** 运行期间执行含敏感上下文的裁决并向同一 Ledger 追加 `JudgmentOutcomeRecord`
- **THEN** 订阅者与 `--mode json`/`--mode rpc`/TUI/`FinalTextRenderer`/`TranscriptRenderer` 均安全收到并消费不含 `state`/`questions` 的 `JudgmentRecordedEvent`，`JudgmentOutcomeRecord` 被桥接器安全忽略

### Requirement: Consistent event wire serialization across JSON print mode and JSONL RPC
`JsonEventRenderer`（`--mode json`）与 `RpcServer`（`--mode rpc`）在序列化 `BaseAgentEvent` 子类为 JSONL 时 MUST 统一启用 `by_alias=True, exclude_none=True`，从而输出 `"agentId"`、`"runId"`（子 Agent 另输出 `"parentId"`）并递归省略该事件及其嵌套模型（如 `AssistantMessage`、`Usage`、`CompactionEndEvent`）中所有为 `None` 的可选字段；非事件 RPC 命令响应字典的既有 `null` 语义 MUST 保持不变。

#### Scenario: Both json mode and rpc mode recursively omit null optional fields on events while preserving RPC response nulls
- **WHEN** 根 Agent（`agent_id="main"`、`parent_id=None`、`run_id="r-1"`）在 `--mode json` 与 `--mode rpc` 下发出 `agent_start`、`agent_end` 与 `judgment_recorded` 事件，且 RPC 客户端调用返回含 `null` 字段的命令（如 `get_state`）
- **THEN** 两种模式输出的事件 JSONL 均逐字段一致地包含 `"agentId": "main"` 与 `"runId": "r-1"` 且递归省略所有 `None` 字段；非事件 RPC 响应仍保留原有 `null` 字段结构
