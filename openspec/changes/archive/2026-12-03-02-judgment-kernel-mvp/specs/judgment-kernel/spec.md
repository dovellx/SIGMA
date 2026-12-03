# judgment-kernel Specification

## Purpose

定义 SIGMA 可移植双系统裁决内核（`sigma_kernel`）的外部行为契约，涵盖声明式决策点与原语、策略阈值边界、三态优先级与全入口零开销短路、四类执行入口与无双写硬超时、封闭错误词表与回调异常隔离、单一脱敏与摘要流水线、规则快路径与按能力路由级联、共享时钟无锁优先级队列与取消传播，以及严格叶节点纯净度边界。

## ADDED Requirements

### Requirement: Declarative decision-point specification and typed question primitives
系统 MUST 提供不可变泛型 `DecisionSpec[InT, OutT]`（`@dataclass(frozen=True, slots=True)`），声明 `id`、`version >= 1`、静态 `questions` 或动态 `questions_for`、`capabilities`、`cache_impact`、`latency`、`acts_in_shadow = False` 与纯同步 `build_state`/`policy`/`fallback`。问题原语 MUST 支持 `boolean`（`[0, 1]`）、`choice`（默认必含逃生项）与 `score`（`levels >= 2`），且均支持可选问题级 `capability: Capability | None = None`（缺省继承 `spec.capabilities`）。

#### Scenario: Reject invalid decision spec definitions at construction time
- **WHEN** 构造 `version < 1`、`questions` 与 `questions_for` 均为空、问题 ID 重复、或未启用 `allow_choices_without_escape` 且缺少逃生选项的 `ChoiceQuestion` 规格
- **THEN** 规格构造立即抛出校验异常，拒绝创建该决策点

#### Scenario: Dynamic candidate questions share one state payload and validate dynamically
- **WHEN** 决策点通过 `questions_for(input)` 为多个候选项动态生成合法问题集合，或动态返回空列表/重复问题 ID/缺逃生项
- **THEN** 合法动态问题共享一份 `state` 并在单次评估请求中按问题 ID 回传给 `policy`；非法动态问题集 fail-open 返回 `fallback(input)` 且记 `reason="error:bad_request"`

### Requirement: Boolean three-zone and choice policy thresholds
`three_zone(answer, no=0.2, yes=0.8)`（`0 <= no < yes <= 1`）MUST 按闭区间判定：`>= yes` 返回 `"yes"`，`<= no` 返回 `"no"`，`(no, yes)` 返回 `"unsure"`。`pick_choice(answer, min_probability=0.6)` 对逃生项返回 `None`；有分布时 `>= min_probability` 或无分布时接受，否则返回 `None` 且不隐式触发 `ABSTAIN`。上述函数 MUST 接受宽联合类型 `Answer`，类型不匹配时抛出 `TypeError`。

#### Scenario: Exact threshold boundaries on three_zone and pick_choice
- **WHEN** 分别以 `probability=0.2`、`0.8`、`0.5` 调用默认 `three_zone`，以选中概率 `0.6` 与 `0.599` 调用默认 `pick_choice`，并传入不匹配回答子类
- **THEN** `three_zone` 依次返回 `"no"`、`"yes"`、`"unsure"`；`pick_choice` 对 `0.6` 返回该选项、对 `0.599` 返回 `None`；不匹配回答子类抛出 `TypeError`

#### Scenario: pick_choice returning None leaves ABSTAIN decision to policy
- **WHEN** 某决策点 `policy` 收到 `pick_choice(answer) is None`
- **THEN** 若 `policy` 显式返回 `ABSTAIN`，引擎返回 `fallback(input)` 且 `reason="abstain"`；若 `policy` 返回自定义业务值（如 `"unsure"`），引擎视其为有效裁决而不记 `abstain`

### Requirement: Score policy helpers, typed abstention, and stand-in detection
系统 MUST 提供接受宽类型 `Answer`（不匹配抛 `TypeError`）的 `score_level(answer, *, max_level: int)`（`max_level >= 1`，按 `max(0, min(max_level, math.floor(answer.score + 0.5)))` 夹紧）与 `score_at_least(answer, min_score)`。`ABSTAIN` MUST 定义为 `mypy --strict` 可收窄的单成员 `Enum` 哨兵；返回 `ABSTAIN` 时引擎 MUST 记 `has_judged=False`、`judged=None`、`source="fallback"`、`reason="abstain"`、`differs=False`；`is_stand_in` MUST 识别 `untrusted`/`unavailable`。

#### Scenario: Score helpers and stand-in detection enforce exact semantics
- **WHEN** 对 `ScoreAnswer(score=1.5)` 调用 `score_level(..., max_level=2)` 与 `score_at_least(..., 1.5)`，对 `ScoreAnswer(score=3.8)` 调用 `score_level(..., max_level=2)`，并传入非法 `max_level=0`；对 `judge="untrusted"` 的中性答案调用 `is_stand_in`
- **THEN** `score_level(1.5, max_level=2)` 返回 `2`、`score_level(3.8, max_level=2)` 夹紧返回 `2`、`max_level=0` 抛出 `ValueError`、`score_at_least` 返回 `True`、`is_stand_in` 返回 `True`

### Requirement: Tri-state mode precedence and acts_in_shadow
`DecisionEngine.get_mode(spec_id)` MUST 按严格全序解析有效模式：`modes[spec_id]`（显式单点覆盖，最高） > `default_mode == "off"`（压过内置默认） > `built_in_modes[spec_id]` > `default_mode`（默认 `"shadow"`）。`acts_in_shadow=True` 表示在 `"shadow"` 模式下也采纳 Judge 裁决作为 `outcome` 并保持原 `latency` 优先级；默认 `False` 时 `"shadow"` 降级为 `background` 并对外返回 `fallback`。

#### Scenario: Full precedence table across explicit override, default off, and built-in shadow
- **GIVEN** `built_in_modes={"a": "shadow", "b": "shadow"}`、`modes={"a": "active"}`、`default_mode="off"`
- **WHEN** 分别查询 `"a"`、`"b"` 与未配置点 `"c"` 的有效模式
- **THEN** `"a"` 为 `"active"`（显式覆盖胜出），`"b"` 为 `"off"`（全局 off 压过内置 shadow），`"c"` 为 `"off"`；若切换 `default_mode="active"`，`"b"` 为 `"shadow"`、`"c"` 为 `"active"`

#### Scenario: acts_in_shadow applies judge verdict in shadow mode
- **GIVEN** 某决策点声明 `acts_in_shadow=True` 且有效模式为 `"shadow"`
- **WHEN** 调用 `engine.decide(spec, input, context=...)` 且 Judge 产出有效裁决 `V`
- **THEN** 返回 `outcome=V`、`source="judge"`、`reason=None`，且不将队列优先级降级为 `background`

### Requirement: Zero-overhead off-mode short-circuit
当某决策点有效模式为 `"off"` 时，`decide`、`decide_shadow_async`、`decide_soft`、`decide_hard` 与 `decide_many` 全部 5 个入口 MUST 均在调用 `build_state`、`questions_for`、脱敏与任何 Judge 之前立即短路，仅调用 `spec.fallback(input)` 返回 `source="fallback"`、`reason="off"`、`has_judged=False`、`differs=False`（`decide_soft` 亦返回该 `DecisionResult` 而非 `None`），整条或整批均不派发任务、不写 Ledger 也不触发事件桥接。

#### Scenario: Off mode short-circuits all five entrypoints before build_state
- **GIVEN** 某决策点有效模式为 `"off"`，且 `build_state` 与 `questions_for` 若被调用则抛出断言异常
- **WHEN** 分别调用 `decide`、`decide_shadow_async`、`decide_soft(..., wait_ms=0)`、`decide_hard(..., wait_ms=0)` 与 `decide_many`
- **THEN** 全部 5 个入口均成功返回 `fallback`（`source="fallback"`、`reason="off"`、`differs=False`），`build_state`、`questions_for`、Judge、后台任务与 Ledger 均零调用

### Requirement: Blocking decide and non-blocking decide_shadow_async entrypoints
`DecisionEngine` MUST 拆分为无副作用内部评估 `_evaluate` 与单点落盘 `_record`。`decide(...) -> DecisionResult[OutT]` MUST 始终等待评估与写账完成，若传入 `needed_by` 且完成时 `clock() > needed_by` 记 `late=True`。同步方法 `decide_shadow_async(...) -> DecisionResult[OutT]` MUST 在 `"shadow" and not acts_in_shadow` 下立即返回 `fallback` 并派发受控后台任务（`"active"`/`acts_in_shadow=True` 抛 `ValueError`，无运行中事件循环或已关闭引擎抛 `RuntimeError`）。

#### Scenario: decide_shadow_async dispatches non-blocking shadow and rejects active or closed misuse
- **WHEN** 分别对 `"shadow"`（`acts_in_shadow=False`）、`"active"` 以及已关闭引擎调用 `decide_shadow_async`
- **THEN** `"shadow"` 立即返回 `fallback`（`reason="shadow"`）并在后台完成裁决落盘；`"active"` 抛出 `ValueError`；已关闭或无运行中事件循环时抛出 `RuntimeError`

### Requirement: Soft timeout atomic late tracking and single-write hard timeout
`decide_soft(..., wait_ms) -> DecisionResult[OutT] | None`（`wait_ms >= 0`）MUST 在按时交付结果时恒记 `late=False`，超时立即返回 `None` 并将任务转入后台落盘且恒记 `late=True`（若引擎已关闭则取消任务不托管）。`decide_hard(..., wait_ms) -> DecisionResult[OutT]`（`wait_ms >= 0`）MUST 仅对 `_evaluate` 施加子令牌超时；纯超时取消子令牌并待子任务收敛后单次写入 `reason="error:timeout"`，绝不双写账本、不留后台任务也不取消父运行。

#### Scenario: Deterministic soft timeout returns None and marks late solely from caller timeout
- **GIVEN** 注入可控单调时钟与 `asyncio.Event` 门控的 `FakeJudgeProvider`，调用 `decide_soft(..., wait_ms=0)`
- **WHEN** 在门控未释放前触发软超时返回，随后释放门控完成后台落盘；另一次调用在门控已就绪时按时返回
- **THEN** 超时调用立即返回 `None` 且后台落盘 `JudgmentRecord.late is True`；按时返回调用即使推进时钟后 `JudgmentRecord.late` 仍恒为 `False`

#### Scenario: decide_hard writes exactly one timeout record without double-writing or leaking child tasks
- **GIVEN** 一个被门控阻塞的 Judge，调用 `decide_hard(..., wait_ms=0)`
- **WHEN** 触发硬超时并在临界点释放门控
- **THEN** 子取消令牌被置位、子任务彻底收敛后仅写入 1 条 `reason="error:timeout"` 记录并返回 `fallback`，`_background_tasks` 为空且父任务未被取消

### Requirement: Closed source, reason, and error-kind vocabularies and differs definition
`source` MUST 取自 `"rule" | "judge" | "fallback"`：仅当有效采纳且非占位答案集非空、全部满足 `a.judge == "rule"` 时记 `"rule"`（避免全占位答案空真值误判），其余有效采纳记 `"judge"`。`JudgeErrorKind` MUST 封闭为 `bad_request`/`timeout`/`cancelled`/`rate_limit`/`unavailable`/`provider_error`/`invalid_response`/`policy_error`。`reason` 仅在 `"fallback"` 时非空，失败/弃权优先于 `"shadow"`。单条 `differs` MUST 按 `has_judged and canonical_json(to_json_value(judged)) != canonical_json(to_json_value(fallback))` 计算。

#### Scenario: Mixed rule and LLM hit resolves source to judge while all-stand-in never resolves to rule
- **GIVEN** 决策点 A 同时包含规则命中与 LLM 回答；决策点 B 全部问题均为 `judge="untrusted"` 占位答案且 `policy` 返回业务值 `"unsure"`
- **WHEN** 在 `active` 模式下分别执行 A 与 B
- **THEN** A 与 B 均返回 `source="judge"`（B 不得误判为 `"rule"`）

#### Scenario: Shadow failure preserves error reason and active differs handles nullable OutT
- **GIVEN** 决策点 1 的 `fallback` 返回 `"allow"`，决策点 2 的 `OutT` 为 `str | None` 且 `fallback` 返回 `"keep"`
- **WHEN** 决策点 1 在 `shadow` 下遇到 `invalid_response`、在 `active` 下裁决为 `"deny"`；决策点 2 在 `active` 下有效裁决为 `None`
- **THEN** 决策点 1 的 `shadow` 故障返回 `reason="error:invalid_response"`、`differs=False`，`active` 裁决 `"deny"` 返回 `differs=True`；决策点 2 返回 `has_judged=True`、`judged=None`、`differs=True`

### Requirement: Callback exception isolation and fallback propagation
当 `build_state`、`questions_for`、归一化或脱敏抛出异常时，引擎 MUST fail-open 返回 `fallback` 并记 `reason="error:bad_request"`；当 `policy` 抛出异常时 MUST fail-open 记 `reason="error:policy_error"`；`on_ledger_error` 回调自身异常 MUST 被隔离忽略；而 `spec.fallback(input)` 抛出异常 MUST 直接向上传播。

#### Scenario: Policy and build_state exceptions fail open while fallback exceptions propagate
- **WHEN** 分别执行 `build_state` 抛 `ValueError`、`policy` 抛 `KeyError` 与 `fallback` 抛 `RuntimeError` 的决策点
- **THEN** 前两者分别 fail-open 返回 `fallback` 并记 `reason="error:bad_request"` 与 `reason="error:policy_error"`；后者向调用方传播 `RuntimeError`

### Requirement: Batch execution failure filling, sibling cancellation, and aggregate reason/source precedence
`decide_many` MUST 保序返回等长列表，失败/弃权项填各自 `fallback`；外层取消时 MUST 取消并等待全部兄弟子任务收敛后再传播 `CancelledError`。聚合 `reason` 按全序：`batch.failures == batch.size > 0` → `"error:all"`；全无有效 `judged` → `"abstain"`；非 `acts_in_shadow` 的 `shadow` → `"shadow"`；否则 `None`。聚合 `source`：有聚合 `reason` 时为 `"fallback"`，否则全部有效非弃权项均为 `"rule"` 时记 `"rule"`，否则 `"judge"`。

#### Scenario: Partial batch failure fills fallback while all-failed and all-abstain follow precedence
- **WHEN** 分别执行 3 条中第 2 条超时（其余 2 条全命中规则）、2 条全部超时、以及 2 条中 1 条 `abstain` 另 1 条超时
- **THEN** 3 条批次保序返回且第 2 项为 `fallback`（`reason="error:timeout"`），聚合 `reason` 为 `None`、聚合 `source="rule"`；2 条全败聚合记 `source="fallback"`、`reason="error:all"`；1 弃权 1 超时聚合记 `source="fallback"`、`reason="abstain"`

#### Scenario: Cancelling decide_many aborts and converges all in-flight sibling tasks
- **GIVEN** 一个 4 项 `decide_many(..., concurrency=2)` 在门控处阻塞 2 个在途子任务
- **WHEN** 调用方取消外层 `decide_many` 任务
- **THEN** 全部在途兄弟子任务被取消并等待收敛后向外传播 `asyncio.CancelledError`，不遗留未完成任务

### Requirement: Two-stage redaction and environment-invariant digest pipeline
引擎 MUST 执行固定流水线：`build_state` 与 `questions_for` 经 `to_json_value` 归一化（`BaseModel` 固定 `model_dump(mode="json", by_alias=False, exclude_none=True, exclude_defaults=False)`、`dataclass` 排除 `None`、`Enum` 取 `.value`、`Path` 转 `str`）→ 阶段一纯函数 `redact_patterns_json` → `canonical_json` UTF-8 SHA-256 摘要 → 阶段二环境变量 `redact_known_json` 构造 `JudgeRequest`。

#### Scenario: Pydantic Question models normalize to JSON before redaction and canonical hashing
- **GIVEN** 决策点使用 Pydantic `BooleanQuestion` / `ChoiceQuestion` 且指令文本含形制密钥，另有一输入在 `build_state` 返回 `float("nan")`
- **WHEN** 引擎分别构造 `JudgeRequest`
- **THEN** 合法 Pydantic `questions` 先经 `to_json_value` 转为纯 JSON 字典再完成形制脱敏与 `questions_digest` 计算（不报 `bad_request`）；含 `NaN` 的状态在规范 JSON 序列化时 fail-open 返回 `reason="error:bad_request"` 且安全记账

#### Scenario: Environment variable differences do not alter state_digest across machines
- **GIVEN** 载荷文本包含无特殊形制的字符串 `"custom-token-987654321"`，录制机设置了 `MY_API_KEY="custom-token-987654321"` 而回放机未设置该环境变量
- **WHEN** 两台机器对同一输入构造 `JudgeRequest`
- **THEN** 录制机发往 `JudgeProvider` 的 `request.state` 中该值被阶段二脱敏为 `[redacted]`，且录制机与回放机生成的 `request.state_digest` 完全一致

### Requirement: Credential redaction scope and exact env-var matching rules
`redact_patterns_json` 与 `redact_known_json` MUST 任意深度递归处理 `dict`（保留 key，仅脱敏字符串 value）与 `list`/`tuple`：阶段一替换 PEM 私钥、`sk-*`、GitHub/GitLab/Slack/AWS/Stripe/npm/HF token、JWT、`Bearer`/`Basic` 含数字 `>=12` 字符令牌、URL 内嵌密码及凭据键赋值；阶段二收集环境变量名匹配正则 `(?i)SECRET|TOKEN|PASSWD|PASSWORD|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL|(?:^|_)KEYS?(?:_|$)` 且去空白后长度 `>= 16` 或（长度 `>= 8` 且含数字）的值按长度降序替换。依赖明文凭据特征的规则 MUST 在 `build_state` 中提取为显式布尔事实字段。

#### Scenario: Nested structures redact secrets while preserving keys and non-secret values
- **GIVEN** 环境变量 `MY_API_KEY="sk-live-secret-value-9999"` 与 `MAX_TOKENS="4096"`，且 `build_state` 返回嵌套 dict 含形制密钥、带密码 URL `https://u:p@host` 及正常文本 `"fix the password reset flow"`
- **WHEN** 引擎构造 `JudgeRequest`
- **THEN** 嵌套 value 中的密钥与 URL 密码均被替换为 `[redacted]`，dict 的 key、`"4096"` 与 `"fix the password reset flow"` 保持原样

### Requirement: Per-point judge routing, rule fast-path, and capability-only cascade
`DecisionEngine` MUST 支持 `set_judge_for(spec_id, judge)` 单点路由。`RuleJudgeProvider` 命中规则时直接结算对应问题（`Answer.judge="rule"`）并短路后续层，未命中问题透传。`CascadeJudge` MUST 按每个问题的有效能力（问题级 `question.capability` 优先，缺省回退 `spec.capabilities`）检查 `JudgeProfile.capabilities` 与故障进行级联，严禁因可信层返回中间概率而升级给后续层；命中单调分段线性 `CalibrationCurve` 时映射概率并保留原值于 `Answer.said`。

#### Scenario: Rule hit short-circuits LLM while rule miss falls through
- **GIVEN** `CascadeJudge([RuleJudgeProvider, LLMJudgeProvider])`
- **WHEN** 输入命中规则与未命中规则分别执行
- **THEN** 命中时 `source="rule"` 且 `LLMJudgeProvider` 调用次数为 0；未命中时透传至 `LLMJudgeProvider` 并记录 `tiers` 明细

#### Scenario: Uncertain probability from a trusted tier is NOT escalated
- **GIVEN** `CascadeJudge([Tier1(trusted classify), Tier2(trusted classify)])`，Tier1 返回 `probability=0.52`
- **WHEN** 执行该 `classify` 问题
- **THEN** Tier1 答案原样保留，Tier2 调用次数为 0，最终由策略收敛至安全 `fallback`

### Requirement: Cascade partial failure degradation and error precedence
`CascadeJudge` 全部层执行完毕后：若全请求零有效回答且至少有一个受信任层尝试并全部报错，MUST 按优先级 `bad_request > invalid_response > rate_limit > timeout > unavailable > provider_error` 抛出 `JudgeError`；若部分问题已获有效回答而另一些问题因受信任层报错未决，MUST 填入 `neutral_answer(question, judge="unavailable")` 并附 `JudgeWarning(type="partial_tier_failure")`；无任何受信任层的问题 MUST 填入 `neutral_answer(question, judge="untrusted")`。

#### Scenario: Per-point routing, per-question capability skip, and partial tier failure work deterministically
- **WHEN** 为 `"tool.risk"` 绑定专用 Judge；共享级联中 Tier1 声明 `capabilities={"relate": False}`；另一次双问题裁决中 `RuleJudge` 命中 `q1` 而 `LLMJudge` 对 `q2` 报错超时
- **THEN** `"tool.risk"` 仅调用专用 Judge；其他点的 `relate` 问题跳过 Tier1 交由 Tier2 作答；双问题部分失败场景下 `q1` 保留规则答案、`q2` 填 `unavailable` 占位并附带 `JudgeWarning(type="partial_tier_failure")`

### Requirement: LLM judge adapter contract and dedicated lightweight provider factory
`LLMJudgeProvider` MUST 通过极简 `JudgeModelClient` 协议适配任意 `tau_ai` `ModelProvider` 与 `FakeProvider`，不在 `sigma_kernel` 内导入 `tau_ai`。鉴于 `ModelProvider.stream_response` 不含调用级重试/思考参数，宿主适配层（`tau_coding/judgment.py`）MUST 提供专用 Judge Provider 工厂，在底层 Provider 配置支持范围内强制 `max_retries=0` 并限制思考/输出预算（底层不支持的端点由外层硬超时与 `CancellationToken` 兜底）。

#### Scenario: Lightweight judge provider factory disables retries and constrains thinking/output budget
- **WHEN** 通过 `create_judge_provider(...)` 为 Anthropic、Google 与 OpenAI-compatible Chat 构建专用 Judge Provider
- **THEN** 生成的 Provider 配置均显式设置 `max_retries=0`、小上限 `max_tokens` 与对应 API 的思考关闭/压低参数

### Requirement: Strict LLM JSON response validation and stream terminal mapping
`TauAiJudgeModelClient` MUST 以 `contextlib.aclosing` 关闭流、仅从 `AssistantDoneEvent.message` 的 `TextContent` 提取文本（忽略 `ThinkingContent` 且不叠加 `TextDeltaEvent`），并按确定规则映射 `AssistantErrorEvent` 与空流 EOF（父令牌已取消则立即抛 `CancelledError`）。`LLMJudgeProvider` MUST 支持剥离单层 Markdown JSON 围栏、忽略未知额外问题 ID，拒绝 `NaN`/`Infinity` 与 `bool` 冒充数值、校验必需问题 ID 齐全、范围合法与 `ChoiceAnswer.probabilities` 键值有效，非法转为 `invalid_response`。

#### Scenario: Valid FakeProvider response succeeds while malformed, bool, NaN, or aborted streams map deterministically
- **WHEN** 经适配器接入的 `FakeProvider` 或门控 `ModelProvider` 分别返回合法含 `ThinkingContent`+`TextContent` 的 JSON、Markdown 代码围栏 JSON、`probability: true`/`NaN`、未声明选项 JSON 及非取消空流
- **THEN** 前两者产出强类型 `Answer`（无文本重复）与 `JudgeUsage`；后三者均转化为 `source="fallback"`、`reason="error:invalid_response"` 且不抛出未捕获异常

### Requirement: Shared-clock lock-free priority queue with dynamic deadline downgrade
`JudgeQueue(concurrency, *, clock=time.monotonic, max_queue_size=None)` MUST 与 `DecisionEngine` 共享同一单调时钟 `clock` 用于 `needed_by` 降级与 `queued_ms` 计算。其等待者登记、取消清理与槽位唤醒 `leave()` MUST 在单线程同步无 `await` 临界区内完成（避免异步锁引入二次取消挂起点致槽位泄漏），并在 `leave()` 时按当前 `clock()` 动态计算 `(effective_latency_rank, payload_size, arrival)`（`inline < parallel < background`；过 `needed_by` 降级 `background`）。

#### Scenario: Inline small request preempts queued background large request using shared fake clock
- **GIVEN** `JudgeQueue(concurrency=1, clock=fake_clock)` 当前由门控 `Event` 阻塞 1 个在途请求，队列已排入大载荷 `background` 请求与后到的小载荷 `inline` 请求；另有一带 `needed_by` 的 `inline` 请求在推进 `fake_clock` 后过期
- **WHEN** 释放首个在途请求的门控 `Event`
- **THEN** 未过期的 `inline` 请求优先于更早到达的 `background` 请求出队，而推进 `fake_clock` 越过 `needed_by` 的请求被动态降级为 `background`

### Requirement: Cancellation propagation across token boundaries and idempotent shutdown
外部取消（`asyncio.CancelledError` 或父 `CancellationToken.is_cancelled()`）MUST 在所有评估与适配器边界被检测并向上传播 `asyncio.CancelledError`，绝不被 fail-open 吞没。`await engine.aclose(drain_timeout_s=...)` MUST 幂等且进入 `_closed` 态禁止派生新后台任务，循环等待后台任务至超时后取消全部剩余任务并收敛，且所有后台任务 done-callback 均消费异常避免未检索任务异常告警。

#### Scenario: Parent CancellationToken and task.cancel propagate CancelledError while aclose converges idempotently
- **WHEN** 分别对门控阻塞的 Judge 执行父 `CancellationToken.cancel()`、调用方 `task.cancel()`，并在存在未结束后台影子任务时并发调用 `await engine.aclose(drain_timeout_s=0)`
- **THEN** 父 `CancellationToken` 与 `task.cancel()` 均向外传播 `asyncio.CancelledError` 而不被 fail-open 吞没；`aclose(drain_timeout_s=0)` 幂等取消并收敛全部剩余后台任务且关闭后 `decide_shadow_async` 抛出 `RuntimeError`

### Requirement: Strict leaf-package purity and packaging boundary
`src/sigma_kernel/` MUST 作为绝对叶节点包：仅允许依赖 Python 3.12 标准库与 `pydantic`（禁止 `anyio`、`tau_*`、`textual`、`rich`、`typer` 与 `importlib`/`__import__`），严禁在 `src/sigma_kernel/` 与 `src/tau_agent/` 中调用 `Path.home()`/`expanduser()` 或出现 `SIGMA_HOME`/`TAU_HOME`/`.sigma`/`.tau`/`~/.sigma`/`~/.tau` 路径构造；`src/sigma_kernel/` MUST 含 PEP 561 `py.typed`，且 `pyproject.toml` MUST 将其纳入 wheel 与 `mypy --strict`。

#### Scenario: Static AST boundary check enforces leaf-package whitelist and core purity
- **WHEN** 扫描 `src/sigma_kernel/` 与 `src/tau_agent/` 下全部 `.py` 文件的 AST 导入节点、动态导入调用与路径构造节点，并检查 wheel 包元数据
- **THEN** `src/sigma_kernel/` 仅导入白名单模块、`src/tau_agent/` 零反向导入 `sigma_kernel`/`tau_ai`/`tau_coding`/UI/CLI，两包均无本地路径硬编码或 `Path.home()`/`expanduser()` 调用，且 `sigma_kernel/py.typed` 存在并打入 wheel
