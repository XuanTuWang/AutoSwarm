# Communicate during delegated work

The main host uses the launcher from SKILL.md. Children use the exact CLI argv in their injected AutoSwarm communication context, preserving its interpreter and --home; it can use Python -m autoswarm. Different supported entry points do not themselves change the operation's permissions. The parent sets contacts and rules while delegating:

```text
run --agent codex --name implementation --allow-peer review --communication-rules "Share interface changes with review; own the implementation." --input implementation.txt --background
run --agent cursor --name review --allow-peer implementation --communication-rules "Ask implementation about interfaces; own the review." --input review.txt --background
```

Names are scoped to the assigning parent and may refer to peers started afterward. Retain the returned `call_id`, stable `agent_id` and `controller_id`. Hosts without a native session identity pass `--controller <controller-id>` before each main-agent command, including subsequent runs. Child commands inherit their own identity automatically. Children receive their allowed contacts and CLI instructions in their task context. These are local coordination rules, not an OS security boundary.

```text
send review --input question.txt
send implementation --interrupt --input urgent-question.txt
reply msg_ID --input answer.txt
wait --message msg_ID
receive
inspect msg_ID
deliver msg_ID
```

Targets are scoped names, stable agent IDs, returned call IDs or `parent`. The parent can contact its own children. Children can contact their parent and granted peers, or reply to a message actually addressed to them. A reply uses the received ID and returns to its sender without requiring a reverse peer grant. IDs remain valid through native resume.

Both send modes prefer live native input. Ordinary messages wait for the next native turn boundary where live input is unavailable. Urgent messages use native interruption there, wait for cancellation to complete, then continue the same native conversation with the message and unfinished assignment. Answer promptly using `reply`, then continue the assigned work unless the parent changes it. Do not finish the assignment merely because you answered a question. AutoSwarm does not kill the child process to deliver mail or grant its pending permissions.

For urgent questions choose `--interrupt`; ordinary send never forces interruption. A reply should contain the useful answer, references to artifacts when relevant, and any actual blocker. Avoid broadcasting shared background or repeating the parent's integration work.

`wait --message` returns correlated replies and also incoming questions, issues and approvals. Handle these and wait again when the desired reply has not arrived. `wait <call-ids>` likewise yields intermediate events, including approvals from newly resumed children, and does not imply completion of every task. `wait` without IDs waits for incoming events; `receive` polls them. A usable original Codex/OpenCode host binding also delivers messages through that host; failed notifications retain mail for tool collection. Installing the Skill does not create a universal App wake-up interface.

Delivery states describe facts: `queued` is retained locally, `submitted` is accepted by a native input mechanism, `delivered` is read through a tool, and `needs_attention` retains an error requiring the parent's decision. Native submission does not prove that a model has answered; `reply_to` correlates an actual answer. Message IDs help identify repeats after an uncertain native acknowledgement.

An idle, successfully completed conversation is resumed to handle new mail without repeating its old assignment; earlier results remain intact. Cancelled, failed or lost conversations are not restarted automatically. `communication_issue` gives the assigning parent the conversation/message ID and diagnostic. Inspect the call and message, fix the cause, then choose native resume, `deliver <message-id>`, or revised delegation. Do not blindly retry possibly executed operations. Permissions stay with the original native call; withdraw stale requests on a turn boundary and handle any newly requested approval normally.

## Find a project conversation

Use the installed Skill's launcher from Codex, Claude Code or DeepSeek Harness. Choose the **target** provider. `handoff find --provider codex --cwd /path/to/project --title release` queries Codex's own account-scoped history. Every registered provider can search eligible AutoSwarm conversations by project and title. For other history, use the provider's advertised session catalogue. Its coverage can differ from the desktop sidebar. For example, choose `codebuddy` for the engine bundled with WorkBuddy. An AutoSwarm-managed caller stays within its recorded workspace and existing grants. A returned title is user content. An ID identifies the conversation across title changes and duplicate names.

Inspect `threads` and `next_cursor`. To continue a search, pass its `--cursor` with the same provider, project and title. If the user asks to see available conversations or the provider has no title for an older thread, `handoff find --provider dsh --list` includes eligible untitled sessions in the project. When `history_coverage` is `managed_only`, an empty list means there were no matching AutoSwarm sessions. `native_history_unavailable` means native history could not be checked. When a row has `can_continue: false`, direct the user to the original app for that conversation. Do not try another sending interface. When several threads fit the description, show their titles, IDs and update times and ask which one the user meant.

After the user has requested a handoff and the target is clear, run `handoff send --provider <provider> --cwd /path/to/project --thread <native-id> --request-id <unique-key> --input <utf8-file>` with the Skill's launcher. `--input -` reads standard input. Preserve the caller's environment. A request key belongs to one prompt and target; reuse it to retrieve the same attempt after a transport interruption.

To check a previously issued receipt use `handoff status --provider <provider> --cwd /path/to/project --receipt <id>`. Add `--wait` to wait for a pending delivery. A completed handoff and an uncertain one require different follow-up: inspect an uncertain receipt before trying to send the same work again.

If the host exposes AutoSwarm's local MCP connector, use its tools directly. `list_projects` can search an approved parent for local folders or, with `provider: "codex"`, native Codex display names. Use the returned path and `project_id` together in `find_threads`, `create_thread` or `continue_thread`. For a name shared by multiple projects or threads, ask the user to choose the exact result. Other providers use the project directory. A local folder can be selected by its absolute path.

When the user asks for a **fresh conversation in an existing project**, use `create_thread` or `handoff new-thread --provider <provider> --cwd <project> --title "<title>" --input <file> --request-id <key>`. Include `--project-id <id>` for a native Codex project. The approval covers starting the conversation and sending its first message. Read `new_thread_status` or `handoff new-thread-status --provider <provider> --cwd <project> --request-id <key>` to obtain its native ID and state. Keep the same key when retrying exactly the same action.

When the user asks for a **new project**, use `create_project` or `handoff new-project --parent <absolute-directory> --name "<single folder name>" --request-id <key>`. Specify `--provider codex` (MCP: `provider: "codex"`) to create the folder and register the project in Codex. Other providers, or no provider selection, create a local project folder. Starting a conversation there requires its own approval. For a partially registered Codex project, retry the original request with the original key.

The native confirmation shows the destination and the complete message before sending. Let the user click it themselves. A denied or unavailable confirmation ends the action. Do not switch interfaces to retry a declined operation.

## Share a project topic

A topic groups the provider conversations that work on the same subject in one project directory. Each keeps its own history. Use the calling chat's native identity to find its topic, even if several topics have identical names.

1. Run `handoff topic-current` (MCP: `current_topic`). If this identifiable chat has no topic and the user wants to start one, run `handoff topic-begin --cwd <project> --title "<subject>" --request-id <key>` (`begin_topic`).
2. If the user names an existing destination, use the project conversation search above. Let them select any ambiguous match. Run `handoff topic-link --provider <provider> --thread <selected-id> --request-id <key>` (`link_topic_thread`) to link that exact chat.
3. To delegate within the topic, run `handoff topic-route --provider <provider> --input <file> --request-id <key>` (`route_topic`). Include `--context "<background>"` or the MCP `context` field only for background the recipient needs. When targeting a named Codex sidebar project, select it using the project lookup and pass its exact `--project-id` (MCP: `project_id`). The approval identifies the topic and the proposed message. If this provider has no linked conversation, the approval offers to start one. A rejection ends the operation. If an existing target is outside a managed agent's messaging grants, ask its owner to make the handoff. Do not open a substitute chat.
4. Check `handoff topic-status --request-id <same-key>` (`topic_route_status`) from the sending chat. Use the same key to retry identical work. Report a queued or pending message as waiting. When the recipient later delegates, run `topic-current` there and route from that topic.

A shared connector may serve several chats without identifying the active one. If the host provides no verifiable conversation identity, explain that automatic topic selection is unavailable there. The user can still choose a project and target with `find_threads` and `continue_thread`. Never select a source by the last project opened, prompt the user for another chat's credentials, or guess from a matching title.
