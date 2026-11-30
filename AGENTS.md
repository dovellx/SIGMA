# SIGMA Agent Instructions

SIGMA 是基于 Tau（v0.4.12）完全接管并独立演进的 Python 终端 Coding Agent。项目定位为**日常主力 Coding Agent 产品**，在保留 Tau 清晰分层与事件驱动内核的基础上，围绕 **Judgment Kernel（双系统裁决与 Shadow Ledger）、上下文工程与安全门禁、多 Agent 编排、三层透明记忆、开源评测薄适配层** 持续演进。

SIGMA 不再追踪上游 `huggingface/tau` 的路线图，也不再追求与上游无痛 rebase。

## Planning & Specification Workflow (OpenSpec)

- **OpenSpec 是 SIGMA 唯一的规划、设计与行为规范入口**：
  - `openspec/specs/`：记录 SIGMA 新增能力及对原 Tau 行为契约的修改/覆盖（Delta-First，不回填未改动的原 Tau 模块）。
  - `openspec/changes/<name>/`：进行中的功能、重构与迁移变更（`proposal` → `specs` → `design` → `tasks`）。
  - 所有 OpenSpec 产物与设计规则遵循 [openspec/config.yaml](openspec/config.yaml)。
- **历史文档定位**：仓库中原有的 `dev-notes/` 与 `plans/` 仅作为上游 Tau 的历史架构参考归档，不再作为 SIGMA 的活跃规划入口；不再要求维护上游 `website/content/` 或映射 Pi 设计。
- **变更分级流程**：
  - 涉及核心内核、事件协议、并发编排或持久化格式的重型变更，走 `openspec-new-change` → `openspec-continue-change` 逐份审阅，并在编码前做独立设计评审。
  - 边界清晰的轻量清理、迁移或增量能力变更，可走 `openspec-propose`。

## Architecture Boundaries

SIGMA 采用渐进双轨（Strangler）方式从 `tau_*` 演进到 `sigma_*`：先切换用户侧身份（`sigma` CLI、`SIGMA_HOME` / `~/.sigma`、`.sigma/`），新增核心子系统直接建在 `src/sigma_*`，待核心架构稳定后再统一收口迁移原 `tau_*` 包名。

```text
应用与适配层:  tau_coding (CLI / TUI / RPC / 资源)  +  sigma_eval (Inspect AI 等开源评测薄适配)
可移植核心层:  tau_agent (Loop / Harness / Events / Session)
               + sigma_kernel (裁决内核 / Cascade / Shadow-Active / Ledger)
               + sigma_orchestrator (Coordinator / Typed Subagents / Worktree)
               + sigma_memory (L1 指针与遗忘 / L2 JSONL 树 / L3 Markdown + SQLite FTS5)
模型流式层:    tau_ai (多 Provider 流式适配 / 重试 / 缓存 / FakeProvider)
```

必须严守以下架构红线：

1. **核心内核纯净度**：`tau_agent`、`sigma_kernel`、`sigma_orchestrator`、`sigma_memory` 严禁依赖 Textual、Rich、Typer/CLI 参数以及本地配置路径（如 `~/.sigma` / `~/.tau`）。
2. **事件流是唯一前端契约**：模型流、工具执行、裁决 Verdict、审批请求、子 Agent 生命周期与记忆操作统一以强类型事件发出；TUI、Print 渲染器、RPC、Ledger 与 Eval 只消费事件。
3. **跨 Agent 统一治理**：多 Agent 子任务复用同一套 `AgentHarness` 与 `Judgment Kernel`，事件与 Ledger 记录统一携带 `agent_id / parent_id / run_id`，审批统一冒泡到主前端处理。
4. **Shadow 先行原则**：新增自动化决策点默认支持 `active / shadow / off` 三态，先在 `shadow` 模式下通过 Ledger 验证误杀率与延迟，再切换至 `active`。
5. **保持工具与交互解耦**：无头模式（`-p` / 评测）遇到需人工确认（`ask`）的工具调用必须默认 fail-closed，除非显式指定允许自动执行的模式。

## Development Workflow & Verification Gates

- 所有 Python、测试和静态检查命令统一通过 `uv` 运行：
  ```bash
  uv run pytest
  uv run ruff check .
  uv run ruff format --check .
  uv run mypy
  ```
- OpenSpec 变更在设计冻结与归档前均需通过严格校验：
  ```bash
  openspec validate <change-name> --strict
  ```
- 优先小步增量开发，每个变更先补齐或更新行为测试再扩展能力。
- 保持提交原子化：每个 commit 只包含一个连贯的功能、修复、规范更新、重构或清理。
- 偏好简单、显式的抽象，避免过度框架化。

## Python Guidelines

- 遵循 `pyproject.toml` 声明的 Python 版本（`>=3.12`）与 `mypy --strict` 类型要求。
- 核心消息、事件、裁决结果、工具结果和会话/Ledger 记录优先使用带类型标注的 `dataclass(frozen=True, slots=True)` 或 Pydantic v2 模型。
- 保持异步边界清晰，工具执行与子 Agent 调度必须正确传播取消信号（cancellation）。
- 核心循环、裁决内核、编排与记忆逻辑必须使用 fake provider（`tau_ai.fake`）、fake judge 与 fake tools 编写无网络、确定性的单元测试。
- 不得在核心包中写死特定模型厂商的私有假设。

## Language & Communication Conventions

- OpenSpec 产物、架构文档与中文注释以**中文为主、英文专业术语与标识符**撰写。
- 源码标识符、事件类型名、决策点 ID（如 `tool.risk`、`tool.admission`、`turn.completion`、`memory.recall`）与配置键统一使用英文。

## GitHub Issue & PR Formatting

- 通过 `gh` CLI 创建或编辑 Issue / PR 时，使用临时文件或 heredoc 搭配 `--body-file` 传入多行 Markdown，不要在 `--body` 字符串里写转义 `\n`。
- 创建或修改后，必要时用 `gh issue view ... --json body` 或 `gh pr view ... --json body` 检查实际渲染结果。
