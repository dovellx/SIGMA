# SIGMA documentation

SIGMA is an independent Python terminal coding agent (with `sigma` as the primary CLI command and `tau` retained as a compatibility alias). Use these installed references when configuring, extending, or contributing to SIGMA.

SIGMA's user-data home defaults to `~/.sigma`. Home resolution follows
`SIGMA_HOME` > `TAU_HOME` > `~/.sigma`; set `SIGMA_HOME` (or `TAU_HOME` for
compatibility) to a non-empty absolute path (after `~` expansion) to select
another home. All `~/.sigma` paths in these references follow that override;
`~/.agents` and project `.sigma`/`.tau`/`.agents` resources remain separate.

- [Extensions](extensions.md): build Python extensions, custom tools, commands, hooks, dialogs, and renderers.
- [Skills](skills.md): install reusable task knowledge and prompt templates.
- [Models](models.md): configure providers and models, including local inference.
- [Local inference](local-inference.md): configure the built-in llama.cpp backend through `/local`.
- [CLI](cli.md): command-line and slash-command entry points.
- [Security](security.md): project-input trust behavior and local-backend boundaries.
- [TUI](tui.md): interactive interface behavior, including `/local`.
- [Architecture](architecture.md): package boundaries and contributor design rules.

Read only the references relevant to the task, then follow their links and the active project's instructions.
