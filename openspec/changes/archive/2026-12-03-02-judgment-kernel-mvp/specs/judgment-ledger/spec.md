# judgment-ledger Specification

## Purpose

定义 SIGMA 追加式裁决账本（`JudgmentLedger`）的数据 Schema、闭环结果标签契约、`LedgerSink` 异构记录协议、延迟建文件与跨进程锁原子 JSONL 写入、多 Sink 容错与写失败可观测性、基于会话文件路径派生的独立旁路持久化边界（含 `*.ledger` ID 保留与会话切换重绑），以及基于摘要对的无网络确定性回放契约。

## ADDED Requirements

### Requirement: Append-only JudgmentRecord schema with identity, origin, and counterfactual fields
每次实际进入评估的 `shadow`/`active` 裁决 MUST 生成不可变 `JudgmentRecord`（`schema_version=1`、`kind="sigma.decision"`）：UUIDv4 `id`、UTC `Z` 毫秒 `timestamp`，含 `session_id`/`agent_id`/`parent_id`/`run_id`/归一化 `origin`、`spec_id`/`spec_version`/`mode`/`provider_id`/`model_id`、`outcome`/`source`/`reason`/`has_judged`/`judged`/`differs`、`answers: dict[str, Answer] | None`、`latency_ms`/`queued_ms`/`late`/`usage`/`warnings`/`tiers`。

#### Scenario: Record captures unique id, UTC Z timestamp, identity triad, and asking-time origin
- **GIVEN** 会话层在 `turn_index=2` 携带 `agent_id="sub-1"`、`parent_id="main"`、`run_id="run-42"`、`session_id="sess-9"`、`origin={"turn_index": 2}` 发起后台 `shadow` 裁决，裁决完成前会话已推进至 `turn_index=3`
- **WHEN** 裁决完成落盘
- **THEN** `JudgmentRecord.id` 为有效 UUIDv4、`timestamp` 匹配 UTC `Z` 格式、三元组与 `session_id` 完整保留，且 `origin == {"turn_index": 2}`

### Requirement: Canonical pattern-redacted digests and opt-in fully redacted state persistence
每条通过阶段一的单条 `JudgmentRecord` MUST 记录阶段一静态形制脱敏后规范 JSON 的 64 位 SHA-256 `state_digest` 与 `questions_digest`（阶段一前 `bad_request` 失败或批量聚合记录允许为 `None`）。完整 `state`/`questions` 默认不写入（`record_state=False`）；仅当 `record_state=True` 且已通过阶段二完全脱敏时写入，即使后续 Judge 失败也 MUST 保留（阶段二前失败则降级为 `None`）。

#### Scenario: record_state defaults to false, persists redacted payload on judge failure, and degrades safely on bad_request
- **WHEN** 分别在 `record_state=False`（默认）与 `record_state=True` 下执行含密钥且触发后端超时的裁决，以及在 `record_state=True` 下执行 `build_state` 返回 `float("nan")` 的裁决
- **THEN** 默认配置仅落盘非空 `state_digest` 与 `questions_digest`（`state` 与 `questions` 为 `None`）；超时场景下 `record_state=True` 写入两阶段脱敏后的 `state` 与 `questions` 不泄密；`NaN` 场景记 `reason="error:bad_request"`、`state_digest=None`、`state=None` 且合法落盘 JSONL

### Requirement: Batched decision ledger aggregation and replayability boundary
非空 `shadow`/`active` 批次的 `decide_many` MUST 合并写入 **1 条** `JudgmentRecord`（`off` 或空批次整批不写账）：顶层 `outcome`/`judged` 保序、顶层 `state_digest`/`questions_digest`/`answers` 为 `None`；`batch`（`BatchSummary`）含 `size`/`failures`/`differs`（顶层 `differs = (batch.differs > 0)`），仅 `size <= 8` 时保留 `state_digests`/`questions_digests`/`answers`（及 `record_state=True` 时的 `states`/`questions`），`size > 8` 均置 `None`。

#### Scenario: Small batch retains per-item replay metadata while large batch truncates and off writes nothing
- **WHEN** 分别在 `active` 下对 4 条与 20 条输入、在 `off` 下对 3 条输入调用 `engine.decide_many(...)`
- **THEN** 4 条批次写 1 条记录含逐项 `batch.state_digests`/`batch.questions_digests`/`batch.answers` 且顶层 `differs == (batch.differs > 0)`；20 条批次写 1 条记录且逐项明细均为 `None`；`off` 批次写 0 条记录

### Requirement: Closed-loop permission and mark outcome schemas
Ledger MUST 支持追加不可变 `JudgmentOutcomeRecord`（`schema_version=1`、`kind="sigma.outcome"`），公共字段含唯一 UUIDv4 `id`、UTC `Z` `timestamp`、`ledger_id`、`spec_id`、`session_id`、`agent_id`、`parent_id`、`run_id` 与判别键 `outcome_kind`：`permission` 含 `tool_call_id`、`tool_name`、`answer`（`once`/`session`/`deny`/`dismissed`/`none`/`timeout`）、`waited_ms >= 0`、`reason`、`late`；`mark` 含 `spec_version >= 1`、`mark="wrong"`、`note`。

#### Scenario: Permission and mark outcomes validate strict constraints and join by ledger_id
- **WHEN** 针对 `ledger_id="dec-1"` 写入合法 `permission` 与 `mark` 记录，并尝试构造 `waited_ms=-1` 的非法 `permission` 记录
- **THEN** 合法记录序列化为可按 `ledger_id="dec-1"` 关联的独立 JSONL 行；`waited_ms=-1` 被 Pydantic 严格校验拒绝

### Requirement: Closed-loop followed and refetch outcome schemas
`JudgmentOutcomeRecord` MUST 同时支持两类自动化反馈子类型：`followed` 含 `followed: Literal["acted", "ended"]` 与 `calls: int >= 0`（`ended` 时 `calls` 必为 `0`，`acted` 时 `calls` 必 `>= 1`）；`refetch` 含 `source: Literal["archive", "page", "session"]`、`tool_name: str` 与 `chars: int >= 0`。

#### Scenario: Followed and refetch outcomes enforce invariants and serialize cleanly
- **WHEN** 写入合法 `followed(followed="acted", calls=2)` 与 `refetch(source="archive", tool_name="bash", chars=1200)` 记录，并尝试构造 `followed="ended", calls=2` 或 `chars=-5`
- **THEN** 合法记录成功序列化并可按 `ledger_id` 关联；违反不变式的非法记录被校验拒绝

### Requirement: Typed LedgerSink protocol, MemoryLedger FIFO, and lazy atomic JsonlLedger
系统 MUST 定义 `LedgerRecord = JudgmentRecord | JudgmentOutcomeRecord` 与 `LedgerSink`（`async def write(self, record: LedgerRecord) -> None`）。`MemoryLedger(capacity=500)` MUST 按 FIFO 淘汰并暴露 `records` 与 `decisions() -> list[JudgmentRecord]`。`JsonlLedger(path)` MUST 构造期零磁盘 I/O，首次 `write()` 按需建目录与文件，经 `threading.Lock` + `asyncio.to_thread` + 跨进程文件锁按次 `open("ab")` 一次性写入完整 UTF-8 行并 `flush`。

#### Scenario: MemoryLedger enforces FIFO eviction, JsonlLedger writes lazily and atomically concurrently
- **WHEN** 构造 `JsonlLedger(path)` 尚未写入时检查磁盘；随后向 `MemoryLedger(capacity=3)` 连续追加 5 条记录（含 `JudgmentOutcomeRecord`），并并发向同一 `JsonlLedger` 追加 20 条记录
- **THEN** 构造 `JsonlLedger` 后目标文件尚不存在；`MemoryLedger` 仅保留最新 3 条且 `decisions()` 仅返回其中 `JudgmentRecord`；`JsonlLedger` 在首次写入后按需建文件且恰好包含 20 行完整合法 JSONL 无交错残行

### Requirement: Multi-sink CompositeLedger fault isolation and observable write errors
`CompositeLedger` MUST 将记录扇出至全部 Sink；任一 Sink 写失败 MUST NOT 阻断其他健康 Sink 或中断 `decide()`，但引擎 MUST 递增 `stats.ledger_errors`、更新 `stats.last_ledger_error`、隔离触发可选错误回调，并在同步落盘路径的 `DecisionResult.warnings` 中附带 `JudgeWarning(type="ledger_write_failed")`。

#### Scenario: Failing sink surfaces observable counters and warnings without breaking decide
- **GIVEN** `CompositeLedger` 包含一个抛出 `OSError` 的故障 Sink 与一个正常的 `MemoryLedger`
- **WHEN** 执行一次 `engine.decide(...)`
- **THEN** `decide()` 正常返回结果、`MemoryLedger` 收到记录、`stats.ledger_errors == 1`、`stats.last_ledger_error` 非空，且 `DecisionResult.warnings` 包含 `type="ledger_write_failed"`

### Requirement: Session-path-derived sidecar ledger file and namespace reservation
在 `tau_coding` 中，持久化会话账本路径 MUST 直接由 `JsonlSessionStorage.path` 同目录派生为 `path.with_name(f"{path.stem}.ledger.jsonl")` 且 MUST NOT 写入会话 JSONL 树。`SessionManager.validate_session_id` MUST 拒绝以 `.ledger` 结尾（不区分大小写）及 `"archive"` 的自定义 `session_id`，`sidecar_ledger_path_for_storage` MUST 拒绝已以 `.ledger.jsonl` 结尾的存储路径，防止同路径碰撞。

#### Scenario: Default and named sessions derive sidecar paths while rejecting colliding session IDs
- **GIVEN** 默认会话路径为 `<dir>/default.jsonl`（`session_id="default-proj"`），新建会话路径为 `<dir>/abc123.jsonl`
- **WHEN** 两者分别落盘账本，并尝试用 `validate_session_id` 校验 `"foo.ledger"`、`"default.ledger"` 与 `"archive"`
- **THEN** 账本分别写入 `<dir>/default.ledger.jsonl` 与 `<dir>/abc123.ledger.jsonl` 且原 `.jsonl` 树零变化；冲突 ID 均被拒绝

### Requirement: Session-switch ledger rebinding, engine ownership, and in-memory handling
当 `CodingSession` 通过 `resume()`、`new_session()` 或 `_adopt_replacement()` 切换存储与 `AgentHarness` 时，会话自有旁路 `JsonlLedger` 与事件桥接 MUST 同步重绑至新会话，同时排空旧会话自有后台任务且 MUST NOT 关闭未拥有的外部共享 `DecisionEngine`。对无文件内存会话（如 `InMemorySessionStorage`）且未注入外部 `LedgerSink` 时，系统 MUST 仅挂载 `MemoryLedger` 不落盘。

#### Scenario: Session switch rebinds sidecar ledger and preserves externally owned engine
- **GIVEN** 会话以外部注入的 `DecisionEngine`（`owns_decision_engine=False`）运行于 `<dir>/default.jsonl`
- **WHEN** 通过 `new_session()` 或 `resume()` 切换至 `<dir>/abc123.jsonl`（含候选回滚场景）并在切换前后执行裁决
- **THEN** 切换后裁决写入 `<dir>/abc123.ledger.jsonl` 且事件推向新 `AgentHarness`，候选回滚不关闭外部共享引擎

#### Scenario: InMemorySessionStorage keeps ledger in memory without touching disk
- **GIVEN** 使用 `InMemorySessionStorage` 构造的 `CodingSession`（未注入磁盘 `LedgerSink`）
- **WHEN** 会话运行期间执行裁决
- **THEN** 裁决记录仅保存在内存 `MemoryLedger` 中，不在工作目录或主目录创建任何 `.ledger.jsonl` 文件

### Requirement: Deterministic digest-pair FIFO replay from ledger records
`ReplayJudgeProvider` MUST 接受 `Sequence[LedgerRecord]`（自动忽略 `JudgmentOutcomeRecord`）作为整联回放替身，从单条有效 `JudgmentRecord` 与 `batch.size <= 8` 逐项明细按 `(state_digest, questions_digest)` 提取条目并 FIFO 消费，原样恢复 `answers`（保留 `Answer.judge` 如 `"rule"`）与 `provider_id`/`model_id`/`usage`/`tiers`；未命中记 `unmatched`/`exhausted` 并返回 `judge="unavailable"` 中性答案，`unused()` 检出剩余条目。

#### Scenario: FIFO consumption, rule source preservation, wording change detection, and exhaustion tracking
- **GIVEN** 历史录制包含键 `(S1, Q1)` 的 2 条依次为 `0.9`（`judge="rule"`）、`0.1` 的回答、键 `(S2, Q2)` 的 1 条回答，以及 1 条 `JudgmentOutcomeRecord`
- **WHEN** 用 `ReplayJudgeProvider` 替换引擎 Judge，按顺序请求 `(S2, Q2)`、`(S1, Q1)`、`(S1, Q1)`、`(S1, Q1)` 以及改写问题文本后的 `(S1, Q1_changed)`
- **THEN** `JudgmentOutcomeRecord` 被自动忽略；前 3 次分别精确命中 `S2`、第一次 `0.9`（保留 `source="rule"`）与第二次 `0.1`；第 4 次返回 `judge="unavailable"` 中性答案并记 `ReplayMiss(reason="exhausted")`；第 5 次返回 `judge="unavailable"` 中性答案并记 `ReplayMiss(reason="unmatched")`；`unused()` 为空
