# Spec Delta: cli-identity

## Purpose

定义 SIGMA 的发行包身份、双轨命令行入口（`sigma` 主命令与 `tau` 兼容别名）、版本输出契约，以及移除上游 PyPI `tau-ai` 自更新与联网检查后的更新子命令行为边界。

## ADDED Requirements

### Requirement: Dual-track CLI entry points
系统 MUST 提供 `sigma` 作为主命令行入口，并保留 `tau` 作为指向同一命令行应用的兼容别名；两者 MUST 暴露一致的参数解析、帮助信息与退出码语义，且帮助信息以 `sigma` 作为主命令标识。

#### Scenario: Primary sigma command displays SIGMA CLI help
- **WHEN** 用户执行 `sigma --help`
- **THEN** 命令以退出码 0 返回帮助信息，且命令示例与说明以 `sigma` 为主名称且不再列出上游自升级命令

#### Scenario: Legacy tau alias remains executable
- **WHEN** 用户或既有脚本执行 `tau --help` 或任意有效子命令（如 `tau sessions`）
- **THEN** 命令路由到与 `sigma` 相同的命令行入口并产生等价行为

### Requirement: SIGMA distribution package identity and version output
发行包元数据 MUST 将项目发行名声明为 `sigma-agent` 并移除指向 `twotimespi.dev` 与 `huggingface/tau` 的上游项目链接；执行 `sigma --version` 或 `sigma -v`（及 `tau --version`）时 MUST 输出 `sigma <version>` 格式的已安装版本号，并在包元数据不可用时回退输出 `sigma 0+unknown`。

#### Scenario: Version flag reports installed sigma-agent version
- **WHEN** 用户执行 `sigma --version` 或 `sigma -v`
- **THEN** stdout 输出 `sigma <version>` 并以退出码 0 结束，期间不触发任何外部网络请求

#### Scenario: Built wheel metadata reflects sigma-agent identity
- **WHEN** 构建发行 wheel 包并检查其元数据
- **THEN** 发行包名称为 `sigma-agent`，包含 `sigma` 与 `tau` 两个控制台脚本入口，且不包含指向 `twotimespi.dev` 或 `huggingface/tau` 的 URL

### Requirement: PyPI self-update removal and catalog refresh retention
CLI MUST 移除面向 PyPI `tau-ai` 的自升级功能；无 `--models` 选项调用 `sigma update` 或 `tau update` MUST fail-closed：不执行任何外部包管理器命令，在 stderr 输出明确提示（说明已移除 PyPI 自升级，并提供 `sigma update --models` 及源码更新指引）并以非零退出码退出。

#### Scenario: Bare update command refuses PyPI self-upgrade
- **WHEN** 用户执行 `sigma update` 或 `tau update`（未携带 `--models`）
- **THEN** CLI 不调用任何包管理器（如 `uv`、`pipx`、`pip`）或查询 PyPI，向 stderr 输出不可自升级及替代方式说明，并以退出码 1 退出

#### Scenario: Update with extra invalid arguments fails with usage guidance
- **WHEN** 用户执行 `sigma update foo` 或携带未支持参数
- **THEN** CLI 以参数错误退出并提示正确用法为 `sigma update --models`

### Requirement: Model catalog force refresh via update --models
CLI MUST 保留 `sigma update --models`（与 `tau update --models`）命令，用于强制重新校验并刷新本地模型目录缓存。

#### Scenario: Force refreshing model catalogs succeeds
- **WHEN** 用户执行 `sigma update --models`
- **THEN** CLI 触发模型目录强制刷新，在成功时向 stdout 输出刷新状态、模型数量与缓存路径并以退出码 0 退出；刷新失败时向 stderr 输出错误并以退出码 1 退出

### Requirement: Zero upstream PyPI startup network checks
CLI 在 TUI、print、RPC 及工具子命令启动路径中 MUST NOT 向 `pypi.org/pypi/tau-ai/json` 发起同步或后台更新检查，也 MUST NOT 读取、写入 `update-check.json` 或展示引导运行 `tau update` 的升级横幅。

#### Scenario: Print mode and TUI startup make no PyPI update check
- **WHEN** 用户以交互 TUI 模式或非交互 print 模式启动 `sigma`
- **THEN** 启动流程不向 PyPI 发起任何版本查询请求，stderr 与 TUI 启动提示均不出现 `tau-ai` 可升级通知

#### Scenario: Local version change still shows offline release notes once
- **WHEN** 本地已安装版本号高于用户缓存中记录的上一次已读版本号且启动 TUI
- **THEN** 系统仅读取随包内置的本地发布说明数据，展示一次面向 SIGMA 的版本更新摘要并更新本地已读状态，全程不产生外网请求
