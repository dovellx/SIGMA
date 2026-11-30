# Design: SIGMA 用户侧身份切换与上游残留清理

## Context

本变更的背景、动机与范围边界见 [proposal.md](proposal.md)，外部可观测行为契约见 [specs/cli-identity/spec.md](specs/cli-identity/spec.md) 与 [specs/workspace-paths/spec.md](specs/workspace-paths/spec.md)。

当前代码库（基于 Tau v0.4.12）已具备清晰的三层分离：`tau_ai`（模型流式层）、`tau_agent`（可移植核心层）、`tau_coding`（CLI/TUI/资源/路径应用层）。所有 CLI 入口、用户目录解析、项目资源发现、Project Trust 与 PyPI 更新逻辑均位于 `tau_coding` 及仓库根配置中。本设计遵循渐进双轨（Strangler）策略，在不改底层 `tau_*` 包名、不破坏核心层纯净度的前提下完成用户侧 SIGMA 身份切换与上游残留清理。

## Goals / Non-Goals

**Goals:**
- 在 `tau_coding` 应用层与打包元数据中完成 `sigma-agent` / `sigma` 主身份切换，同时向后兼容 `tau` CLI 别名、`TAU_HOME` 环境变量与 `.tau/` 项目资源。
- 保证 `.sigma/` 在所有项目资源类别中均享有最高优先级，并与 `ProtectedResourceDetector` 的 Project Trust 安全门禁严格同步，不引入安全旁路。
- 彻底移除指向 PyPI `tau-ai` 的联网更新检查、自升级实现以及上游文档站/发布流水线，消除僵尸代码与冗余 CI 任务。
- 保证测试基座（`tests/conftest.py`）同时隔离 `SIGMA_HOME` 与 `TAU_HOME`，所有新增和更新测试均离线、确定性通过且满足 `mypy --strict`。

**Non-Goals:**
- 不调整 `src/tau_ai`、`src/tau_agent` 源码及公开包名，不提前创建空的 `src/sigma_*` 占位包。
- 不修改事件协议、JSONL 会话树格式、Compaction 策略或 RPC 协议消息结构。
- 不实现自动迁移 `~/.tau` 到 `~/.sigma` 的文件搬运脚本，不设计新的远程自更新渠道。

## 分层落点分析

| 架构分层 | 涉及路径 | 改动性质 | 内核纯净度核验 |
| --- | --- | --- | --- |
| 模型流式层（`tau_ai`） | 无改动 | 保留复用 | 无 UI/CLI/路径依赖新增 |
| 可移植核心层（`tau_agent`） | 无改动 | 保留复用 | 无 Textual/Rich/Typer/路径硬编码 |
| SIGMA 扩展核心层（`sigma_*`） | 本次不新建 | N/A | 保持红线不变 |
| 应用与适配层（`tau_coding`） | `version.py`、`paths.py`、`resources.py`、`context.py`、`project_trust.py`、`extensions/loader.py`、`extension_installer.py`、`cli.py`、`release_notes.py`（新）、`tui/app.py`、`tui/state.py`、`tui/widgets.py`、`tui/autocomplete.py`、`data/docs/*.md`；删除 `updater.py`、`update_check.py` | 修改 / 拆分 / 清理 | 所有路径、CLI、TUI 与发行元数据均严格收敛在 `tau_coding` 应用层 |
| 仓库根与 CI/CD | `pyproject.toml`、`uv.lock`、`README.md`、`.github/workflows/ci.yml`；删除 `website/`、`tests/website/`、`landing.html`、`plans/`、`TODO.md`、`.github/workflows/docs.yml`、`.github/workflows/publish.yml`、`.github/CODEOWNERS` | 配置切换 / 清理 | CI 仅保留 Python 验证（`pytest`、`ruff`、`mypy`） |

## Decisions

### Decision 1: 用户主目录解析采用显式双轨回退（`SIGMA_HOME` > `TAU_HOME` > `~/.sigma`）

- **方案**：在 `src/tau_coding/paths.py` 中新增 `_default_sigma_home()`（保留 `TauPaths` 类名与字段结构不变）：
  1. 读取 `environ.get("SIGMA_HOME")`，若非 `None` 且非空字符串，则做 `Path(value).expanduser()` 与 `is_absolute()` 校验，失败时抛出带 `SIGMA_HOME` 名称的 `ValueError`。
  2. 否则读取 `environ.get("TAU_HOME")`，若非 `None` 且非空字符串，则做同等校验，失败时抛出带 `TAU_HOME` 名称的 `ValueError`。
  3. 若均未设置或为空，返回 `Path.home() / ".sigma"`。
  4. `cli.py` 捕获 `TauPaths()` 的 `ValueError` 时，从错误消息或环境变量判断 `param_hint`（`SIGMA_HOME` 或 `TAU_HOME`），避免误导用户。
- **备选方案与取舍**：
  - *备选*：未设环境变量时若 `~/.sigma` 不存在且 `~/.tau` 存在，则静默回退 `~/.tau`。
  - *否决原因*：隐式探测文件系统状态会导致不同机器行为不一致，且一旦某工具创建了 `~/.sigma` 就会发生静默切换造成数据割裂。显式环境变量回退（老用户设置 `TAU_HOME=~/.tau`）更可预测、易测试。

### Decision 2: 项目资源命名空间优先级统一确立为 `.sigma/` 最高并保留 `.tau/` / `.agents/` 兼容

- **方案**：
  - 在 `TauPaths` 中新增 `project_sigma_dir(cwd) -> cwd / ".sigma"` 与 `project_extensions_dir(cwd) -> cwd / ".sigma" / "extensions"`；保留 `project_tau_dir(cwd) -> cwd / ".tau"` 与 `project_agents_dir(cwd) -> cwd / ".agents"`；将 `project_skills_dir(cwd)`、`project_prompts_dir(cwd)`、`project_themes_dir(cwd)` 切换为指向 `project_sigma_dir(cwd)` 下的对应子目录，并补充 `project_tau_skills_dir(cwd)` 等辅助或直接在 `TauResourcePaths` 中组合 `project_tau_dir(cwd)`。
  - 各资源类型的精确顺序如下：
    - **Skills / Prompts（递增覆盖，后者胜出）**：`<home>` < `~/.agents` < `<cwd>/.tau` < `<cwd>/.agents` < `<cwd>/.sigma`。保留原有 `.agents` > `.tau` 顺序，同时 `.sigma` 压制所有其他来源。
    - **Themes（递增覆盖，`load_custom_tui_themes` 逆序遍历）**：`<home>/themes` < `<cwd>/.tau/themes` < `<cwd>/.sigma/themes`。
    - **`SYSTEM.md`（首次命中优先）**：`<cwd>/.sigma/SYSTEM.md` → `<cwd>/.tau/SYSTEM.md` → `<home>/SYSTEM.md`。
    - **`APPEND_SYSTEM.md`（累积由泛到专，按 resolve 路径去重）**：`<home>/APPEND_SYSTEM.md` → `<cwd>/.tau/APPEND_SYSTEM.md` → `<cwd>/.sigma/APPEND_SYSTEM.md`。
    - **`AGENTS.md`（累积由泛到专，按 resolve 路径去重）**：`<home>/AGENTS.md` → `~/.agents/AGENTS.md` → 祖先链 `AGENTS.md` → `<cwd>/.tau/AGENTS.md` → `<cwd>/.agents/AGENTS.md` → `<cwd>/.sigma/AGENTS.md`。
    - **Project Extensions（首次加载优先）**：`<cwd>/.sigma/extensions` → `<cwd>/.tau/extensions` → `<home>/extensions`。
    - **Extension Manifest（`pyproject.toml`）**：在 `extensions/loader.py` 的 `_manifest_entries()` 中优先读取 `tool.sigma.extensions`，若为 `None` 再回退读取 `tool.tau.extensions`；`extension_installer.py` 的校验错误提示同时列出 `[tool.sigma].extensions` / `[tool.tau].extensions`。
  - **TUI 侧边栏与补全同步**：
    - `tui/autocomplete.py`：`IGNORED_FILE_COMPLETION_DIRS` 增加 `".sigma"`（保留 `".tau"`）。
    - `tui/widgets.py`：`_resource_origin_sort_key` 与 `_grouped_resource_names` 同步支持 `~/.sigma/...`、`~/.tau/...`、`./.tau/...`、`./.agents/...`、`./.sigma/...` 的稳定排序。
- **安全同步（Project Trust）**：
  - `project_trust.py` 中 `ProtectedResourceDetector.detect()` 与 `_context()` 必须覆盖 `.sigma/` 下所有 6 类受保护资源（skills、prompts、themes、system-prompts、context、extensions），保证信任检测与实际加载路径 1:1 对齐。

### Decision 3: 发行包名切换为 `sigma-agent`，`sigma` 与 `tau` 双入口并存

- **方案**：
  - `pyproject.toml`：`[project].name = "sigma-agent"`，移除上游 `[project.urls]`；`[project.scripts]` 同时声明 `sigma = "tau_coding.cli:app"` 与 `tau = "tau_coding.cli:app"`；`[tool.hatch.build.targets.wheel]` 与 `[tool.mypy]` 保持 `tau_ai`、`tau_agent`、`tau_coding` 不变；运行 `uv lock` 同步锁文件中的根包元信息。
  - `src/tau_coding/version.py`：`_DISTRIBUTION_NAME = "sigma-agent"`。
  - `src/tau_coding/cli.py`：`app = typer.Typer(name="sigma", ...)`，`--version` 输出 `sigma {current_version}`，CLI epilog 与错误用法提示更新为 `sigma`（移除裸 `update` 的自升级说明，列出 `sigma update --models`）。
- **备选方案与取舍**：
  - *备选*：按 `sys.argv[0]` 动态决定 `--version` 输出 `sigma` 或 `tau`。
  - *否决原因*：同一套发行品应有单一清晰的产品身份；保留 `tau` 作为命令行别名已满足脚本调用兼容，固定输出 `sigma <version>` 避免诊断与工单中身份分裂。

### Decision 4: 拆解 `update_check.py`、删除 `updater.py` 及所有 PyPI `tau-ai` 联网路径

- **方案**：
  - 直接删除 `src/tau_coding/updater.py` 与 `tests/test_updater.py`。
  - 从 `src/tau_coding/update_check.py` 中提取纯本地的发布说明逻辑（`ReleaseNoteSection`、`ReleaseNotesEntry`、`ReleaseNotesNotice`、`startup_release_notes_notice`、`load_release_notes`、`release_notes_between`、`default_release_notes_state_path`、`RELEASE_NOTES_PATH`）到新模块 `src/tau_coding/release_notes.py`，将展示标题更新为 `SIGMA updated to {self.current_version}`，随后删除 `src/tau_coding/update_check.py` 与旧 PyPI 测试（将本地发布说明测试迁入 `tests/test_release_notes.py`）。
  - 在 `src/tau_coding/cli.py` 中：
    - 移除 `_startup_update_notice`、`_cached_startup_update_notice`、`_deferred_startup_update_notice` 及 TUI/print 启动时的 PyPI 检查调用。
    - `update_command()` 改为确定性 fail-closed：输出指向 `sigma update --models` 与源码重装方式的错误提示到 stderr 并 `raise typer.Exit(1)`（保留 `update_command` 函数名与 `update --models` -> `update_models_command()` 分支）。
  - 在 `src/tau_coding/tui/app.py`、`state.py`、`widgets.py` 中清理已无调用方的 `startup_update_notice`、`deferred_update_notice`、`deferred_startup_update_notice`、`_show_deferred_update_notice` 及 `highlight="update"` 死代码，仅保留通用的 `startup_alerts`（`highlight="alert"`）与 `startup_notices`（用于离线发布说明等常规启动提示）。
- **备选方案与取舍**：
  - *备选*：保留 `update_check.py` 仅注释或把 `UPDATE_CHECK_ENV_DISABLE` 默认关掉。
  - *否决原因*：会遗留大量指向 `pypi.org/pypi/tau-ai/json` 与 Windows PowerShell 自升级脚本的僵尸代码，违背清理原则并增加维护负担。

### Decision 5: 上游站点、发布流水线与历史 WIP 文件清理

- **方案**：
  - 删除 `website/`、`tests/website/`、`landing.html`、`plans/`、`TODO.md`、`.github/workflows/docs.yml`、`.github/workflows/publish.yml`、`.github/CODEOWNERS`。
  - 编辑 `.github/workflows/ci.yml`，移除依赖 `website/` 的 `docs` job，保留完整的 `python` job（`uv sync --dev --locked`、`pytest`、`ruff check`、`ruff format --check`、`mypy`）。
  - 重写 `README.md` 为 SIGMA 项目说明（安装开发方式、快速开始、架构分层、OpenSpec 规范入口），移除所有 `twotimespi.dev`、`huggingface/tau`、`tau-ai` PyPI 与 Discord 链接。
  - 清理 `src/tau_coding/data/docs/` 随包参考文档中指向 `website/content/` 与 `tau update` 自升级的失效引用，并同步说明 `SIGMA_HOME` / `~/.sigma` / `.sigma/` 与 `TAU_HOME` / `.tau/` 兼容规则。
  - 保留 `dev-notes/` 原样不动，遵守 `AGENTS.md` 对历史架构参考归档的约定。

## 兼容性评估

- **事件流（`tau_agent.events`）**：无任何事件类型、字段或发射顺序变更。
- **JSONL 会话回放**：会话文件格式与 Schema 零改动；若老用户通过 `TAU_HOME=~/.tau` 启动，既有 `~/.tau/sessions/` 可直接回放与恢复。
- **Compaction**：无改动。
- **TUI 交互**：
  - 启动路径移除后台 PyPI `update-check` worker，不再产生额外后台 HTTP 请求或 `update-check.json` 缓存写入；
  - `startup_notices` 与 `startup_alerts` 渲染链路完整保留，本地发布说明提示继续正常展示；
  - 侧边栏资源来源分组新增对 `~/.sigma` 与 `./.sigma` 的排序支持，文件补全自动忽略 `.sigma/`。
- **RPC 模式（`--mode rpc`）**：JSONL RPC 协议命令与事件格式零改动；`sigma --mode rpc` 与 `tau --mode rpc` 行为完全一致。

## 异步边界与决策点影响说明

- **异步边界与取消传播**：本变更不涉及子 Agent、并行工具调度或 TUI 审批冒泡，不引入新的异步任务或并发原语；移除 TUI 挂载阶段启动的 `group="update-check"` 后台 worker 反而简化了 TUI 启动期异步生命周期。
- **Judgment Kernel 决策点**：本变更不引入新的自动化决策点，不涉及 `active / shadow / off` 三态或 `JudgmentLedger` 写入（N/A）。

## 确定性测试方案与死代码清理计划

### 确定性测试方案（无外网 + `mypy --strict`）
1. **测试隔离增强**：更新 `tests/conftest.py` 中的 `isolate_home()`，同步 `monkeypatch.delenv("SIGMA_HOME", raising=False)` 与 `TAU_HOME`，杜绝宿主环境污染。
2. **路径与资源测试（`tests/test_paths.py`、`tests/test_resources.py`、`tests/test_context.py`、`tests/test_skills.py`、`tests/test_prompt_templates.py`、`tests/test_tui_themes.py`、`tests/test_extensions.py`、`tests/test_extension_installer.py`、`tests/test_project_trust.py`、`tests/test_tui_autocomplete.py`）**：
   - 使用 `tmp_path` 与 `monkeypatch` 确定性覆盖：`SIGMA_HOME` > `TAU_HOME` > `~/.sigma` 解析与非法相对路径报错；`.sigma/` 覆盖 `.tau/` / `.agents/` / 用户目录的全品类优先级测试；`[tool.sigma].extensions` 与 `[tool.tau].extensions` manifest 解析；`ProtectedResourceDetector` 对仅含 `.sigma/` 项目的拦截与无头 fail-closed 断言；`@file` 补全跳过 `.sigma/`。
3. **CLI、发行元数据与离线发布说明测试（`tests/test_cli.py`、`tests/test_cli_terminal.py`、`tests/test_rpc.py`、`tests/test_package_metadata.py`、`tests/test_release_notes.py`、`tests/test_tui_app.py`）**：
   - 使用 `CliRunner` 与 stub/fake 依赖验证：`--version` 输出 `sigma <version>`；裸 `update` 返回退出码 1 且不调用任何外部命令；`update --models` 保持强制刷新行为；构建 wheel 验证包名 `sigma-agent`、同时存在 `sigma` 与 `tau` entry points 且内置 `releases.json` 与 `data/docs/` 完整打包；`tests/test_release_notes.py` 纯离线验证版本变更提示。
4. **全量验证门禁**：执行 `uv run pytest`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run mypy` 与 `openspec validate 01-sigma-identity-cleanup --strict`。

### 死代码清理计划
- 删除文件：`src/tau_coding/updater.py`、`src/tau_coding/update_check.py`、`tests/test_updater.py`、`tests/test_update_check.py`、`website/`、`tests/website/`、`landing.html`、`plans/`、`TODO.md`、`.github/workflows/docs.yml`、`.github/workflows/publish.yml`、`.github/CODEOWNERS`。
- 删除符号：`cli.py` 中的 `_startup_update_notice` / `_cached_startup_update_notice` / `_deferred_startup_update_notice`；`tui/app.py` 中的 `startup_update_notice` / `deferred_update_notice` / `deferred_startup_update_notice` / `_show_deferred_update_notice`；`tui/state.py` 与 `tui/widgets.py` 中仅服务于 PyPI 更新横幅的 `"update"` highlight 分支。
- 清理完成后以 `git grep` 复核仓库核心代码与 CI 中不再残留指向 `pypi.org/pypi/tau-ai`、`twotimespi.dev`、`update_tau` 或 `website/` 的引用。

## Risks / Trade-offs

- **[既有测试硬编码 `.tau` 路径或 `tau <version>` 断言]** → 实施时按模块逐步更新断言并新增 `.sigma` / `TAU_HOME` 双轨回归测试，最后以全量 `uv run pytest` 验证零回归。
- **[更改 `pyproject.toml` 中 `[project].name` 后本地可编辑环境元数据过期]** → 任务中显式要求执行 `uv lock` 与 `uv sync --dev`，并通过 `tests/test_package_metadata.py`（含 `uv build --wheel` 校验）验证元数据一致性。
- **[已有本机 `~/.tau` 数据的老用户默认切换到 `~/.sigma` 后看不到旧会话/凭据]** → 在 `README.md` 与迁移说明中明确告知可通过 `export TAU_HOME="$HOME/.tau"` 沿用旧数据目录，不做危险的自动目录复制。
- **[项目信任检测遗漏某个 `.sigma/` 子目录导致安全旁路]** → 将 `ProtectedResourceDetector` 覆盖所有 6 类 `.sigma/` 资源列为独立实现与单测验收任务，并与 `resources.py` / `context.py` / `extensions/loader.py` 逐项交叉核对。

## Migration Plan

1. 按 `tasks.md` 顺序小步增量实现：路径与项目信任 → 扩展清单与 TUI 适配 → 更新器拆解与 CLI/发行身份切换 → 上游文件与文档清理 → `uv lock` / `uv sync --dev` 同步与全量门禁验证。
2. 对正在使用旧 `~/.tau` 目录的本地用户：可直接设置 `TAU_HOME="$HOME/.tau"` 继续沿用，或按需手动拷贝 `credentials.json`、`providers.json`、`sessions/` 至 `~/.sigma/`。
3. 回滚策略：本变更为纯源码与配置变更，不修改磁盘上既有 JSONL 会话或凭据格式；如需回退，直接 `git revert` 并重新 `uv sync --dev` 即可无损恢复。
