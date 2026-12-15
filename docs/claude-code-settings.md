# Claude Code Settings

Read this before changing `.claude/settings.json` or `.claude/settings.local.json`, or enabling a connector.
Moved word for word from the former `CLAUDE.md` (#244).

## Shared Claude Code Settings

`.claude/settings.json` is a shared baseline (JSON cannot hold comments, so it is documented here):

- `disableClaudeAiConnectors: true` turns off claude.ai connectors for this project. Claude Code honors `true` from any settings scope, so setting it to `false` in `.claude/settings.local.json` does **not** re-enable them. Do not treat that as a workaround.
- If you genuinely need a connector, use a non-claude.ai route instead (e.g. an MCP server configured explicitly in your own user-level config), or propose a change to the shared baseline via a PR.
- The baseline covers claude.ai connectors only. It does not manage plugins (`enabledPlugins` / `syncClaudeAiPlugins`), so plugins enabled in your global `~/.claude/settings.json` still load.
