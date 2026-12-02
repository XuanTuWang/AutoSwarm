# Find, create and continue project conversations

**Experimental development build.** In Claude, ask “Find ‘Homepage design’ in the Website project's Codex conversations.” If two conversations share that title, choose one by its ID and update time. Then ask “Send the revised navigation brief to that conversation.” The original agent receives a collaboration request in its existing conversation. Its answer stays there. You can also start from an agent with the AutoSwarm Skill. These workflows run with AutoSwarm Desk closed. Desk has its own sidebar for browsing Codex history.

## Choose an entry point

**From a Skill or terminal.** Use the development build’s AutoSwarm launcher in a local Codex, Claude Code or DSH project. A managed worker uses the launcher and home directory supplied in its communication context. Select the **target** provider with `--provider codex`, `--provider claude-code` or `--provider dsh`. The following example assumes the development build’s `autoswarm` is on your path. Replace the example directory, ID and input file with your own.

```sh
autoswarm handoff find --provider dsh --cwd /absolute/path/to/Website --title navigation
autoswarm handoff find --provider dsh --cwd /absolute/path/to/Website --list
autoswarm handoff send --provider dsh --cwd /absolute/path/to/Website --thread RETURNED_ID --request-id brief-001 --input brief.txt
autoswarm handoff status --provider dsh --cwd /absolute/path/to/Website --receipt RETURNED_RECEIPT
```

`--list` includes untitled conversations. To see another page, repeat the same search with its `--cursor`. `--input -` reads the brief from standard input. Add `--wait` to the status command to wait while a request is queued or pending. A managed caller stays in its recorded project and uses its existing communication grants. [Skill reference](../src/autoswarm/assets/references/communication.md#find-a-project-conversation)

**From a Claude client using MCP.** Install this checkout into a dedicated Python 3.10+ environment with `python -m pip install /absolute/path/to/AutoSwarm`. Use the full path to its interpreter. For standalone Claude Code, run the following in the project where you want the tools. Start Claude Code there and check `/mcp`. The registration is private to you in this project. [Claude Code MCP scopes](https://code.claude.com/docs/en/mcp#local-scope)

```sh
claude mcp add --transport stdio --scope local autoswarm-handoff -- /absolute/path/to/venv/bin/python -m autoswarm.claude_handoff --project /absolute/path/to/Website
```

For **Claude Desktop Chat**, merge the `autoswarm-handoff` entry below into the existing `mcpServers` in `claude_desktop_config.json` if you choose to enable the connector. Preserve your existing entries. Fully quit and reopen Desktop, then inspect **+ → Connectors** in Chat. Installation of the AutoSwarm development build itself does not register a personal connector. [Desktop local MCP](https://support.claude.com/en/articles/10949351-getting-started-with-local-mcp-servers-on-claude-desktop) · [Configuration and restart](https://modelcontextprotocol.io/docs/develop/connect-local-servers)

```json
{
  "mcpServers": {
    "autoswarm-handoff": {
      "command": "/absolute/path/to/venv/bin/python",
      "args": ["-m", "autoswarm.claude_handoff", "--project", "/absolute/path/to/Website"]
    }
  }
}
```

Each `--project` grants this connection access to one existing absolute project directory. Repeat it for additional projects. Same-named projects require the full path. On Windows use the environment’s `Scripts\python.exe` and double the backslashes in JSON strings, for example `"C:\\Projects\\Website"`.

**Cowork** can use the Desktop connector in sessions running locally on this computer. A cloud session cannot start this computer’s stdio server. The **local Code tab** in Claude Desktop also loads the Desktop MCP configuration. [Cowork and local MCP](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) · [Desktop Code configuration](https://code.claude.com/docs/en/desktop#mcp-servers-from-the-claude-desktop-chat-app)

## Project selection and one-time approval

An operator can add `--project-root /absolute/path/to/Projects` to the connector arguments. Each configured root permits browsing its direct, visible child directories and creating one named project there after approval. Use `--project` for an individual existing directory. A managed worker retains its recorded project and messaging grants.

For example, ask “Find my Website project in Codex and continue its Navigation conversation.” Select Codex in `list_projects`, carry the returned path and native project ID into the search, then select the exact thread. If the user asks for a new Navigation conversation instead, `create_thread` takes its title and first message. The same connector can create a new local folder or register a new project in the native Codex registry. Codex registry operations require a runtime that supports its experimental project API. Multiple native projects can refer to the same directory. Pass `project_id` to select one of them explicitly.

Each browse, search, creation or follow-up requests approval on the user's desktop. The dialog includes the operation, target and full outbound message when applicable. The first turn requires separate approval from creating the project. Identical creation retries return the original receipt. If native registration fails after creating the folder, retry the same creation key. A headless host without a supported confirmation UI cannot authorize a new action. Creating a local directory requires directory-relative creation on the host OS, currently supported on macOS and Linux. On Windows, select an existing project directory.

On macOS AutoSwarm also searches for the Codex runtime bundled in the desktop app and the local Claude Code runtime managed by Claude Desktop. By default a working command on PATH takes priority. To consistently use the supported macOS desktop runtime when a separate CLI is installed, set `"runtime": "desktop"` in that provider's AutoSwarm configuration and omit `command`. This choice fails if the requested desktop runtime is absent. Choose an explicit `command` instead when pinning your own executable. Claude Desktop Chat can act as the sending client through this connector. The Claude target is **Claude Code** with local project sessions. Ordinary Claude Chat conversations and cloud Projects use a separate product history.

## MCP tools

| Tool | Arguments | What it does |
| --- | --- | --- |
| `list_projects` | `provider?, root?, name?` | List folders or, with Codex, matching native display names, IDs and allowed roots. |
| `create_project` | `parent, name, request_id, provider?` | Create one directory under a configured root. Use `codex` to also register it in Codex. |
| `create_thread` | `provider, project, project_id?, prompt, title?, request_id` | Start a new conversation and send its first message. |
| `new_thread_status` | `provider, project, request_id` | Read the original creation receipt and native thread ID. |
| `find_threads` | `provider, project, project_id?, title?, cursor?` | Search eligible conversations in the selected provider. Omit the title to include untitled sessions. A read-only native match has `can_continue: false`. |
| `continue_thread` | `provider, project, project_id?, thread_id, prompt, request_id` | Continue the exact native ID returned by this connection’s search for that project and provider. |
| `handoff_status` | `receipt_id, project?, provider?` | On the original connection, pass the receipt ID alone. After reconnecting, also supply the original project and target provider. The issuing identity and project permissions are checked again. |
| `find_codex_threads` | `project, title, cursor?` | Search Codex by title using the original Codex-specific interface. |
| `continue_codex_thread` | `project, thread_id?, prompt, request_id` | Continue a Codex search result. The ID may be omitted only after a complete, nonempty title search with exactly one match. |
| `current_topic` | `project?` | Resolve the current chat to its project topic. |
| `begin_topic` | `title, request_id, project?` | Start a topic with the identified source conversation after permission. |
| `link_topic_thread` | `provider, thread_id, request_id, project?` | Link an explicitly selected native conversation to that topic. |
| `route_topic` | `provider, prompt, request_id, context?, project?, project_id?` | Use the existing linked conversation or ask to create one with the first message. |
| `topic_route_status` | `request_id, project?` | Check a previous request as the same sender. |

All registered providers accept workspace-folder selection and creation, fresh conversations, and handoffs to eligible AutoSwarm-managed sessions. Only Codex supports registration in a native project catalogue through this connector. For desktop runtime discovery, existing session coverage and platform-specific verification, see [desktop agents](desktop-agents.md).

### Returning to the same subject across agents

For example, begin a “Navigation” topic in the Website project's Claude Code chat. Ask Codex to review the menu. The first route can create the corresponding Codex chat with your approval. If you want to use an existing Codex chat, find it and link its exact ID first. A later handoff from that linked Codex chat can resolve “Navigation” without searching for Claude Code by title. A second chat about deployment in the same directory can belong to its own topic. Each provider keeps its native transcript. The recipient sees the outbound task and any background included in the approval.

Automatic selection requires the source's native chat identity or an identifiable AutoSwarm-managed call. A shared MCP process or project path alone cannot identify the open chat. For example, a Claude Desktop Chat connector without that identity can browse and hand off to a user-selected target using the project tools. It cannot automatically join the currently visible Claude Chat to a topic. See [the Skill commands and receipt workflow](../src/autoswarm/assets/references/communication.md#share-a-project-topic).

## What each provider can find

| Target | Coverage |
| --- | --- |
| Codex | The native, account-scoped project history requires Codex 0.168.0 or later. Search by title or list the project’s eligible threads. A retained owner and a managed caller’s grants constrain access. |
| Claude Code | Search eligible AutoSwarm conversations by their managed title or name. For native conversations, the local CLI can list agent sessions. Installing the optional `claude-agent-sdk` package in the handoff server’s Python environment adds project history through `list_sessions`. Native entries without an explicit title or CLI name appear untitled. The adapter checks the native process list before resuming an unmanaged conversation. If the original terminal still owns the session, even while idle, the request waits in the background for that terminal to release it. |
| DSH | Search managed titles and eligible native root sessions exposed by the installed DSH ACP server’s `session/list` for this directory. Some versions return just the session ID and directory. Use `--list` or omit the MCP title and select the exact ID. A managed runner can take a follow-up after its current turn. For an unmanaged session, the queue can retry a qualifying ACP rejection during resume, before any prompt was sent. An error after prompt submission does not trigger another send. |

For other ACP agents, AutoSwarm checks for `session/list` and filters every returned directory. External conversations without a supported writer handoff are listed as read-only. If the provider has no supported listing interface, `history_coverage: managed_only` describes a search of authorized AutoSwarm records. A failed native query may return existing managed results with `history_coverage: native_history_unavailable`. A new project folder does not imply that an app has registered a sidebar item.

The search returns metadata. It does not use the first prompt or conversation transcript to invent a missing title. [Claude Agent SDK session browser](https://platform.claude.com/cookbook/claude-agent-sdk-05-building-a-session-browser) · [DSH ACP listing and resume](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/acp/acp/README.md)

## Read a delivery receipt

| `delivery.state` | Meaning |
| --- | --- |
| `queued` | Saved locally, waiting for the current turn or writer. For deferred native delivery the queue runs independently of the sending client. Its receipt includes an expiry time. |
| `pending` | The delivery attempt is underway. Native confirmation is outstanding. |
| `submitted` | The native host accepted the turn. The answer may still be in progress. |
| `completed` | The selected conversation finished the follow-up turn. |
| `not_sent` | The request was confirmed unsent, for example because the selected conversation no longer matched the verified ID. |
| `expired` | A deferred native request reached its deadline before delivery. |
| `unknown` | The host may have accepted the message before the acknowledgement was lost. Inspect the receipt and original conversation before taking further action. |

For a technical retry of identical work, keep the same `request_id`, target and prompt. This retrieves the existing attempt and prevents a duplicate. A deferred native request can wait up to 24 hours. DSH returns `not_sent` after eight qualifying rejections during session restore. Such a rejection establishes that the prompt was not sent. The native error does not identify which process, if any, owns the conversation. A request that has already been accepted does not require resending.

To check discovery without using a Claude model turn, run the Inspector with the same interpreter and project. It performs the handshake and lists the six tools. Provider-process fixtures exercise the search and delivery paths. These checks do not include a live Claude model conversation or an end-to-end Claude Desktop model turn. [MCP Inspector CLI](https://modelcontextprotocol.io/docs/tools/inspector)

```sh
npx @modelcontextprotocol/inspector --cli /absolute/path/to/venv/bin/python -m autoswarm.claude_handoff --project /absolute/path/to/Website --method tools/list
```

## 中文使用说明

在 Claude 里可以说“帮我在个人网站项目的 Codex 对话里找‘首页设计’”。遇到重名，按更新时间和原生 ID 选定，再说“把这份导航修改说明发给它”。接收方会在原对话中看到一条 Agent 协作请求，回复也留在那里。这个开发分支提供两种入口，都可以关着 AutoSwarm Desk 使用。

- **已有 AutoSwarm Skill 的 Codex、Claude Code 或 DSH** 可直接使用上方命令行示例。`--provider` 选接收方。在同一个项目、同一个提供方内先找，再按原生 ID 发。尚无标题的 DSH 会话可用 `--list` 列出。受 AutoSwarm 管理的 Agent 只能访问其项目内有权联系的会话。
- **Claude Desktop 普通聊天**按上方 JSON 将一个条目加入已有的 `mcpServers`，保留个人设置和其他连接，完全退出后重开，从 **+ → Connectors** 查看。独立 Claude Code CLI 可使用上方项目私有的 `--scope local` 命令。桌面 Code 标签页可用 Desktop 配置。Cowork 需选在本机运行的会话。安装本分支本身不会修改个人 Claude 全局配置。
- **MCP 项目授权**由启动参数 `--project` 指定。每个参数对应一个已有目录，重名项目传绝对路径。在 Claude 中依次使用 `list_projects`、`find_threads`、`continue_thread`、`handoff_status`。通用发送工具始终需要选中的 ID。两个原有 Codex 专用工具仍可用。
- **其他提供方**也可以在指定项目目录新建、查找和接续受管会话。对于桌面里原有的聊天，可见范围取决于提供方公开的接口。结果中的 `can_continue: false` 表示可在原应用中继续。
- **选择会话**时，Claude Code 可利用本地 CLI 和可选 SDK 获取名称。DSH 的原生列表可能只有目录和 ID。名称缺失时列出项目的可选会话，按 ID 选择。未托管的 Claude Code 会话仍被原终端占用时，请求会在后台等到原终端释放。DSH 只有在恢复阶段明确拒绝、且尚未提交消息时，才会有限次重试。发送后结果不明时会停下。
- **查看结果**时，`queued` 表示已保存在本机等候，`pending` 表示正在尝试，`submitted` 表示原生宿主已经接受，`completed` 表示本轮已经完成。需要延迟投递的原生会话可以在发送端关闭后继续等待，超过 24 小时仍未发出会显示 `expired`。DSH 在恢复阶段连续八次收到符合条件的拒绝后会提前结束，并显示 `not_sent`。这个错误只能说明消息尚未发出，无法确定是哪个进程占用。`not_sent` 表示确认没有发出。`unknown` 表示投递结果不确定，应先看原回执和目标对话。技术重试保留同一个 `request_id`。在原 MCP 连接中用回执编号即可查看。重新连接后，将同一个 `receipt_id` 连同原 `project`、`provider` 交给 `handoff_status`，服务会核对原发送身份和项目权限。命令行也可以按同一身份、目录和提供方查回执。

没有 Claude 模型额度时，上方 Inspector 命令可以核对本机服务握手和六个工具。此次验证覆盖协议与合成提供方进程，尚未验证由 Claude Desktop 中的模型接收自然语言指令并完成整套交接。
