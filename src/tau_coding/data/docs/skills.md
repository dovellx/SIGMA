# SIGMA skills and prompt templates

Skills provide reusable task knowledge. Prompt templates save prompts that users invoke by name.

## Skills

A skill follows the Agent Skills structure:

```text
<skills-dir>/<skill-name>/SKILL.md
```

SIGMA loads user and project skills in increasing precedence:

1. `~/.sigma/skills/` (or configured `SIGMA_HOME` / `TAU_HOME`)
2. `~/.agents/skills/`
3. `<cwd>/.tau/skills/`
4. `<cwd>/.agents/skills/`
5. `<cwd>/.sigma/skills/`

SIGMA's own product knowledge is regular packaged documentation, not a built-in skill, so it does not appear in the user's skill list or compete with user skill names.

A higher-precedence skill with the same name overrides the lower one. SIGMA places only each skill's name, description, and path in the system prompt; the model reads the full file when its description matches the task. Use `/skill:<name>` for explicit invocation.

A skill with `disable-model-invocation: true` in its `SKILL.md` frontmatter is excluded from the system prompt entirely, so the model cannot invoke it on its own. The skill stays loaded and remains available through explicit `/skill:<name>` invocation and the `/skills` picker.

## Prompt templates

Templates load from user and project `.sigma/prompts/`, `.tau/prompts/`, and `.agents/prompts/` directories (with `<cwd>/.sigma/prompts/` taking highest precedence). They are prompt shortcuts, not background knowledge, and support Pi-compatible argument placeholders such as `$1`, `$@`, `$ARGUMENTS`, defaults, and slices. Legacy `{{ arguments }}` and `{{ args }}` placeholders remain supported.

Use a skill for reference know-how and a template for a frequently repeated prompt. Run `/reload` after changing resources in an active TUI session.

When modifying SIGMA's resource system, read `src/tau_coding/skills.py`, `src/tau_coding/resources.py`, and `openspec/specs/`, then test discovery, precedence, diagnostics, prompt formatting, and reload behavior.
