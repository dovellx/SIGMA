# Tasks: 01-sigma-identity-cleanup

## 1. 用户主目录与测试隔离基座

- [x] 1.1 更新 `tests/conftest.py` 中的 `isolate_home()`，在清理 `TAU_HOME` 的同时清理 `SIGMA_HOME` 环境变量，确保所有测试与宿主环境隔离
- [x] 1.2 更新 `src/tau_coding/paths.py`，实现 `SIGMA_HOME` > `TAU_HOME` > `~/.sigma` 解析顺序及对应环境变量错误提示，并新增 `project_sigma_dir(cwd)`、`project_extensions_dir(cwd)` 及指向 `.sigma/` 的项目资源目录方法（保留 `project_tau_dir(cwd)` 兼容方法）
- [x] 1.3 更新并扩展 `tests/test_paths.py`，覆盖默认 `~/.sigma`、`SIGMA_HOME` 优先、`TAU_HOME` 回退、`~` 展开与非法相对路径校验，运行 `uv run pytest tests/test_paths.py`

## 2. 项目资源发现、扩展清单与 Project Trust 安全同步

- [x] 2.1 更新 `src/tau_coding/resources.py` 与 `src/tau_coding/context.py`，在 skills、prompts、themes、`SYSTEM.md`、`APPEND_SYSTEM.md` 与 `AGENTS.md` 发现链路中接入 `.sigma/` 并确立其最高优先级（同时兼容 `.tau/` 与 `.agents/`）
- [x] 2.2 更新 `src/tau_coding/extensions/loader.py` 与 `src/tau_coding/extension_installer.py`，支持 `<cwd>/.sigma/extensions` 优先于 `<cwd>/.tau/extensions`，并支持目录扩展 `pyproject.toml` 中 `[tool.sigma].extensions` 优先且回退 `[tool.tau].extensions`
- [x] 2.3 更新 `src/tau_coding/project_trust.py` 中的 `ProtectedResourceDetector`，补齐 `.sigma/` 下全部 6 类受保护资源（skills、prompts、themes、system-prompts、context、extensions）的扫描覆盖
- [x] 2.4 更新并补充相关单测，验证 `.sigma/` 覆盖优先级、`.tau/` 兼容与仅含 `.sigma/` 仓库的 Project Trust 门禁，运行 `uv run pytest tests/test_resources.py tests/test_context.py tests/test_skills.py tests/test_prompt_templates.py tests/test_tui_themes.py tests/test_extensions.py tests/test_extension_installer.py tests/test_project_trust.py`

## 3. TUI 目录忽略与侧边栏来源适配

- [x] 3.1 更新 `src/tau_coding/tui/autocomplete.py` 将 `.sigma` 加入 `IGNORED_FILE_COMPLETION_DIRS`，并更新 `src/tau_coding/tui/widgets.py` 中侧边栏资源来源排序逻辑支持 `~/.sigma` 与 `./.sigma`
- [x] 3.2 更新并补充 `tests/test_tui_autocomplete.py` 验证 `.sigma/` 与 `.tau/` 均被文件补全跳过，运行 `uv run pytest tests/test_tui_autocomplete.py`

## 4. 移除 PyPI `tau-ai` 自更新与离线发布说明拆解

- [x] 4.1 新建 `src/tau_coding/release_notes.py` 承接纯本地 `startup_release_notes_notice` 逻辑（标题切换为 `SIGMA updated to <version>`），删除 `src/tau_coding/updater.py`、`src/tau_coding/update_check.py`、`tests/test_updater.py` 与 `tests/test_update_check.py`
- [x] 4.2 更新 `src/tau_coding/cli.py` 与 `src/tau_coding/tui/app.py` / `state.py` / `widgets.py`，移除所有 PyPI `tau-ai` 启动联网检查、后台 `update-check` worker 与 `highlight="update"` 死代码；保留 `update --models` 强制刷新模型目录，将无 `--models` 的 `update` 改为 fail-closed 错误提示并以退出码 1 退出
- [x] 4.3 新增 `tests/test_release_notes.py` 并更新 `tests/test_cli.py`、`tests/test_cli_terminal.py`、`tests/test_rpc.py`、`tests/test_tui_app.py`，运行定向单测 `uv run pytest tests/test_release_notes.py tests/test_cli.py tests/test_cli_terminal.py tests/test_rpc.py tests/test_tui_app.py`

## 5. 切换 `sigma-agent` 发行身份与 `sigma` CLI 入口

- [x] 5.1 更新 `pyproject.toml`（`name = "sigma-agent"`、更新描述、移除上游 `[project.urls]`、在 `[project.scripts]` 中新增 `sigma = "tau_coding.cli:app"` 并保留 `tau = "tau_coding.cli:app"`）、`src/tau_coding/version.py`（`_DISTRIBUTION_NAME = "sigma-agent"`）以及 `src/tau_coding/cli.py`（Typer `name="sigma"`、帮助 epilog、`--version` 输出 `sigma <version>`、`SIGMA_HOME` / `TAU_HOME` 参数校验提示）
- [x] 5.2 运行 `uv lock` 与 `uv sync --dev` 同步锁文件与本地安装元数据，更新 `tests/test_package_metadata.py` 校验 `sigma-agent` 包名与 `sigma` / `tau` 双入口，并运行 `uv run pytest tests/test_package_metadata.py tests/test_cli.py`

## 6. 清理上游站点、发布流与遗留文档

- [x] 6.1 删除 `website/`、`tests/website/`、`landing.html`、`plans/`、`TODO.md`、`.github/workflows/docs.yml`、`.github/workflows/publish.yml` 与 `.github/CODEOWNERS`（确认保留 `dev-notes/` 历史参考归档）
- [x] 6.2 更新 `.github/workflows/ci.yml` 移除 `docs` job，重写根目录 `README.md` 为 SIGMA 项目说明，并更新 `src/tau_coding/data/docs/*.md` 中失效的 `website/content/`、`twotimespi.dev`、`tau update` 与路径说明
- [x] 6.3 通过 `git grep` 确认 `src/`、`.github/`、`pyproject.toml` 与 `README.md` 不再残留指向 `pypi.org/pypi/tau-ai`、`twotimespi.dev`、`update_tau` 或 `website/` 的有效引用，并运行 `uv run pytest tests/test_package_metadata.py`

## 7. 全量验证与严格规范检查

- [x] 7.1 执行全量代码与测试验证：`uv run pytest`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run mypy`
- [x] 7.2 验证双轨 CLI 入口（`uv run sigma --version`、`uv run tau --version`、`uv run sigma --help`）并执行 `openspec validate 01-sigma-identity-cleanup --strict`

## Workflow follow-up

- 所有实现与验证门禁通过并经审阅后，使用 `openspec-archive-change` 归档 `01-sigma-identity-cleanup`，将 `cli-identity` 与 `workspace-paths` 合入 `openspec/specs/`。
