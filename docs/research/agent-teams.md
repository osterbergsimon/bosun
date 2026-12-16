# Claude Code agent teams inside a lane

Question (bosun-qcf.2): the team-lane design (bosun-qcf) runs a Claude Code team lead as the lane's
agent, with in-process teammates in the same worktree. Before building it we need to know what the
lane's hooks see when a teammate works, where teammates run, whether a `--agents` definition can be a
teammate's type, and what is left once the lead is stopped.

Tested hands-on with Claude Code 2.1.349, 2026-12-16, on a trivial task in a throwaway git repo. Paths,
ids and session names below are placeholders.

## Setup

- A scratch git repo with one commit, outside any bosun checkout. Claude Code started in it in a private
  tmux server (`tmux -L <own-socket> new-session -d ...`), the folder-trust prompt accepted for that
  scratch repo only.
- Command:

  ```
  claude --model sonnet --settings <scratch>/settings.json --agents "$(cat <scratch>/agents.json)"
  ```

- `settings.json`: `{"env":{"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS":"1"},"teammateMode":"in-process",
  "permissions":{"allow":[...]},"hooks":{...}}`. Every hook event below ran one logger,
  `python3 <scratch>/log_hook.py <scratch>/hooks.jsonl`, which appends the hook's stdin JSON plus its
  own pid, parent pid and cwd: `SessionStart`, `UserPromptSubmit`, `PreToolUse` and `PostToolUse`
  (matcher `*`), `Stop`, `SubagentStart`, `SubagentStop`, `TeammateIdle`, `TaskCreated`,
  `TaskCompleted`, `Notification`, `SessionEnd`.
- `agents.json`: one definition, `{"spike-writer":{"description":"Writes one small text file when
  asked.","prompt":"... Start every reply with SPIKE-WRITER."}}`.
- Prompt 1: two teammates, `alpha` (type `general-purpose`) and `beta` (type `spike-writer`). Each runs
  `pwd`, writes `<name>.txt` holding its output and reports back. Then the lead shuts the team down.
- Prompt 2: one more teammate, `gamma`, runs `sleep 120` in the foreground. While `gamma` was still
  sleeping, the lead was stopped by closing its terminal (`tmux -L <own-socket> kill-server`), which is
  what an orchestrator does when it closes a lane's pane.
- The lane's own inbox hooks (`claude_inbox_hook.py`) were not loaded. The logger runs on the same
  events (`PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `Stop`), so what it saw is what they would
  see.

The log had 50 entries. By event and by who fired it (a teammate's entries carry `agent_id`):

| Event | lead | teammate |
|---|---|---|
| `PreToolUse` | 6 | 8 |
| `PostToolUse` | 6 | 7 |
| `Stop` | 6 | 0 |
| `SubagentStart` | 0 | 5 |
| `SubagentStop` | 0 | 4 |
| `TeammateIdle` | 0 | 2 |
| `UserPromptSubmit` | 4 | 0 |
| `SessionStart`, `SessionEnd` | 1 each | 0 |
| `TaskCreated`, `TaskCompleted`, `Notification` | 0 | 0 |

## Findings

### Hook input when a teammate calls a tool

A teammate's `PreToolUse` (alpha's `Bash` call, sanitised):

```json
{
 "session_id": "<session-id>",
 "transcript_path": "<projects>/<session-id>.jsonl",
 "cwd": "<repo>",
 "scratchpad_dir": "<scratchpad>",
 "prompt_id": "<prompt-id>",
 "permission_mode": "auto",
 "agent_id": "aalpha-<hex>",
 "agent_type": "alpha",
 "effort": {"level": "medium"},
 "model": "claude-sonnet-5-5",
 "context_window": "<object>",
 "hook_event_name": "PreToolUse",
 "tool_name": "Bash",
 "tool_input": {"command": "pwd && pwd > alpha.txt && cat alpha.txt", "description": "..."},
 "tool_use_id": "<tool-use-id>"
}
```

- **`agent_id` is the only marker.** The lead's tool calls carry no `agent_id` and no `agent_type`. A
  teammate's carry both. Its `agent_id` is `a<name>-<16 hex>`.
- **`agent_type` is the teammate's name, not its type.** `beta` was spawned with
  `subagent_type: "spike-writer"` (logged in the lead's `Agent` call input). Its hooks still said
  `"agent_type": "beta"`, and alpha's, from `general-purpose`, said `"alpha"`. A hook cannot tell a
  teammate's definition from its input.
- **No `teammate_name` or `team_name` on tool events.** They appear only on `TeammateIdle` (`"teammate_name":
  "alpha", "team_name": "session-<sid8>"`).
- **The rest is the lead's.** `session_id` and `transcript_path` are the lead's own on every teammate
  event. Only `SubagentStop` carries the teammate's own transcript, as `agent_transcript_path`
  (`<projects>/<session-id>/subagents/agent-aalpha-<hex>.jsonl`).
- **Hooks run inside the lead's process tree.** Every hook process, the lead's and the teammates',
  had the lead's claude process as its parent and the repo as its cwd.
- **A teammate can write files without `Write` or `Edit`.** alpha wrote `alpha.txt` with a shell
  redirect inside `Bash`, so the only `PreToolUse` for that write was a `Bash` call. A teammate guard
  (bosun-qcf.5) has to read Bash commands, not only `Write` and `Edit`.

### Which events fire for teammates

- **`PreToolUse` and `PostToolUse`: yes.** Each fired for every teammate tool call (`Bash`, `Write`,
  `SendMessage`), with `agent_id` set. One teammate `PostToolUse` is missing from the counts: the lead
  was stopped while gamma's `sleep 120` ran.
- **`Stop`: never for a teammate.** All six `Stop` events were the lead's. A teammate ending its turn
  fires `SubagentStop` (with `agent_id`) and then `TeammateIdle`. In this run, `TeammateIdle` came only
  after a teammate's first turn. Turns that handled the shutdown request fired `SubagentStop` only.
- **`SubagentStart` fires per message.** It fired when each teammate spawned and again when each
  received the shutdown message. That matches the hooks docs, which say it also fires "when an
  in-process teammate handles a new message".
- **The lead's `Stop` fires while teammates are still working.** The lead's first `Stop` came right
  after it spawned alpha and beta, before either had made a tool call. The lead then ended a turn with
  `gamma` mid-`sleep`. Every lead `Stop` input carries `background_tasks`, which lists the live
  teammates: `[{"id": "...", "type": "teammate", "status": "running", "description": "alpha writes
  pwd"}, ...]`. It was `[]` once alpha and beta had shut down. For the inbox hook, a lead `Stop` does
  not mean the lane is idle: it is idle only when `background_tasks` holds no running teammate.
- **Teammate messages wake the lead through `UserPromptSubmit`.** Each report a teammate sent arrived
  at the lead as a `UserPromptSubmit` whose `prompt` is
  `<agent-message from="alpha"> ... </agent-message>`, with no `agent_id`. The inbox hook drains the
  lane inbox on `UserPromptSubmit`, so it will drain on each teammate message as well as on an owner
  prompt.
- **`TaskCreated` and `TaskCompleted` did not fire.** The lead used no task list for this task (the
  hooks docs: `TaskCreated` needs the Task tools).

### Do teammates share the lead's cwd?

Yes. Both teammates' `pwd` printed the scratch repo's root, and they wrote `alpha.txt` and `beta.txt`
there. Every teammate hook input had `"cwd": "<repo>"`. The team config
(`~/.claude/teams/session-<sid8>/config.json`) listed the lead as `"cwd": "<repo>"`,
`"backendType": "in-process"`.

### Can a `--agents` definition be a teammate's type?

Yes. The lead spawned beta with `{"subagent_type": "spike-writer", "name": "beta"}`. The `Agent` tool
answered `"status": "teammate_spawned"`, the agent panel showed `@beta (spike-writer)`, and every reply
from beta began with `SPIKE-WRITER:`, as the definition's prompt asks. As noted above, hooks report
`agent_type` as `beta`, not `spike-writer`.

### What is left after the lead is stopped

While gamma was running `sleep 120`, its `Bash` call was a child of the lead's claude process (its own
process group, with `sleep` under it). The lead's MCP servers were its children too. Then the terminal
was closed (`tmux kill-server`, which sends SIGHUP to the lead). Five seconds later:

- `ps -p <lead>,<gamma bash>,<mcp children>`: none left. `ps -eo pid,ppid,cmd | grep "sleep 120"`:
  none.
- `ls /tmp/tmux-$(id -u)/ | grep -c swarm` -> `0`. In-process mode makes no `claude-swarm` tmux server.
  The only socket left was the spike's own tmux socket file, which was removed.
- `~/.claude/teams/session-<sid8>/` was gone: the team config was removed even though the lead did not
  exit through `/exit`. `SessionEnd` fired with `"reason": "other"`.
- `~/.claude/tasks/session-<sid8>/` stayed behind, empty. The agent-teams docs say task lists stay on
  disk until `cleanupPeriodDays` removes them.

So stopping a team lane's terminal ends the lead, its in-process teammates and their tool processes. It
leaves only an empty task folder under `~/.claude/tasks/`.

### What the orchestrator shows for the lead

Not checked: a scratch tmux session has no orchestrator status to read. It is checked when the
`claude-team` harness (bosun-qcf.4) lands in a real lane. The facts above bear on it: the lead's `Stop`
fires while teammates work, and the in-process panel shows each teammate with its own running
indicator (`◯ gamma ... 27s`) while the lead's prompt is empty.

## What this means for bosun

- **bosun-qcf.3 (inbox hook).** Treat a hook input with `agent_id` as a teammate. A teammate never
  claims the inbox or marks the lane busy. Teammates never fire `Stop`, so only the lead's `Stop`
  reaches the waiter, but that `Stop` must not count as idle while `background_tasks` lists a running
  teammate. A `UserPromptSubmit` whose prompt starts `<agent-message` is a teammate's report, not the
  owner's.
- **bosun-qcf.5 (teammate guard).** Key the guard on the presence of `agent_id`, not on `agent_type`
  (that is the teammate's free-form name). Check `Bash` commands as well as file tools: teammates write
  files from the shell.
- **bosun-qcf.4 (harness).** `--agents` plus `--settings` with the env var and `teammateMode:
  "in-process"` is enough to give the lead a teammate type of bosun's own. No `claude-swarm` server
  needs cleaning up, but `~/.claude/tasks/session-*` folders build up.

## Sources

- Hands-on run above, Claude Code 2.1.349 (`claude --version`).
- https://code.claude.com/docs/en/agent-teams (Enable agent teams; Use subagent definitions for
  teammates; Limitations; orphaned tmux sessions)
- https://code.claude.com/docs/en/hooks (Common input fields; SubagentStart; TeammateIdle;
  TaskCreated)
