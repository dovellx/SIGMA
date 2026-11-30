# Spec Delta: workspace-paths

## Purpose

定义 SIGMA 的用户级配置主目录解析优先级（`SIGMA_HOME` > `TAU_HOME` > `~/.sigma`）以及项目级 `.sigma/` 优先、兼容 `.tau/` 与 `.agents/` 的资源发现、覆盖优先级和 Project Trust 安全检测契约。

## ADDED Requirements

### Requirement: User data home resolution with dual-track fallback
系统 MUST 按 `SIGMA_HOME` > `TAU_HOME` > `~/.sigma` 的顺序解析用户级数据主目录：当 `SIGMA_HOME` 设置且非空时使用 `SIGMA_HOME`；仅当 `SIGMA_HOME` 未设置或为空字符串且 `TAU_HOME` 非空时回退至 `TAU_HOME`；两者均未设置或为空时默认使用 `~/.sigma`。环境变量支持 `~` 展开且展开后 MUST 为绝对路径，非法路径 MUST 报错并指明对应环境变量名；用户级共享目录 `~/.agents` MUST 保持独立而不随主目录变量变化。

#### Scenario: Default home resolves to ~/.sigma when env vars are unset
- **WHEN** `SIGMA_HOME` 与 `TAU_HOME` 均未设置或为空字符串
- **THEN** 用户数据主目录解析为 `Path.home() / ".sigma"`，会话、凭据、配置、缓存与用户扩展均落在该目录下

#### Scenario: SIGMA_HOME takes precedence over TAU_HOME
- **WHEN** 同时设置非空的 `SIGMA_HOME` 与 `TAU_HOME`
- **THEN** 系统使用 `SIGMA_HOME` 展开后的绝对路径作为用户主目录，忽略 `TAU_HOME`

#### Scenario: TAU_HOME serves as fallback when SIGMA_HOME is absent
- **WHEN** `SIGMA_HOME` 未设置或为空字符串，且 `TAU_HOME` 设置为合法绝对路径（含 `~` 前缀）
- **THEN** 系统回退使用 `TAU_HOME` 展开后的路径作为用户主目录，而 `~/.agents` 仍指向用户主目录下的 `.agents`

#### Scenario: Relative or unexpandable home env var fails with explicit hint
- **WHEN** `SIGMA_HOME`（或回退生效时的 `TAU_HOME`）设置为相对路径（如 `.sigma-dev`）
- **THEN** 路径解析抛出错误且 CLI 以参数错误退出，错误信息明确包含触发校验失败的环境变量名

### Requirement: Project-local skills, prompts, and themes precedence
在项目资源启用时，资源发现 MUST 将 `.sigma/` 作为最高优先级的项目命名空间并兼容 `.tau/` 与 `.agents/`：skills 与 prompt templates MUST 按 `<home>` < `~/.agents` < `<cwd>/.tau` < `<cwd>/.agents` < `<cwd>/.sigma` 的递增优先级加载；自定义 themes MUST 按 `<home>/themes` < `<cwd>/.tau/themes` < `<cwd>/.sigma/themes` 的递增优先级加载。同名冲突 MUST 采用高优先级资源并产生非致命诊断记录。

#### Scenario: Project .sigma skills and prompts override .tau and .agents
- **WHEN** 同一项目在 `.sigma/skills/demo/SKILL.md`、`.tau/skills/demo/SKILL.md` 与 `.agents/skills/demo/SKILL.md` 均定义了名为 `demo` 的 skill
- **THEN** 加载结果选中 `.sigma/skills/demo/SKILL.md`，并记录覆盖低优先级资源的诊断信息；prompt templates 遵循相同覆盖语义

#### Scenario: Project .sigma themes override .tau and user themes
- **WHEN** 项目 `.sigma/themes/`、`.tau/themes/` 与用户 `<home>/themes/` 存在同名自定义主题
- **THEN** 加载结果采用 `.sigma/themes/` 中的定义，并对被遮蔽的低优先级主题记录碰撞诊断

#### Scenario: Legacy .tau project resources continue loading when .sigma is absent
- **WHEN** 项目仅存在 `.tau/skills/`、`.tau/prompts/` 或 `.tau/themes/` 而不存在 `.sigma/`
- **THEN** 系统继续正常发现并加载 `.tau/` 中的对应资源

### Requirement: Project-local system prompt and AGENTS.md context precedence
在项目资源启用时，`SYSTEM.md` 替换式系统提示 MUST 按 `<cwd>/.sigma/SYSTEM.md` > `<cwd>/.tau/SYSTEM.md` > `<home>/SYSTEM.md` 选择首个存在文件并对其余文件发出遮蔽诊断；`APPEND_SYSTEM.md` MUST 按 `<home>/APPEND_SYSTEM.md` → `<cwd>/.tau/APPEND_SYSTEM.md` → `<cwd>/.sigma/APPEND_SYSTEM.md` 顺序累积拼接（按解析路径去重）；`AGENTS.md` 上下文发现 MUST 将 `<cwd>/.sigma/AGENTS.md` 追加在祖先 `AGENTS.md`、`<cwd>/.tau/AGENTS.md` 与 `<cwd>/.agents/AGENTS.md` 之后（按解析路径去重）。

#### Scenario: .sigma SYSTEM.md shadows .tau and user SYSTEM.md
- **WHEN** 项目同时存在 `.sigma/SYSTEM.md`、`.tau/SYSTEM.md` 与用户 `<home>/SYSTEM.md`
- **THEN** 系统选用 `.sigma/SYSTEM.md` 作为替换式系统提示，并为 `.tau/SYSTEM.md` 与 `<home>/SYSTEM.md` 输出 shadowing 警告诊断

#### Scenario: APPEND_SYSTEM.md and AGENTS.md accumulate with .sigma most specific
- **WHEN** 用户目录、`.tau/` 与 `.sigma/` 同时包含 `APPEND_SYSTEM.md` 或 `AGENTS.md`
- **THEN** 系统按由泛到专顺序全部加载，且 `.sigma/` 中的内容位于末尾以获得最高语义覆盖权

### Requirement: Project-local extension discovery and manifest compatibility
当启用项目扩展（`--project-extensions`）且项目已获信任时，扩展发现 MUST 按 `<cwd>/.sigma/extensions` → `<cwd>/.tau/extensions` → `<home>/extensions` 的顺序扫描，遵循先加载优先（first-loaded wins）原则处理同名冲突。目录包扩展的 `pyproject.toml` 清单 MUST 优先读取 `[tool.sigma].extensions`，缺失时回退读取 `[tool.tau].extensions`。

#### Scenario: .sigma/extensions shadows same-named extension in .tau and user home
- **WHEN** `.sigma/extensions/demo.py`、`.tau/extensions/demo.py` 与 `<home>/extensions/demo.py` 同时存在且启用项目扩展
- **THEN** 仅加载 `.sigma/extensions/demo.py`，其余同名扩展作为重复项被忽略并记录诊断

#### Scenario: Extension manifest supports both [tool.sigma] and [tool.tau]
- **WHEN** 目录包扩展在 `pyproject.toml` 中声明 `[tool.sigma].extensions = ["src/ext/extension.py"]` 或仅声明 `[tool.tau].extensions = ["src/ext/extension.py"]`
- **THEN** 扩展发现器与 `sigma install` 验证流程均能正确识别入口；若两者同时声明，优先采用 `[tool.sigma].extensions`

### Requirement: Project trust detection covers .sigma inputs
项目输入信任检测器（Project Trust）MUST 扫描 `.sigma/` 下的全部受保护资源类别（`skills`、`prompts`、`themes`、`SYSTEM.md` / `APPEND_SYSTEM.md`、`AGENTS.md`、`extensions`），其门禁行为与 `.tau/` 及 `.agents/` 完全一致，不得允许未信任仓库通过 `.sigma/` 绕过信任校验。

#### Scenario: Untrusted repository with only .sigma resources triggers trust gate
- **WHEN** 某仓库不含 `.tau/` 或 `.agents/`，仅在 `.sigma/` 下放置了 `skills`、`prompts`、`themes`、`SYSTEM.md`、`AGENTS.md` 或 `extensions` 任一受保护文件
- **THEN** 信任检测器报告对应的受保护资源类别与计数，交互模式要求用户确认，无头模式在未显式 `--approve` 且默认策略为 `ask` 时拒绝加载这些项目资源（fail-closed）

### Requirement: File autocomplete excludes .sigma directory
TUI 的 `@file` 文件路径补全 MUST 将 `.sigma` 列为忽略目录（与 `.tau` 一致），避免内部配置或状态文件污染代码文件补全列表。

#### Scenario: File completion skips entries under .sigma and .tau
- **WHEN** 工作区包含 `.sigma/config.json`、`.tau/notes.md` 与 `src/main.py`，且用户在 TUI 触发文件补全
- **THEN** 补全候选包含 `src/main.py`，不包含 `.sigma/` 或 `.tau/` 下的任何文件
