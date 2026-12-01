# Desktop agents and project conversations

With the [project conversation tools](claude-handoff.md), you can ask a host to find a project, start a conversation in its directory, or continue a selected conversation. An installed runtime and an authorized desktop confirmation are required. A second assistant can use the same tools from a local MCP connection or from the AutoSwarm Skill.

All thirteen registered providers can target conversations created through AutoSwarm when the provider and its session restore interface are available. A managed conversation has an AutoSwarm name, an exact project directory and a native session ID. For a conversation started directly in another app, the provider must expose its own project history. Continuing that conversation also requires a way to respect its current writer. A result with `can_continue: false` can be opened in the original client. Only Codex currently supports registration in its native project registry through AutoSwarm. For the other providers, creating a project creates a local directory.

| AutoSwarm target | Desktop or graphical client | How to select or continue a conversation |
| --- | --- | --- |
| `codex` | Codex desktop | The app ships its own runtime. Select the native project by name and ID, then the thread by title and ID. The project directory remains part of the selection. [App Server](https://developers.openai.com/codex/app-server) |
| `claude-code` | Code in Claude Desktop | AutoSwarm can use the local Claude Code runtime managed by Desktop. Claude Desktop Chat can **send** through a local connector. The Claude target is a local Code session. [Desktop Code](https://code.claude.com/docs/en/desktop) |
| `dsh` | DeepSeek Harness Desktop | Use the desktop-bundled ACP engine. A DSH version can return only a directory and session ID for native conversations. An AutoSwarm label is searchable for a managed conversation. [Desktop](https://github.com/deepseek-ai/deepseek-harness/tree/master/apps/desktop) · [ACP](https://github.com/deepseek-ai/deepseek-harness/tree/master/packages/acp/acp) |
| `cursor` | Cursor installations with the Cursor Agent worker | AutoSwarm can discover the worker's managed runtime. Native project history depends on the installed worker's ACP capabilities and sign-in. Select a managed thread for programmatic continuation. Keep the provider used to create the conversation when upgrading or migrating the client. [Cursor ACP](https://cursor.com/docs/cli/acp) |
| `opencode` | OpenCode Desktop | The macOS app packages an OpenCode executable. If it advertises ACP session listing, AutoSwarm can search native sessions scoped to the directory. Managed conversations can receive follow-ups. [Desktop packaging](https://github.com/anomalyco/opencode/blob/dev/packages/desktop/electron-builder.config.ts) · [Clients](https://opencode.ai/product) |
| `hermes` | Hermes Desktop and Web Dashboard | The desktop installer uses a local Hermes runtime. Hermes ACP lists ACP sessions. Use a managed title to search, or list the directory for native IDs. Hermes can derive native titles from the first message, so AutoSwarm omits those titles. The dashboard's Automation and All views include ACP sessions. [Desktop](https://hermes-agent.nousresearch.com/docs/user-guide/desktop) · [ACP adapter](https://github.com/NousResearch/hermes-agent/blob/main/acp_adapter/session.py) · [Dashboard](https://hermes-agent.nousresearch.com/docs/user-guide/features/web-dashboard) |
| `codebuddy` | WorkBuddy and CodeBuddy IDE | Supported WorkBuddy macOS packages include CodeBuddy Code. A verified WorkBuddy build advertised native restore but lacked session listing. Its AutoSwarm-created conversations remain selectable by project and title. [CodeBuddy ACP](https://www.codebuddy.ai/docs/cli/acp) |
| `copilot` | GitHub Copilot app and VS Code | Use a callable Copilot CLI for AutoSwarm. VS Code can discover eligible external CLI sessions and display them in Chat. An installed editor or extension alone does not establish that a callable CLI exists. [VS Code sessions](https://code.visualstudio.com/docs/agents/run/sessions/manage-sessions) · [Copilot CLI](https://docs.github.com/en/copilot/get-started/cli-quickstart) |
| `kimi` | Kimi Code Desktop and its VS Code extension | External ACP titles are omitted because Kimi can use the first user message as the title. Use an AutoSwarm label or list by directory for native IDs. The desktop product opens local projects. AutoSwarm calls Kimi Code's ACP runtime. The CLI can open a draft in the desktop client. Opening a draft does not establish that every prior desktop conversation is discoverable. [Desktop](https://www.kimi.com/en/help/kimi-code/desktop-getting-started) · [CLI commands](https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-command) |
| `grok` | Grok Build Agents Window | Use the local Grok Build provider for a project on this machine. The Agents Window also hosts cloud and SSH workspaces. AutoSwarm's local project lookup covers the installed runtime's eligible sessions. [Agents Window](https://docs.grok.com/build/agents-window/agent/agents-window) · [Terminal runtime](https://docs.grok.com/build/overview) |
| `jiuwen` | JiuwenSwarm / WorkSwarm Desktop | The vendor distributes a desktop installer and a Python runtime separately. AutoSwarm uses its bridge on the latter and addresses its managed sessions. [Installation options](https://github.com/openJiuwen-ai/jiuwenswarm/blob/develop/docs/en/InstallGuide.md) |
| `nanobot` | Local browser WebUI | The project ships a WebUI and terminal client. AutoSwarm uses its Python bridge for managed conversations. WebUI or messaging-channel history has no project-selection route through this bridge. [Upstream clients](https://github.com/HKUDS/nanobot) |
| `muse` | Meta documents Muse Code for terminals and CI | AutoSwarm uses the local Muse server to start and continue managed conversations. This adapter has no separately verified graphical client or project history browser. [Muse Code](https://dev.meta.ai/docs/muse-code) |

For external ACP conversations, the connector exposes the native title for Cursor, DSH and OpenCode. Other ACP results carry the session ID and available update time; titles assigned inside AutoSwarm remain searchable. This avoids exposing the first prompt through a provider’s default title.

## Using OpenCode as the sending app

OpenCode can launch the same local MCP connector as Claude Desktop. For OpenCode 2.x, add this entry under `mcp.servers` in your project’s `opencode.json`. Use absolute paths to the Python environment containing AutoSwarm and to the parent directory you want to browse. For OpenCode 1.x, place the entry under `mcp` and omit `codemode`. The Python module name is the same on both hosts. [OpenCode MCP configuration](https://opencode.ai/docs/mcp-servers/)

```json
{
  "autoswarm": {
    "type": "local",
    "command": ["/path/to/venv/bin/python", "-m", "autoswarm.claude_handoff", "--project-root", "/path/to/Projects"],
    "codemode": false
  }
}
```

Ask “Find the Website project and list its Hermes conversations.” The connector asks permission to browse projects and again to search the chosen project. In an isolated check, OpenCode received the selected project name after approval and a refusal without the name on denial.

## What the compatibility checks cover

- **Two-turn runtime check.** Codex, Claude Code, DSH and Hermes were exercised in isolated macOS projects. Each desktop-installed runtime received a first message and a follow-up with the same native ID. A loopback test model checked that the second request carried the first exchange. These checks exercise the protocol and history. A physical desktop confirmation and the exact location of a chat in the sidebar require a separate UI check.
- **Handshake check.** Cursor and WorkBuddy were probed in disposable profiles. Cursor advertised native listing and restoration. The tested WorkBuddy runtime advertised restoration and rejected native listing as an unknown method. Signed-in turns in their desktop projects were not exercised.
- **Packaging or contract check.** OpenCode v1 and v2 were exercised with independent native sessions in different project directories. The lookup returned the ID belonging to the selected directory. OpenCode’s macOS application layout was checked against its build manifest. Its desktop window was not part of that test. For GitHub Copilot, Kimi, Grok Build, JiuwenSwarm, nanobot and Muse, the references above describe the product interface. Adapter fixtures exercise AutoSwarm’s protocol handling separately from vendor UI behavior.

Run `autoswarm doctor --agent <provider>` to inspect runtime discovery on your installation. Retain the native ID and receipt when checking a delivery. Reuse the same request ID for an identical retry. A configured command takes precedence over automatic discovery. If the desktop and a separate CLI have different histories, set `"runtime": "desktop"` on that provider in the connector’s AutoSwarm configuration. With this setting, AutoSwarm uses the supported macOS desktop runtime and reports when it is missing. Use one of `command` and `runtime: desktop` per provider.
