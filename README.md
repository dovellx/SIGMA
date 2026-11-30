# SIGMA

**SIGMA** 是一个面向日常主力开发场景独立演进的 Python 终端 Coding Agent（基于 Tau v0.4.12 接管演进）。它在保留清晰分层与事件驱动内核的基础上，围绕 **Judgment Kernel、上下文工程与安全门禁、多 Agent 编排、三层透明记忆与开源评测薄适配层** 持续演进。

## Architecture

SIGMA 采用渐进双轨（Strangler）策略：用户侧主身份已切换为 `sigma` CLI、`sigma-agent` 发行包、`~/.sigma` 主目录与 `.sigma/` 项目命名空间，同时保留 `tau` 命令别名、`TAU_HOME` 与 `.tau/` 兼容；底层包在核心子系统稳定后再统一收口迁移。

```text
应用与适配层:  tau_coding (CLI / TUI / RPC / 资源)  +  sigma_eval (规划中)
可移植核心层:  tau_agent (Loop / Harness / Events / Session)
               + sigma_kernel / sigma_orchestrator / sigma_memory (演进主轴)
模型流式层:    tau_ai (多 Provider 流式适配 / 重试 / 缓存 / FakeProvider)
```

核心边界：

- `tau_agent` 及所有 `sigma_*` 核心子系统不依赖 Textual、Rich、Typer 或本地路径硬编码。
- 前端（TUI、Print 模式、JSONL RPC）统一消费强类型事件流。
- 规划与行为规范统一通过 OpenSpec 管理，见 [AGENTS.md](AGENTS.md) 与 `openspec/`；`dev-notes/` 仅保留为上游历史架构归档。

## Install & Local Development

需要 Python 3.12+ 与 [`uv`](https://docs.astral.sh/uv/)：

```bash
uv sync --dev
uv run sigma --version
```

如需在全局终端中直接运行当前源码检出版本，可安装为可编辑工具：

```bash
uv tool install --editable --force .
```

从源码更新时执行：

```bash
git pull
uv sync --dev
# 若以全局可编辑工具安装：
uv tool install --editable --force .
```

> **Note**：SIGMA 已移除指向 PyPI `tau-ai` 的自升级机制与启动期 PyPI 联网检查。裸执行 `sigma update` 会安全拒绝退出；刷新本地模型目录请使用 `sigma update --models`。

## Quickstart

在目标项目目录下启动交互式 TUI（同时保留 `tau` 兼容别名）：

```bash
cd my-project
sigma
```

非交互一次性执行（Print 模式）或 JSONL RPC 模式：

```bash
sigma -p "summarize the architecture"
sigma --cwd /path/to/project --mode json "find the CLI entry point"
sigma --mode rpc
```

在 TUI 中通过 `/login` 与 `/model` 配置和切换模型提供商，或使用 `sigma setup` 配置自定义 OpenAI-compatible 端点，亦可通过 `sigma update --models` 强制刷新模型目录缓存。

## Paths & Legacy Compatibility

### 用户数据主目录

SIGMA 按以下显式优先级解析用户数据主目录（存放会话、凭据、配置、缓存与用户扩展）：

1. `SIGMA_HOME`（非空时最高优先）
2. `TAU_HOME`（`SIGMA_HOME` 未设置或为空时回退）
3. `~/.sigma`（默认路径）

环境变量支持 `~` 展开且必须解析为绝对路径；用户级共享目录 `~/.agents` 保持独立。

若你已有历史 `~/.tau` 数据并希望直接沿用，显式设置环境变量即可（SIGMA 不做静默自动搬运）：

```bash
export TAU_HOME="$HOME/.tau"
```

### 项目级资源与安全信任

在受信任项目中，`.sigma/` 享有最高优先级，同时兼容 `.tau/` 与 `.agents/`：

- **Skills / Prompt Templates**：`<home>` < `~/.agents` < `<cwd>/.tau` < `<cwd>/.agents` < `<cwd>/.sigma`
- **Themes**：`<home>/themes` < `<cwd>/.tau/themes` < `<cwd>/.sigma/themes`
- **`SYSTEM.md`**：`<cwd>/.sigma/SYSTEM.md` > `<cwd>/.tau/SYSTEM.md` > `<home>/SYSTEM.md`
- **`APPEND_SYSTEM.md` / `AGENTS.md`**：由泛到专累积拼接，`<cwd>/.sigma/` 位于末尾
- **Project Extensions**（需信任并显式传入 `--project-extensions`）：`<cwd>/.sigma/extensions` → `<cwd>/.tau/extensions` → `<home>/extensions`；`pyproject.toml` 清单优先读取 `[tool.sigma].extensions` 并回退 `[tool.tau].extensions`
- **Project Trust**：完整覆盖 `.sigma/`、`.tau/` 与 `.agents/` 下的受保护项目输入，无头模式默认 fail-closed

## Development Checks

所有开发验证统一通过 `uv run` 执行：

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

更多内置专题文档见 `src/tau_coding/data/docs/`，变更规划与行为契约见 `openspec/specs/` 与 [AGENTS.md](AGENTS.md)。

## License

Released under the [MIT License](LICENSE).
