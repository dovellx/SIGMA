# Design: Judgment Kernel MVP、独立 Ledger 与事件治理协议

## Context

本设计对应 [proposal.md](proposal.md) 与三份行为规范（[judgment-kernel](specs/judgment-kernel/spec.md)、[judgment-ledger](specs/judgment-ledger/spec.md)、[agent-event-protocol](specs/agent-event-protocol/spec.md)），旨在建立 SIGMA 的双系统裁决内核基座、追加式独立账本与跨 Agent 事件溯源协议。

当前代码库的关键基线与约束：
- `src/tau_ai/` 实现并导入 `src/tau_agent/provider.py` 的 `ModelProvider`（6 参数 `stream_response`，无调用级 `max_retries`/`max_tokens`/`thinking_level`）与纯轮询式 `CancellationToken`（仅 `is_cancelled() -> bool`），且 `tests/test_pi_event_protocol.py` 要求 `tau_agent` 不得导入 `tau_ai`。
- `src/tau_agent/events.py` 与 `src/tau_coding/events.py` 全部事件继承 `WireModel`（`extra="forbid"`、`validate_by_name=True`、`alias_generator=_to_camel`、`serialize_by_alias=True`），但尚无公共基类与身份三元组。
- `src/tau_agent/harness.py` 的 `_run()` 是仅透传 `run_agent_loop(...)` 的异步生成器，且 `--mode json`、`--mode rpc` 与 TUI 前端均只消费 `session.prompt(...)` 的异步生成器流（不订阅 `harness.subscribe()`）；`prompt_message()` / `continue_()` 同步置 `_running=True` 再返回延迟启动的 `_run()`。
- `src/tau_coding/session.py` 中：`CodingSession` 自行构造 16 处 `SessionOwnEvent`（含 4 处替换 `AgentEndEvent` 生成的 `SessionAgentEndEvent`）；`resume()`、`new_session()` 与 `_adopt_replacement()` 会切换 `storage` 并替换 `_harness`；`_close_owned_resources()` 依次触发 `emit_session_shutdown` → `clear_ui_components` → `_extension_runtime.aclose()` → `_owned_providers`；默认会话文件路径为 `<project_dir>/default.jsonl`（而 `session_id` 为 `default-<project_hash>`）；`_diagnostic_context()` 当前在每次调用处单独创建 `run_id`。
- `src/tau_coding/session_manager.py` 按 `index.jsonl` 显式索引（不会误扫 `*.ledger.jsonl`），但 `validate_session_id` 允许 `.` 且仅保留 `{"default", "index"}`，若不禁止 `*.ledger` 后缀会与旁路账本同路径碰撞。
- `src/tau_coding/extensions/runtime.py` 的 `_on_agent_event()` 会把核心 `TurnStartEvent` / `TurnEndEvent` 替换为 `extensions/api.py` 中的 dataclass 版本。
- `src/tau_coding/rendering/json.py` 输出事件时已传 `exclude_none=True`，而 `src/tau_coding/rpc.py` 的 `_jsonable()` 仅传 `by_alias=True`，且 `RpcServer.run()` 与 `cli.py` 部分退出路径缺少 `try ... finally` 保护 `session.aclose()`。
- `pyproject.toml` 启用 `mypy --strict`（无 `pydantic.mypy` 插件），dev 依赖不含 `pytest-asyncio`，仓库异步测试一律采用 `@pytest.mark.anyio`，现有 3 个包均含 PEP 561 `py.typed`。

## Goals / Non-Goals

**Goals:**
- 将 `src/sigma_kernel/` 设计为严格仅依赖 `Python 3.12 stdlib + pydantic` 的独立叶节点包（零 `tau_*` / `anyio` / UI / CLI / 路径硬编码依赖，含 `py.typed`），供后续安全门禁、上下文工程、多 Agent 编排与评测薄适配层统一复用。
- 建立唯一的两阶段确定性流水线：`build_state → to_json_value 归一化 → 阶段一静态形制脱敏 → canonical SHA-256 → 阶段二环境变量密文脱敏 → JudgeRequest → Cascade → Ledger → Host Event Bridge`。
- 在不侵入 `tau_agent/loop.py` 逐处事件构造和现有 JSONL 会话树的前提下，完成 `AgentHarness` 单点盖章与 `emit_event()` 前端流合流、`CodingSession` 全量 `SessionOwnEvent` 盖章与单次运行 `run_id` / `_active_turn_index` 贯通、会话切换旁路账本重绑、退出路径完整收尾与扩展钩子透传。
- 确保全部超时、取消、并发调度、回放与持久化逻辑可通过门控事件、共享单调时钟与 `wait_ms=0` 做无外网、零墙钟抖动的确定性验证并通过 `mypy --strict`。

**Non-Goals:**
- 不实现具体业务决策点策略与交互审批（如 `tool.risk`、`tool.approval`、`safe/auto-judge/yolo`、`tool.admission`、`context.forget`、`turn.completion`）。
- 不实现大批量（`batch.size > 8`）逐项回放、按级联层子集的局部回放、独立 `sigma ledger` CLI 报表命令或在线校准曲线拟合。
- 不修改 `src/tau_ai/` Provider 协议，不接入本地 ONNX / Laya / Jev 专有推理进程，也不实现子 Agent 调度器。

---

## 分层落点分析（Layer Placement & Dependency DAG）

```mermaid
flowchart TD
    TC["tau_coding (应用与适配层: CLI / TUI / RPC / CodingSession / Bridge)"]
    TA["tau_agent (可移植循环: AgentHarness / Events / SessionStorage)"]
    AI["tau_ai (模型流式适配: Providers / FakeProvider)"]
    SK["sigma_kernel (叶节点裁决内核: DecisionEngine / Cascade / Queue / Ledger)"]

    TC --> TA
    TC --> AI
    TC --> SK
    AI --> TA
```

| 架构层 | 模块与文件落点 | 改动性质 | 纯净度红线确认 |
| --- | --- | --- | --- |
| **`sigma_kernel`（新建可移植叶节点层）** | `src/sigma_kernel/{types,policy,decision,redact,queue,providers,cascade,ledger,engine,__init__}.py` + `src/sigma_kernel/py.typed` | 新增 | **仅依赖 Python 3.12 stdlib + `pydantic`**；零导入 `anyio` / `tau_ai` / `tau_agent` / `tau_coding` / `textual` / `rich` / `typer`，零动态导入，零 `Path.home()` / `expanduser()` 或 `.sigma`/`.tau` 路径构造。 |
| **`tau_agent`（可移植核心层）** | `src/tau_agent/events.py`、`src/tau_agent/harness.py`、`src/tau_agent/__init__.py` | 扩展 | 零导入 `tau_ai` / `sigma_kernel` / `tau_coding` / UI / CLI / 本地路径；`JudgmentRecordedEvent` 仅使用标准类型与 `tau_agent.types.JSONValue` 明确定义全部 15 字段；不修改 `loop.py` 与 `session/`。 |
| **`tau_ai`（模型流式层）** | 无源码改动 | 保留复用 | 保持现有 `ModelProvider` 契约与 `FakeProvider` 不变。 |
| **`tau_coding`（应用与适配层）** | `src/tau_coding/judgment.py`（新增）、`src/tau_coding/events.py`、`src/tau_coding/session.py`、`src/tau_coding/session_manager.py`、`src/tau_coding/rpc.py`、`src/tau_coding/cli.py`、`src/tau_coding/extensions/{api,runtime}.py`、`pyproject.toml`、`tests/test_package_metadata.py` | 扩展 + 新增薄桥接 | 全部路径派生（`JsonlSessionStorage.path` → `<stem>.ledger.jsonl`）、`*.ledger` 命名保留、轻量 Judge Provider 工厂、`tau_ai` 适配与 `JudgmentRecord → JudgmentRecordedEvent` 桥接均收敛在 `tau_coding`。 |

---

## Decisions

### D1：严格叶节点依赖、宿主双桥接与异构账本协议

- **选择**：`sigma_kernel` 仅依赖 `Python 3.12 stdlib + pydantic`（移除冗余的 `anyio` 声明），完全不导入 `tau_agent` 或 `tau_ai`。在 `src/tau_coding/judgment.py` 提供三项薄适配能力：
  1. `create_judge_provider(...)`：基于现有 `ProviderConfig` / 运行时配置构造专用轻量 `tau_ai` `ModelProvider`（详见 D6）。
  2. `TauAiJudgeModelClient`：实现 `sigma_kernel.JudgeModelClient` 协议，内部以 `async with contextlib.aclosing(stream):` 消费 `tau_agent.provider.ModelProvider.stream_response(...)`，支持注入任意 `tau_ai` Provider、`FakeProvider` 与门控测试替身。
  3. `EventEmittingLedgerSink`：实现 `sigma_kernel.LedgerSink` 协议（`async def write(self, record: LedgerRecord) -> None`）；收到 `JudgmentOutcomeRecord` 时静默忽略，仅将已归一化的 `JudgmentRecord` 脱敏映射为 `tau_agent.events.JudgmentRecordedEvent`（丢弃 `state`/`questions`，单条 `batch_size=None`，批量 `batch_size=record.batch.size`），通过可重绑的 `harness_getter()` 调用当前 `AgentHarness.emit_event(...)` 推送。
- **结构子类型对齐**：`sigma_kernel.CancellationToken` 严格只定义 `def is_cancelled(self) -> bool: ...`，从而在零导入 `tau_agent` 的前提下与 `tau_agent.provider.CancellationToken` 保持 `mypy --strict` 结构子类型完全兼容；`sigma_kernel.JSONValue` 与 `src/tau_agent/types.py` 保持完全同构（`type JSONPrimitive = str | int | float | bool | None; type JSONValue = JSONPrimitive | list[JSONValue] | dict[str, JSONValue]`）。

### D2：JSON 归一化、两阶段脱敏与环境无关规范摘要流水线

```mermaid
flowchart LR
    I["input"] --> BS["spec.build_state(input)<br/>+ questions_for(input)"]
    BS --> NORM["to_json_value(state), to_json_value(questions)<br/>(BaseModel/dataclass/Enum/Path 收成纯 JSON 值)"]
    NORM --> RD1["阶段一: redact_patterns_json<br/>(纯静态形制, 与进程环境变量无关)"]
    RD1 --> DG["canonical_sha256(state_p1)<br/>canonical_sha256(questions_p1)"]
    RD1 --> RD2["阶段二: redact_known_json<br/>(进程环境变量密文二次脱敏)"]
    DG --> REQ["JudgeRequest(state=state_p2, questions=questions_p2,<br/>state_digest, questions_digest)"]
    RD2 --> REQ
    REQ --> J["CascadeJudge / RuleJudge /<br/>LLMJudge / ReplayJudge"]
    J --> REC["JudgmentRecord(state_digest, questions_digest,<br/>opt-in state_p2 / questions_p2)"]
```

- **JSON 归一化规则（`to_json_value(value)`，先于阶段一脱敏、摘要与 `differs` 比较执行）**：
  - Pydantic `BaseModel`（如 `BooleanQuestion`、`ChoiceQuestion`、`ScoreQuestion` 或业务结构化 `OutT`）：固定调用 `value.model_dump(mode="json", by_alias=False, exclude_none=True, exclude_defaults=False)`；
  - `dataclass` 实例：递归转换为 `dict`，跳过值为 `None` 的字段；
  - `Enum` 实例：递归归一化 `value.value`；`pathlib.Path`：转为 `str(value)`；
  - `Mapping` / `list` / `tuple`：递归转换各值（键转为 `str`）；标量 `str | int | float | bool | None` 原样返回；其余不可序列化对象抛出 `TypeError`，由引擎收拢为 `JudgeError(kind="bad_request")`。
- **规范化 JSON 算法（`canonical_json`）**：
  - `json.dumps(to_json_value(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")`，再用 `hashlib.sha256(...).hexdigest()` 生成 64 位小写十六进制摘要。
  - 若 `build_state`、`questions_for`（含动态返回空列表、重复 ID 或缺逃生项）、`to_json_value` 或 `canonical_json`（如含 `NaN`/`Infinity`）抛出异常，引擎转为 `JudgeError(kind="bad_request")` fail-open 返回 `fallback` 并记账 `reason="error:bad_request"`；此时 `state_digest`/`questions_digest`/`state`/`questions` 安全降级为 `None`（绝不在落盘阶段再次触发 JSON 序列化崩溃）。
- **两阶段脱敏（`src/sigma_kernel/redact.py`）**：
  - **阶段一（`redact_patterns_json`，纯函数不读 `os.environ`）**：PEM 私钥块、`sk-[A-Za-z0-9_-]{20,}`、GitHub(`gh[pousr]_`/`github_pat_`)、GitLab(`glpat-`)、Slack(`xox[abposr]-`)、Google(`AIza`)、AWS(`AKIA`/`ASIA`)、Stripe(`[rs]k_(live|test)_`)、npm(`npm_`)、HF(`hf_`)、JWT(`eyJ*.eyJ*.*`)、`Bearer`/`Basic` 后含数字 `>=12` 位令牌、URL 密码（保留 `scheme://user:` 与 `@`）、环境变量/引号/行尾凭据键名赋值（值长 `>= 8`）。
  - **阶段二（`redact_known_json`）**：扫描变量名匹配 `re.compile(r"SECRET|TOKEN|PASSWD|PASSWORD|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL|(?:^|_)KEYS?(?:_|$)", re.IGNORECASE)` 且去空白后满足 `len(v) >= 16 or (len(v) >= 8 and any(c.isdigit() for c in v))` 的值，按长度降序去重替换。
  - 两个阶段均任意深度递归处理 `Mapping`（保留 key，脱敏 value）与 `list`/`tuple`；`RuleJudgeProvider` 统一接收阶段二脱敏后的 `JudgeRequest`，需依赖明文凭据特征的决策点须在进程内 `build_state` 提取为显式布尔事实字段。

### D3：核心类型约束、三态优先级、封闭词表、入口拆分与级联路由

- **`mypy --strict`（无 `pydantic.mypy` 插件）关键类型冻结**：
  - `DecisionSpec[InT, OutT]` 使用 `@dataclass(frozen=True, slots=True)`，所有回调均为纯同步函数：`build_state: Callable[[InT], object]`、`questions_for: Callable[[InT], Sequence[Question]] | None = None`、`policy: Callable[[Mapping[str, Answer], InT], OutT | Abstain]`、`fallback: Callable[[InT], OutT]`。
  - `ABSTAIN` 定义为单成员 `Enum` 哨兵（`class _Abstain(Enum): ABSTAIN = "abstain"; ABSTAIN: Final = _Abstain.ABSTAIN; type Abstain = Literal[_Abstain.ABSTAIN]`），确保 `if outcome is ABSTAIN:` 在 `mypy --strict` 下无痛收窄为 `OutT`。
  - `DecisionResult[OutT]` 同时包含 `has_judged: bool` 与 `judged: OutT | None`（弃权或失败时 `has_judged=False, judged=None`），解决 `OutT` 允许合法 `None` 值时的歧义。
  - 策略辅助函数 `three_zone`、`pick_choice`、`score_level`、`score_at_least` 统一接受宽联合类型 `answer: Answer` 并在类型不匹配时抛 `TypeError`（由引擎隔离为 `error:policy_error`），避免调用方在每个 `policy` 手写 `isinstance` 样板。
  - `JudgmentContext.origin` 入口接受 `Mapping[str, object] | None`（规避 `dict[str, JSONValue]` 不变性拒绝 `{"turn_index": 2}`），进入 `decide` 时归一化冻结为 `dict[str, JSONValue] | None`。
- **三态模式解析全序（`DecisionEngine.get_mode(spec_id)`）**：
  1. `spec_id in self._modes` → `self._modes[spec_id]`；
  2. 否则 `self._default_mode == "off"` → `"off"`（压过 `built_in_modes`）；
  3. 否则 `spec_id in self._built_in_modes` → `self._built_in_modes[spec_id]`；
  4. 否则 `self._default_mode`（默认 `"shadow"`）。
- **全入口 `off` 短路与 `acts_in_shadow`**：
  - `mode == "off"` 时，`decide`、`decide_shadow_async`、`decide_soft`、`decide_hard` 与 `decide_many` 全部在调用 `build_state` / `questions_for` / 脱敏之前直接返回 `DecisionResult(..., outcome=spec.fallback(input), source="fallback", reason="off", has_judged=False, judged=None, differs=False)`（`decide_soft` 亦返回该 `DecisionResult` 而非 `None`），零派发、零写账、零事件。
  - `applies = (mode == "active") or (mode == "shadow" and spec.acts_in_shadow)`：仅 `applies=True` 时采纳有效裁决并保留 `spec.latency`；否则 `shadow` 队列优先级降级为 `"background"` 并对外返回 `fallback`。
- **内部无副作用 `_evaluate` 与单点 `_record` 拆分及四类执行入口**：
  - 引擎内部将评估拆为纯异步 `_evaluate(...) -> _EvalOutcome`（只执行前置校验、队列调度、Judge 评估与 `policy`，不写 Ledger）与单点 `_record(eval_outcome, *, late: bool)`，彻底消除 `decide_hard` 临界双写账本竞态：
    - `async def decide(spec, input, *, context, signal=None, needed_by=None) -> DecisionResult[OutT]`：执行 `_evaluate` 与 `_record(late=(needed_by is not None and self._clock() > needed_by))`。
    - `def decide_shadow_async(spec, input, *, context, signal=None) -> DecisionResult[OutT]`：`"off"` 零调度返回；`"shadow" and not spec.acts_in_shadow` 时须在运行中事件循环且 `not self._closed` 下调用（否则抛 `RuntimeError`），立即返回 `fallback` 并派发受控后台任务；其他模式抛 `ValueError`。
    - `async def decide_soft(spec, input, *, context, wait_ms: int, signal=None) -> DecisionResult[OutT] | None`（`wait_ms >= 0`）：`mode == "off"` 直接短路返回 `DecisionResult`；否则设置 `needed_by = self._clock() + wait_ms / 1000.0` 并启动评估任务，维护原子状态 `caller_timed_out = False`；按时返回时 `caller_timed_out` 保持 `False` 并以 `late=False` 落盘交付；超时则立即置 `caller_timed_out = True`（若引擎已 `_closed` 则取消任务不托管，否则转入 `_background_tasks` 继续完成并在落盘时以 `late=True` 写账）并返回 `None`。
    - `async def decide_hard(spec, input, *, context, wait_ms: int, signal=None) -> DecisionResult[OutT]`（`wait_ms >= 0`）：`mode == "off"` 短路返回；否则派生子令牌 `_LinkedCancellationToken(parent=signal)`，仅对 `_evaluate` 施加限时等待（支持 `wait_ms=0` 与可选可注入 `_wait_for` 钩子以实现零墙钟抖动测试）；若外层触发 `asyncio.CancelledError` 或检测到 `parent.is_cancelled()`，取消子令牌并等待子任务收敛后直接向上传播 `asyncio.CancelledError`（不写超时账本）；纯超时则取消子令牌、等待子任务收敛后单次调用 `_record` 写 `reason="error:timeout"` 并返回 `fallback`，绝不双写也不残留后台任务。
    - `async def decide_many(spec, inputs, *, context, concurrency=4, signal=None, needed_by=None) -> list[DecisionResult[OutT]]`：`mode == "off"` 或 `len(inputs) == 0` 直接返回回退列表并整批不写账；非空批次在子协程内各自隔离普通异常并用 `asyncio.Semaphore(max(1, concurrency))` 限流，外层使用 `asyncio.TaskGroup`（或显式 `except BaseException` 取消并 `gather` 收敛全部兄弟子任务）确保取消时绝不吞没 `CancelledError` 也不泄漏兄弟任务；完成后合并写入 1 条聚合 `JudgmentRecord`。
- **封闭词表、回调异常隔离与 `differs` 精确定义**：
  - `JudgeErrorKind = Literal["bad_request", "timeout", "cancelled", "rate_limit", "unavailable", "provider_error", "invalid_response", "policy_error"]`。
  - 回调异常：`build_state` / `questions_for` / 归一化 / 脱敏异常 → `error:bad_request`；`policy` 异常 → `error:policy_error`；`on_ledger_error` 异常 → 忽略；`fallback` 异常 → 直接向上传播。
  - `source`: `"rule" | "judge" | "fallback"`：回退、失败、`ABSTAIN` 或 `not applies` 必为 `"fallback"`；有效采纳时令 `non_stand_in = [a for a in answers.values() if not is_stand_in(a)]`，仅当 `non_stand_in` 非空且全部 `a.judge == "rule"` 记 `"rule"`，其余有效采纳记 `"judge"`（根治全占位答案 `all([])` 空真值误判，且使 `ReplayJudgeProvider` 零漂移保留 `"rule"`）。
  - `reason`: `None`（当 `source in {"rule", "judge"}`）或 `"off" | "shadow" | "abstain" | "error:<kind>" | "error:all"`。单条冲突优先级：`evaluation.failure`（`"abstain"` / `"error:<kind>"`）优先于 `"shadow"`。
  - 批量聚合 `reason` 与 `source` 全序：`batch.failures == batch.size > 0` → `reason="error:all", source="fallback"`；否则全部项 `has_judged=False` → `reason="abstain", source="fallback"`；否则 `not applies` → `reason="shadow", source="fallback"`；否则 `reason=None`，且若全部有效非弃权项均为 `source=="rule"` 则聚合 `source="rule"`，否则 `"judge"`。
  - `differs`：单条为 `has_judged and canonical_json(to_json_value(judged)) != canonical_json(to_json_value(fallback))`；批量 `batch.differs` 为满足该条件的单项计数，顶层 `differs = (batch.differs > 0)`。
- **策略辅助原语边界**：
  - `three_zone(answer: Answer, no=0.2, yes=0.8)`：`>= yes` → `"yes"`；`<= no` → `"no"`；开区间 `(no, yes)` → `"unsure"`；非 `BooleanAnswer` 抛 `TypeError`。
  - `pick_choice(answer: Answer, min_probability=0.6)`：逃生项 → `None`；存在概率分布时 `p >= min_probability` 接受、`< min_probability` → `None`；无分布直接接受非逃生项；返回 `None` 不隐式触发 `ABSTAIN`；非 `ChoiceAnswer` 抛 `TypeError`。
  - `score_level(answer: Answer, *, max_level: int)`（`max_level >= 1`）：`max(0, min(max_level, math.floor(answer.score + 0.5)))`；`score_at_least(answer: Answer, min_score)`：`answer.score >= min_score`；非 `ScoreAnswer` 抛 `TypeError`。
- **`RuleJudgeProvider` 与 Capability-only `CascadeJudge`**：
  - 问题能力粒度：每个 `Question` 可声明可选 `capability: Capability | None = None`，缺省继承 `DecisionSpec.capabilities`；某层受信任当且仅当其 `JudgeProfile.capabilities` 信任该问题所需的全部能力。
  - `RuleJudgeProvider` 命中问题返回 `Answer(..., judge="rule")` 并短路后续层；未命中透传。任意受信任模型层一旦返回有效答案（无论概率是否处于 `0.2–0.8`），立即结算该问题，**绝不升级到下一层**。
  - 若 `tier.profile.calibration` 命中 `(model_id, spec_id, question_id)` 或通配 `"*"` 曲线，按单调分段线性插值映射概率并将原始概率记入 `Answer.said`。
  - 全部层处理完毕后的混合状态真值表：
    1. 若存在至少一个受信任层尝试、全部尝试层均报异常且全请求零有效回答 → 抛出按优先级 `bad_request > invalid_response > rate_limit > timeout > unavailable > provider_error` 选出的 `JudgeError`；
    2. 若部分问题已获有效回答而另一些问题因受信任层全报错未决 → 未决问题填 `neutral_answer(question, judge="unavailable")` 并附加 `JudgeWarning(type="partial_tier_failure")`（保留 `tiers` 失败报告）；
    3. 没有任何受信任层的问题 → 填 `neutral_answer(question, judge="untrusted")`。

### D4：独立旁路 Ledger、延迟原子写盘、会话切换与确定性回放

- **文件派生与命名空间防碰撞（`src/tau_coding/judgment.py` & `src/tau_coding/session_manager.py`）**：
  - 在 `SessionManager.validate_session_id` 中新增保留规则：拒绝 `normalized_id.endswith(".ledger")` 与 `normalized_id == "archive"`，彻底杜绝 `--session-id foo.ledger` / `default.ledger` 与旁路账本同路径碰撞。
  - `sidecar_ledger_path_for_storage(storage)`：
    - 若 `isinstance(storage, JsonlSessionStorage)`：先校验 `not storage.path.name.casefold().endswith(".ledger.jsonl")`（否则抛 `ValueError`），派生 `storage.path.with_name(f"{storage.path.stem}.ledger.jsonl")`；
    - 否则（`InMemorySessionStorage`、CLI `_MemorySessionStorage` 等无路径存储）：返回 `None`，仅挂载 `MemoryLedger(capacity=500)` 不落盘。
- **Record 标识、`LedgerRecord` 与 `BatchSummary` 冻结 Schema**：
  - `type LedgerRecord = JudgmentRecord | JudgmentOutcomeRecord`；`LedgerSink` 声明单一方法 `async def write(self, record: LedgerRecord) -> None`。
  - `JudgmentRecord` 含唯一 UUIDv4 `id`、UTC `Z` 毫秒 `timestamp`、`origin: dict[str, JSONValue] | None`（在 `CodingSession` 中通过 `build_judgment_context()` 冻结 `{"turn_index": self._active_turn_index}`）、`has_judged: bool`、`answers: dict[str, Answer] | None`（单条非 `bad_request` 评估填充，批量或阶段一前失败为 `None`）、`state_digest: str | None`、`questions_digest: str | None`、`batch: BatchSummary | None`。
  - `BatchSummary` 固定字段：`size: int`、`failures: int`、`differs: int`、`state_digests: list[str | None] | None = None`、`questions_digests: list[str | None] | None = None`、`answers: list[dict[str, Answer] | None] | None = None`、`states: list[JSONValue] | None = None`、`questions: list[JSONValue] | None = None`（仅 `size <= 8` 填充前 3 项，且仅 `size <= 8 and record_state=True` 填充后 2 项）。
- **`MemoryLedger` / `JsonlLedger` / `CompositeLedger`**：
  - `MemoryLedger(capacity=500)` 使用 `collections.deque(maxlen=capacity)` 实现 O(1) FIFO 淘汰，暴露 `records: Sequence[LedgerRecord]` 与 `decisions() -> list[JudgmentRecord]`。
  - `JsonlLedger(path)`：**构造期零磁盘 I/O**（不建目录不建文件，兼容 `defer_authoritative_writes=True` / `index_on_first_persist=True`）；首次及后续 `write()` 时通过 `threading.Lock` + `asyncio.to_thread` 在后台线程中按需 `mkdir(parents=True, exist_ok=True)`（尽力设目录 `0o700`）、按次 `open("ab")`（尽力设文件 `0o600`）、加轻量跨进程文件锁（POSIX `fcntl.flock` / Windows `msvcrt.locking`，与 `JsonlSessionStorage` 一致保护共享 `default.ledger.jsonl`），一次性写入 `model.model_dump_json(exclude_none=True).encode("utf-8") + b"\n"` 并 `flush()`，既不阻塞事件循环也杜绝跨事件循环 `asyncio.Lock` 绑定与长句柄泄漏。
  - `CompositeLedger` 扇出全部 Sink 并收集异常回报引擎：递增 `stats.ledger_errors`、写入 `stats.last_ledger_error`、隔离调用 `on_ledger_error(sink, exc)`，同步落盘路径附加 `JudgeWarning(type="ledger_write_failed", message=str(exc))`。
- **`ReplayJudgeProvider`（整联确定性回放）**：
  - 接受 `Sequence[LedgerRecord]`（自动忽略 `JudgmentOutcomeRecord`），提取单条有效 `JudgmentRecord` 与 `batch.size <= 8` 逐项非 `None` 条目，按 `(state_digest, questions_digest)` 存入 `dict[tuple[str, str], deque[ReplayCall]]`。
  - 命中时 `popleft()` 消费并原样恢复 `answers`（含 `Answer.judge` 如 `"rule"`）、`provider_id`、`model_id`、`usage`、`tiers`；未命中按 `unmatched`/`exhausted` 记录 `ReplayMiss` 并统一返回 `neutral_answer(question, judge="unavailable")`；`unused()` 返回所有剩余条目。

### D5：事件单点盖章与流合流、`CodingSession` 全量盖章/会话切换与 RPC Wire 边界

- **`BaseAgentEvent` 与 `JudgmentRecordedEvent`（`src/tau_agent/events.py`）**：
  - 抽出 `class BaseAgentEvent(WireModel): agent_id: str | None = None; parent_id: str | None = None; run_id: str | None = None`。
  - 所有既有 `AgentEvent` 与 `src/tau_coding/events.py` 的 `SessionOwnEvent` 改为继承 `BaseAgentEvent`。
  - 新增全字段精确类型的 `JudgmentRecordedEvent(BaseAgentEvent)`：
    ```python
    class JudgmentRecordedEvent(BaseAgentEvent):
        type: Literal["judgment_recorded"] = "judgment_recorded"
        ledger_id: str
        spec_id: str
        spec_version: int
        mode: Literal["off", "shadow", "active"]
        outcome: JSONValue
        source: Literal["rule", "judge", "fallback"]
        reason: str | None = None
        judged: JSONValue = None
        differs: bool
        provider_id: str | None = None
        model_id: str | None = None
        latency_ms: float
        queued_ms: float = 0.0
        late: bool = False
        batch_size: int | None = None
    ```
    严禁含 `state` / `questions`。
- **`AgentHarness` 单点盖章与 `emit_event()` 前端流合流（`src/tau_agent/harness.py`）**：
  - `AgentHarnessConfig` 增加 `agent_id: str = "main"`、`parent_id: str | None = None`。
  - `prompt()` / `prompt_message()` / `continue_()` 增加关键字参数 `run_id: str | None = None`，并在**同步入口**（与 `self._running = True` 同一时刻）即计算 `effective_run_id = run_id or uuid4().hex` 并赋值给 `self._active_run_id` 传入 `_run(..., run_id=effective_run_id)`，彻底消除异步生成器启动前的空窗。
  - `_run()` 活跃期挂载 `run_queue: asyncio.Queue[AgentEvent] = asyncio.Queue()` 到 `self._active_run_queue`：
    - 对每条来自 `run_agent_loop` 的事件仅调用一次 `stamped = self._stamp(event, run_id)`，以同一对象依次 `await self._notify(stamped)` 与 `yield stamped`；
    - 通过并发等待（`asyncio.wait` 监听 `anext(loop_iter)` 与 `run_queue.get()`，`FIRST_COMPLETED`）将运行中 `emit_event()` 入队的 `JudgmentRecordedEvent` 实时 `yield` 出去（不再重复调用 `_notify`），正常结束前排空 `run_queue` 剩余项；
    - `finally` 中先使用局部变量 `run_id` 盖章推送取消修复的 `_notify(MessageStartEvent/MessageEndEvent)`，随后在 `if self._current_signal is signal:` 分支内同时复位 `_current_signal = None`、`_active_run_id = None`、`_active_run_queue = None` 与 `_running = False`。
  - `async def emit_event(self, event: AgentEvent) -> AgentEvent`：先执行 fill-if-None `_stamp(event, self._active_run_id)`（保护迟到 `JudgmentRecordedEvent` 原三元组），再逐监听器 `try ... except Exception` 隔离调用 `_notify_isolated(stamped)`（避免单个订阅者报错中断其余监听器或污染 `ledger_errors`），最后若 `self._active_run_queue is not None` 则 `put_nowait(stamped)` 合流至前端流。
- **`CodingSession` 全量 `SessionOwnEvent` 盖章、`run_id` / `_active_turn_index` 与会话切换（`src/tau_coding/session.py`）**：
  - 新增 `self._active_run_id: str | None = None`、`self._active_turn_index: int = 0`（在每次 `CodingSession` 新 run 启动时归 `0`，通过 `harness.subscribe` 监听 `TurnEndEvent` 单调递增，包括同次 run 的 overflow retry 内持续递增）及 `build_judgment_context() -> JudgmentContext`（冻结 `session_id`、三元组与 `origin={"turn_index": self._active_turn_index}`）。
  - 增加统一 fill-if-None `_stamp_session_event(event, *, run_id: str | None = ...)` 覆盖全部 16 处直接构造的 `SessionOwnEvent`：
    - 4 处 `SessionAgentEndEvent`（`prompt`、overflow retry、`continue_`、`_run_huggingface_route_failover`）强制拷贝原 `AgentEndEvent` 的 `(agent_id, parent_id, run_id)`；
    - run 期间的 `CompactionStart/EndEvent`、`AutoRetryStart/EndEvent`、`QueueUpdateEvent`、`AgentSettledEvent`、`_commit_preview` 的 `ThinkingLevelChangedEvent` 与并发 `_try_auto_name_session` 的 `SessionInfoChangedEvent`（冻结 `context.run_id`）均经 `_stamp_session_event` 盖章；`_dispatch_agent_settled()` 在清空 `_active_run_id` 之前执行；
    - 空闲态 `SessionOwnEvent` 保留会话配置的 `(agent_id, parent_id)`，且 `run_id` 必为 `None`。
  - `prompt()` 精确顺序维持“先 `run_input_hooks` 与 `expand_prompt_text` → `is_running` 插话复用 `_active_run_id` → 仅确认启动新 run 才生成 `run_id`”；`continue_()` 在修改 `_active_run_id` 前先校验 `not self._harness.is_running`，`_run_huggingface_route_failover` 显式调用 `self._harness.continue_(run_id=context.run_id)`，且 `prompt()`/`continue_()` 的 `finally` 均按 `if self._active_run_id == run_id: self._active_run_id = None` 条件复位。
  - **会话切换与引擎所有权**：
    - `CodingSessionConfig` 显式区分 `decision_engine` 与 `owns_decision_engine: bool = False`（外部注入默认 `False` 不由会话关闭，会话自建或显式转移所有权为 `True`）；
    - 会话默认旁路账本与 `EventEmittingLedgerSink` 采用可重绑代理（随 `self._config.storage` 懒创建目标 `JsonlLedger` 或 `MemoryLedger`，经 `lambda: self._harness` 路由到当前活跃 `AgentHarness`）；
    - `resume()` 显式透传 `agent_id`/`parent_id`/`decision_engine`/`ledger_sink`/`owns_decision_engine`；`new_session()` 与 `_adopt_replacement()` 在切入新会话前排空旧会话自有后台裁决任务，并在采纳后重绑旁路账本目标路径与事件桥接，且未采纳 candidate 回滚调用 `replacement.aclose()` 时绝不误关共享外部引擎。
- **扩展钩子与 RPC / CLI 退出兜底**：
  - `extensions/api.py` 与 `extensions/runtime.py`：`AGENT_EVENT_TYPES` 新增 `"judgment_recorded"`，扩展 `TurnStartEvent` / `TurnEndEvent` 增加并透传三元组。
  - `src/tau_coding/rpc.py`：`_jsonable(value)` 对 `isinstance(value, BaseAgentEvent)` 启用 `model_dump(mode="json", by_alias=True, exclude_none=True)`（递归省略该事件及其嵌套模型如 `AssistantMessage`/`Usage`/`CompactionEndEvent` 中所有 `None` 字段，与 `JsonEventRenderer` 逐字段对齐；非事件 RPC 响应字典不变）；同时用 `try ... finally: await self._session.aclose()` 包裹 `RpcServer.run()`。
  - `src/tau_coding/cli.py`：`run_openai_rpc_mode` 的 `finally` 兜底 `await session.aclose()`，`run_print_mode` 将 `try ... finally: await session.aclose()` 提前到紧跟 `session = await prepared.adopt()` 之后。

### D6：`LLMJudgeProvider` 复用 `tau_ai` 的轻量工厂、终态映射与严格响应解析

- **现实约束与专用工厂**：`ModelProvider.stream_response` 不含按次 `max_retries` / `max_tokens` / `thinking_level` 参数且 MVP 不修改 `src/tau_ai/`。因此在 `src/tau_coding/judgment.py` 提供 `create_judge_provider(...)` 工厂，在底层 Provider 配置支持范围内强制构造独立轻量实例：
  - 所有支持配置强制 `max_retries=0` 与低 `max_tokens`（如 `256`–`512`）；
  - 按 API 显式压低/禁用思考：`Anthropic` 设 `thinking_mode="disabled"`；`Google` 设 `reasoning_effort="none"`；`OpenAICompatible` Chat 设 `reasoning_effort="none"` + `include_reasoning_effort_none=True`；
  - 对现有 `tau_ai` 底层尚不支持关闭推理或限输出上限的端点（如 `OpenAICodexProvider` 无 `max_output_tokens`、`/v1/responses` 忽略 `"none"`），由外层 `decide_soft`/`decide_hard` 超时与子 `CancellationToken` 双重兜底。
- **`TauAiJudgeModelClient` 流消费与终态映射**：
  - 调用 `stream_response(model=..., system=..., messages=[UserMessage(...)], tools=[], signal=child_token)` 并以 `async with contextlib.aclosing(stream):` 保证取消/超时时立即关闭底层 `httpx` 流。
  - 仅从终态 `AssistantDoneEvent.message.content` 中拼接 `TextContent.text`（忽略 `ThinkingContent`，不叠加 `TextDeltaEvent` 防止文本重复），并从 `AssistantDoneEvent.message.usage` 映射 `JudgeUsage`。
  - 异常与终态映射：任何阶段若检测到**父** `signal.is_cancelled()`，一律立即 `raise asyncio.CancelledError`（绝不被 `canonicalize_provider_stream` 合成的 `AssistantErrorEvent("Provider stream ended without a terminal event")` 或 `FakeProvider` 空流 EOF 误判为 fail-open）；否则 `AssistantErrorEvent(reason="aborted")` → `JudgeError(kind="cancelled")`，`AssistantErrorEvent(reason="error")` → `JudgeError(kind="provider_error")`（命中 429/限流诊断可映射 `"rate_limit"`），无终态空流 EOF → `JudgeError(kind="invalid_response")`。
- **`LLMJudgeProvider` 严格 JSON 解析**：
  - 允许剥离单层 Markdown JSON 代码围栏（` ```json ... ``` `），随后以 `json.loads(..., parse_constant=_reject_non_finite)` 解析（直接拒绝 `NaN`/`Infinity`/`-Infinity`）；
  - 校验顶层为 `dict` 且 `answers` 为 `dict`，忽略未知额外问题 ID，严格校验全部请求问题 ID 存在；
  - 所有数值字段明确排除 `bool`（`not isinstance(v, bool)`）并验证 `math.isfinite(v)` 与合法区间（`probability in [0, 1]`、`score in [0, len(levels) - 1]`）；`ChoiceAnswer` 校验 `choice in criteria`，若提供 `probabilities` 校验全部键属于 `criteria` 且值在 `[0, 1]`（非 `bool`、有限）。任何校验失败转为 `JudgeError(kind="invalid_response")`。

---

## 异步边界、取消传播与竞态/死锁防护

1. **取消传播与隔离树**：
   - 构造 `_LinkedCancellationToken(parent)`：`is_cancelled()` 在 `parent.is_cancelled()` 或自身 `cancel()` 被调用时返回 `True`，同时暴露 `is_parent_cancelled()` 严格区分外部父取消与 `decide_hard` 自生超时。
   - 在 `DecisionEngine` 与 `TauAiJudgeModelClient` 的全部检查点检测父令牌取消并立即 `raise asyncio.CancelledError`；所有 `try ... except Exception` 块绝不捕获 `BaseException`/`CancelledError`；同时说明纯轮询 `CancellationToken` 无法直接唤醒阻塞中的 HTTP/队列等待，实时抢占需配合 `task.cancel()`。
2. **`JudgeQueue` 无锁同步临界区与防槽位泄漏**：
   - 单线程 `asyncio` 下，等待者登记、取消清理与 `leave()` 均为**纯同步无 `await` 方法**（不使用 `asyncio.Lock`，避免取消 `finally` 路径引入二次取消挂起点致槽位永久泄漏）。
   - `leave()` 遍历活跃等待者并用共享 `self._clock()` 实时计算 `(effective_latency_rank, payload_size, arrival)` 选出最优未取消 waiter 唤醒（解决静态 `heapq` 对 `needed_by` 过期的键失效问题）；若等待者在排队期间被取消且恰好已被 `leave()` 唤醒，其 `finally` 同步接力调用 `leave()` 归还并发许可；支持可选 `max_queue_size` 限制后台影子洪峰。
3. **后台任务生命周期与关闭顺序**：
   - `DecisionEngine._background_tasks: set[asyncio.Task[Any]]` 持有强引用，每条任务挂 `_on_task_done` 回调移除集合并消费 `task.exception()`（消除 `Task exception was never retrieved`）；引擎维护 `_closed: bool`。
   - `await engine.aclose(drain_timeout_s=0.0)` 幂等可重入：置 `_closed = True` 阻断新任务派发，循环快照 `_background_tasks` 等待自然完成至 `drain_timeout_s`，随后取消全部剩余任务并 `await asyncio.gather(..., return_exceptions=True)` 直至集合为空。
   - `CodingSession._close_owned_resources()` 仅对会话自有引擎（`owns_decision_engine=True`）执行 `await self._decision_engine.aclose(drain_timeout_s=0.2)`，且必须置于**最前面**（在 `emit_session_shutdown`、`self._extension_runtime.aclose()` 与 `self._owned_providers` 之前），并用独立 `try ... except BaseException` 隔离以确保后续资源必被释放。
4. **并发写账本与事件合流竞态**：
   - `JsonlLedger` 在后台线程通过 `threading.Lock` + 跨进程文件锁串行化“按需建文件 + 一次性写完整单行 UTF-8 字节 + `flush`”，不阻塞事件循环，多协程与多进程共享 `default.ledger.jsonl` 均无交错残行。
   - `AgentHarness.emit_event()` 单监听器异常隔离，运行中经 per-run `asyncio.Queue` 合流至 `_run()` 的 `yield` 流，run 结束后仅通知常驻订阅者，绝不向已关闭异步生成器写入或抛错。

---

## 兼容性影响评估

| 维度 | 影响评估 |
| --- | --- |
| **既有事件构造与 Python API** | `agent_id` / `parent_id` / `run_id` 默认 `None`，所有既有 `AgentEvent`、`SessionOwnEvent` 与扩展 `TurnStartEvent` / `TurnEndEvent` 构造调用零破坏。 |
| **JSON Print 与 RPC Wire 协议** | 运行期间流出的每条事件（含 `agent_end`、compaction、auto-retry、`judgment_recorded` 与 `agent_settled`）新增 `"agentId"`、`"runId"`（子 Agent 另增 `"parentId"`）；RPC 对 `BaseAgentEvent` 及其全部嵌套模型（如 `AssistantMessage`/`Usage`/`CompactionEndEvent`）递归省略为 `None` 的可选字段，与 `--mode json` 保持逐字段一致，非事件 RPC 命令响应保留原有 `null` 语义。 |
| **Session ID 与 JSONL 会话树** | 保留 `*.ledger` 后缀与 `"archive"` 避免自定义 `--session-id` 路径碰撞；Ledger 写入独立延迟创建的 `<stem>.ledger.jsonl`，不向会话 JSONL 追加条目，不影响 `SessionState.from_entries()`、`/tree`、Compaction、工具历史修复或 `defer_authoritative_writes` 零落盘契约。 |
| **TUI 交互与会话切换** | `TuiEventAdapter`、`FinalTextRenderer`、`TranscriptRenderer` 基于 `isinstance` 分发，自动安全消费 `JudgmentRecordedEvent`；TUI `_prompt_run_id` 独立不受影响；`/new` 与 `/resume` 同步切换旁路账本与事件桥接。 |
| **性能与零配置开销** | 未配置引擎或 `default_mode="off"` 时全部 5 个入口均在 `build_state` 之前短路，零状态构造、零脱敏、零模型调用与零磁盘 I/O。 |

---

## 确定性测试方案与死代码清理计划

### 确定性测试矩阵（无外网、零墙钟抖动、沿用仓库 `@pytest.mark.anyio` 惯例与 `mypy --strict`）
> 所有新增异步测试一律沿用仓库既有的 `@pytest.mark.anyio` 装饰器（仓库无 `pytest-asyncio`），并显式约定 `anyio_backend="asyncio"`（与 `sigma_kernel` 纯 `asyncio` 语义一致）。

1. **`tests/test_sigma_kernel_spec_policy.py`**：`DecisionSpec` 校验（非法 version、空问题、重复问题 ID、缺逃生项）、动态 `questions_for`（含非法动态问题集 fail-open `error:bad_request`）、`three_zone`/`pick_choice`/`score_level`/`score_at_least` 闭区间边界与传入不匹配 `Answer` 抛 `TypeError`、`ABSTAIN` 单成员 `Enum` 收窄与 `is_stand_in`。
2. **`tests/test_sigma_kernel_engine.py`**：三态全序真值表、全部 5 个入口在 `off` 下于 `build_state` 前短路（含 `decide_soft` 返回 `DecisionResult`、`decide_many` 零写账）、`acts_in_shadow`、混合规则+模型 `source` 与全占位答案不误判 `"rule"`、`build_state`/`policy`/`on_ledger_error`/`fallback` 回调异常隔离与传播、`shadow` 故障保留真实 `reason`、单条/批量 `differs`（含可空 `OutT=None` 有效裁决与 `active` 生效）、全败 `error:all` / 混合弃权 `abstain` / 规则批量 `source="rule"` 聚合规则、`decide_shadow_async` 误用与关闭/无循环抛 `RuntimeError`、门控 `asyncio.Event` + `wait_ms=0` + 共享单调 `clock` 验证软超时原子 `late`（超时 `True`、按时恒 `False`）与硬超时无双写/子任务收敛、父 `CancellationToken` 与 `task.cancel()` 传播 `CancelledError`、`decide_many` 取消收敛全部兄弟任务、Ledger 故障计数与 warning，以及幂等 `aclose(drain_timeout_s=0)` 零任务残留与无未检索异常告警。
3. **`tests/test_sigma_kernel_cascade_queue.py`**：共享 `fake_clock` 的 `JudgeQueue` 验证小载荷 `inline` 插队大载荷 `background`、推进 `fake_clock` 越过 `needed_by` 动态降级、排队取消竞态接力不泄漏槽位、`RuleJudgeProvider` 命中短路（`judge="rule"`）与未命中透传、问题级 `capability` 覆盖跳过未信任层、实证铁律（可信 Tier1 返回 `0.52` 不升级 Tier2）、混合规则命中 + 模型失败产出 `unavailable` + `partial_tier_failure` warning、全层失败按错误优先级上抛，及 `CalibrationCurve` 映射保留 `said`。
4. **`tests/test_sigma_kernel_redact_digest.py`**：两阶段脱敏（含 Pydantic `Question`/`BaseModel`/`dataclass`/`Enum`/`Path` 归一化、非有限浮点拒绝、`MAX_TOKENS=4096` 与普通文本不误伤、嵌套 dict 保留 key、不同环境变量机器间 `state_digest` 一致而阶段二不泄密）。
5. **`tests/test_sigma_kernel_ledger_replay.py`**：`JudgmentRecord`（UUIDv4、`Z` 时间戳、`origin`、`has_judged`、`answers: dict[str, Answer]`、`record_state=False/True` 含超时保留与 `NaN` 降级 `None`）、`BatchSummary`（`<= 8` vs `> 8` 精确字段名 `state_digests`/`questions_digests`/`answers` 及 `off` 零写入）、四类 `JudgmentOutcomeRecord` 不变式、`MemoryLedger` FIFO 淘汰与 `decisions()` 视图、`JsonlLedger` 构造期零建文件 + 并发 20 写无残行、故障 Sink 告警、以及 `ReplayJudgeProvider` 过滤 `JudgmentOutcomeRecord` + 跨环境变量乱序命中 + 保留 `source="rule"` + 同键 FIFO/`exhausted`/`unmatched`（产出 `judge="unavailable"`）/改词失效。
6. **`tests/test_sigma_kernel_llm_adapter.py`**：验证 `create_judge_provider(...)` 正确注入 `max_retries=0`/低 `max_tokens`/API 思考关闭参数；经 `TauAiJudgeModelClient` 接入 `tau_ai.fake.FakeProvider` 与极简门控/故障 `ModelProvider`，验证 `ThinkingContent`+`TextContent` 提取不重复、Markdown 代码围栏、`bool`/`NaN`/越界概率分布/未声明选项 fail-open、父 `CancellationToken` 中途取消上抛 `CancelledError` 并触发 `aclosing` 关闭流，以及端到端 `RuleJudge → LLMJudge(FakeProvider) → JsonlLedger → ReplayJudge`（整联回放保留 `source="rule"`）闭环。
7. **`tests/test_agent_event_protocol.py`**：`BaseAgentEvent` 向后兼容、跨层契约测试断言 `JudgmentRecordedEvent` 与 `JudgmentRecord` 共享字段/词表一致、`AgentHarness` 同步入口 `_active_run_id` 无空窗、取消修复 `_notify` 路径、`emit_event()` 实时合流至 `_run()` 前端流（抵达 `--mode json`/`--mode rpc`/TUI）且不重复 `_notify`、单监听器异常隔离、迟到 `JudgmentRecordedEvent` 保留原 `run_1`、`CodingSession` 全部 `SessionOwnEvent`（含 4 处 `SessionAgentEndEvent`、compaction、auto-retry、route failover、`_active_turn_index`/`build_judgment_context()`、`agent_settled`）统一三元组、运行中 `steer`/`follow_up` 复用 `run_id`、`continue_()` 重入不清空活跃 ID、空闲操作隔离、`SessionManager.validate_session_id` 拒 `*.ledger`/`archive`、默认/新建/内存会话与 `resume()`/`new_session()` 切换旁路账本重绑及外部注入引擎所有权保护、`RpcServer.run()`/`cli.py` 异常退出调用 `aclose()`，以及 `--mode json` 与 `--mode rpc` 统一递归省略事件 `None` 且保留 RPC 响应 `null`。
8. **`tests/test_sigma_kernel_boundaries.py` & `tests/test_package_metadata.py`**：AST 白名单扫描断言 `src/sigma_kernel/` 仅导入 `stdlib | {"pydantic", "sigma_kernel"}`、`src/tau_agent/` 零反向导入 `sigma_kernel`/`tau_ai`/`tau_coding`/UI/CLI，两包均零动态导入、零 `Path.home()`/`expanduser()` 与本地路径常量；校验 `src/sigma_kernel/py.typed` 存在并打入 wheel。

### 死代码清理计划
- 本次不修改 `src/tau_agent/loop.py` 与 `src/tau_ai/`，不引入只写不读的冗余透传参数，不预埋尚无消费方的审批交互事件；现有 `CodingSession._diagnostic_context()` 通过新增可选 `run_id` 参数原位演进，不保留废弃重载。

---

## Risks / Trade-offs

- **[Risk] RPC 消费端若对事件 JSON 做精确键集合断言或依赖事件内显式 `null` 可选字段（如 `compaction_end.result: null`、`usage.reasoning: null`），统一启用递归 `exclude_none=True` 会产生行为变化** → Mitigation：在 `agent-event-protocol/spec.md` 与变更说明中明确该递归省略范围，实施阶段同步回归并更新 `tests/test_rpc.py` 与 `tests/test_rendering.py`。
- **[Risk] 现有 `tau_ai` 的 `OpenAICodexProvider` 不支持 `max_output_tokens` 且固定启用加密推理，`/v1/responses` 忽略 `reasoning_effort="none"`** → Mitigation：MVP 不触碰 `src/tau_ai/`，由 `create_judge_provider(...)` 在底层支持范围内关闭重试与思考，并在外层由 `JudgeQueue`、`decide_soft`/`decide_hard` 硬超时与 `aclosing` 兜底；后续如需对 Codex/Responses 强制压低推理再在独立变更中扩展 `tau_ai`。
- **[Risk] 现有 `CancellationToken` 为纯轮询协议，无法直接唤醒阻塞在 HTTP 建连/TTFB 或 `JudgeQueue` 的协程** → Mitigation：所有边界均检测父令牌取消并抛 `CancelledError` 防止被 fail-open 吞没，需实时抢占的场景配合 `task.cancel()` 触发 `CancelledError` 与 `contextlib.aclosing`。
- **[Risk] `batch.size > 8` 省略逐项摘要，且 `ReplayJudgeProvider` 不支持按级联层子集局部回放** → Mitigation：在 `proposal.md` 与 `specs/judgment-ledger/spec.md` 中明确该边界；整联回放通过 `Answer.judge == "rule"` 保持 `source` 一致，后续大输出分块场景可通过 `toolAdmissionBatch` 将单批次控制在 `<= 8` 项纳入可回放范围。
- **[Risk] `decide_soft` 迟到完成时原异步流已结束，前端无法从该流直接收到迟到的 `JudgmentRecordedEvent`** → Mitigation：运行中完成的裁决经 `AgentHarness._run()` 队列实时合流抵达前端流；run 结束后的迟到裁决依然通过 `JsonlLedger` 可靠落盘且标 `late=True`，同时推送给常驻 `AgentHarness` 订阅者（单监听器异常隔离），绝不向已关闭生成器写数据。
