# Proposal: SIGMA 用户侧身份切换与上游残留清理

> **变更类型**：`rebrand-migration` / `cleanup`

## Why

SIGMA 已基于 Tau v0.4.12 完全接管并独立演进，但当前仓库仍以 `tau-ai` / `tau` 作为唯一发行身份与默认配置目录，且保留指向 PyPI `tau-ai` 的自动更新检查、自升级命令、上游发布/文档站 CI 以及无用的营销与规划文件。如果现在不完成用户侧身份切换与上游断链清理，后续 `sigma_*` 子系统开发会在 `~/.tau` 与 `~/.sigma` 间产生数据分裂，且本地 CLI 仍会静默请求上游 PyPI 或错误提示用户升级回上游 `tau-ai`。

## What Changes

- **发行身份与 CLI 入口切换（渐进双轨）**：
  - 将 `pyproject.toml` 中的 `[project].name` 从 `tau-ai` 改为 `sigma-agent`，清理指向 `twotimespi.dev` 与 `huggingface/tau` 的 `[project.urls]`，更新 `src/tau_coding/version.py` 读取 `sigma-agent` 发行元数据。
  - 在 `[project.scripts]` 中新增 `sigma = "tau_coding.cli:app"` 作为主命令行入口，同时保留 `tau = "tau_coding.cli:app"` 兼容别名；CLI 名称、帮助文本与 `--version` 输出切换为 `sigma`。
- **用户主目录与项目资源目录双轨切换**：
  - **BREAKING**：在 `SIGMA_HOME` 与 `TAU_HOME` 均未设置时，默认用户数据目录由 `~/.tau` 切换为 `~/.sigma`。解析优先级明确为：`SIGMA_HOME` > `TAU_HOME` > `~/.sigma`。
  - 项目级资源发现新增 `.sigma/` 为最高优先级命名空间，同时保持对 `.tau/` 与 `.agents/` 的兼容读取，完整覆盖 skills、prompts、themes、`SYSTEM.md`、`APPEND_SYSTEM.md`、`AGENTS.md`、项目 extensions（含 `[tool.sigma].extensions` 与 `[tool.tau].extensions` manifest）以及 `ProtectedResourceDetector` 项目信任检测。
  - 同步更新 TUI 文件补全忽略目录、侧边栏资源来源排序与测试隔离基座（`tests/conftest.py` 同时清理 `SIGMA_HOME` 与 `TAU_HOME`）。
- **移除指向 PyPI `tau-ai` 的自更新与联网检查**：
  - **BREAKING**：移除 `sigma update` / `tau update` 的 PyPI 自升级能力，执行无 `--models` 参数的 `update` 将直接返回明确提示并退出非零状态，引导改用 `sigma update --models` 或源码方式升级；保留 `sigma update --models`（与 `tau update --models`）强制刷新模型目录的能力。
  - 删除 `src/tau_coding/updater.py` 与 `src/tau_coding/update_check.py` 中的 PyPI `tau-ai` 更新检查与缓存逻辑，CLI 启动（TUI / print / utility）不再向 `pypi.org/pypi/tau-ai/json` 发起请求；将本地内置发布说明读取逻辑（`startup_release_notes_notice`）拆分保留为独立的无网络模块 `src/tau_coding/release_notes.py`。
- **清理上游站点、发布流与遗留文件**：
  - 删除上游文档站与测试：`website/`、`tests/website/`、`landing.html`、`.github/workflows/docs.yml`，以及 `.github/workflows/ci.yml` 中的 `docs` job。
  - 删除上游 PyPI 发布工作流与维护者配置：`.github/workflows/publish.yml`、`.github/CODEOWNERS`。
  - 删除上游遗留规划与 WIP 清单：`plans/`、`TODO.md`。
  - 重写根目录 `README.md` 并同步清理 `src/tau_coding/data/docs/` 中指向 `website/content/`、`twotimespi.dev`、`tau-ai` 自更新的过期说明。

## Delta vs. 现有代码

| 处置方式 | 目标文件 / 模块 | 说明 |
| --- | --- | --- |
| **保留复用** | `src/tau_ai/`、`src/tau_agent/`、核心会话/工具/TUI/RPC 实现、`dev-notes/`、`src/tau_coding/data/release-notes/releases.json` | 不修改底层 `tau_*` Python 包名与事件协议；`dev-notes/` 按 `AGENTS.md` 保留为上游历史架构参考归档。 |
| **修改扩展** | `pyproject.toml`、`src/tau_coding/version.py`、`src/tau_coding/cli.py`、`src/tau_coding/paths.py`、`src/tau_coding/resources.py`、`src/tau_coding/context.py`、`src/tau_coding/project_trust.py`、`src/tau_coding/extensions/loader.py`、`src/tau_coding/extension_installer.py`、`src/tau_coding/tui/app.py`、`src/tau_coding/tui/autocomplete.py`、`src/tau_coding/tui/widgets.py`、`.github/workflows/ci.yml`、`README.md`、`src/tau_coding/data/docs/*.md`、`tests/conftest.py` 及相关单测 | 完成 `sigma-agent` / `sigma` 身份、双轨路径与项目资源优先级切换、安全信任覆盖，并解绑 CLI/TUI 中对 PyPI `tau-ai` 更新检查的调用。 |
| **拆分替换** | `src/tau_coding/update_check.py` → `src/tau_coding/release_notes.py` | 移除全部 PyPI `tau-ai` 检查与 `TAU_NO_UPDATE_CHECK` 逻辑，仅保留纯本地的 `startup_release_notes_notice` 能力，杜绝僵尸代码。 |
| **直接删除** | `src/tau_coding/updater.py`、`tests/test_updater.py`、`src/tau_coding/update_check.py`、`tests/test_update_check.py`（拆分为 `tests/test_release_notes.py`）、`website/`、`tests/website/`、`landing.html`、`plans/`、`TODO.md`、`.github/workflows/docs.yml`、`.github/workflows/publish.yml`、`.github/CODEOWNERS` | 彻底移除指向 `tau-ai` PyPI 的升级器、上游发布流、文档站及历史 WIP 规划文档。 |

## Capabilities

### New Capabilities

- `cli-identity`: 定义 SIGMA 发行包身份（`sigma-agent`）、`sigma` 主 CLI 入口与 `tau` 兼容别名、`--version` 行为，以及移除 PyPI `tau-ai` 自更新/联网检查后保留 `update --models` 的外部行为契约。
- `workspace-paths`: 定义 `SIGMA_HOME` > `TAU_HOME` > `~/.sigma` 用户主目录解析规则，以及项目级 `.sigma/`（优先）与 `.tau/` / `.agents/` 兼容的资源发现、优先级与 Project Trust 检测契约。

### Modified Capabilities

<!-- 无既有 openspec/specs/ 能力需修改（Delta-First 基线为空） -->

## Out of Scope（非目标）

- **不重命名底层 Python 包**：不将 `src/tau_ai`、`src/tau_agent`、`src/tau_coding` 改名为 `sigma_*`，也不改动其公开 Python API 符号名（如 `TauPaths`、`TauResourcePaths`）。
- **不改动核心循环与协议**：不修改 `tau_agent` 循环、事件协议、JSONL 会话持久化格式、Compaction 逻辑或 RPC 协议。
- **不新建业务子系统**：不引入 `sigma_kernel`、`sigma_orchestrator`、`sigma_memory` 或 `sigma_eval`。
- **不自动迁移已有 `~/.tau` 数据目录**：不做静默复制/移动旧目录文件；老用户可通过显式设置 `TAU_HOME=~/.tau` 继续沿用历史数据。
- **不全面替换所有内部文案与环境变量**：不重命名 `TAU_OFFLINE`、`TAU_OAUTH_CALLBACK_HOST`、`TAU_TERMINAL_TITLE` 或 TUI 主题名（`tau-dark` / `tau-light`）、侧边栏视觉细节，也不清理 `dev-notes/` 归档内容与仓库根目录 `.tau/extensions/ask_user_question.py` 示例。
- **不新增 SIGMA 自有 PyPI 发布流或新远程自更新渠道**。

## Impact

- **代码与打包**：影响 `pyproject.toml`、`uv.lock`（元信息同步）与 `src/tau_coding/` 应用层模块；`src/tau_ai/` 与 `src/tau_agent/` 零改动。
- **CI 与仓库结构**：GitHub Actions CI 仅保留 Python 验证任务（`pytest`、`ruff`、`mypy`），移除 Node/Astro 构建与上游发布/部署流水线。
- **用户兼容**：未设置环境变量的交互用户默认读写 `~/.sigma`；显式设置 `TAU_HOME` 或使用 `tau` 命令名的既有脚本继续可用；依赖 `tau update` 自升级的脚本会收到清晰的非零退出提示。
