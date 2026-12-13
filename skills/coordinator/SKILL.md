---
name: coordinator
description: Start or resume the bosun coordinator of a project, or pass it a message. For the owner to type as /coordinator <project>.
argument-hint: <project> [message]
disable-model-invocation: true
---

# /coordinator

The owner wants the coordinator of the project in the arguments. You start it or talk to it with `bosun`;
you do not become it, and you do none of its work.

1. **Which project.** `bosun project list`. With no project in the arguments, take the one whose repo you
   are in, else ask. A repo that is not listed is not set up: read `INSTALL.md` in the bosun checkout and
   follow it, from step 2. When it leaves the owner nothing to commit, push or run for beads, go on here
   with the name it registered, any message included; else stop where it says. The file is here:
   ```sh
   echo "$(dirname "$(dirname "$(realpath "$(command -v bosun)")")")/INSTALL.md"
   ```
2. **Is one running?** `bosun lane list --project <project>`. The row with role `coordinator` is it.
3. **None listed, or its status is `exited`:** `bosun coordinator start <project>` (add `--tier` only when
   the owner names one). It resumes from the project's memories by itself.
4. **Its status is `unknown`:** if `lane list` warned `orchestrator list` or `no live status`, bosun could
   not ask: say so, and start nothing. Without such a warning the orchestrator no longer has it (a crash
   or a reboot): run `bosun coordinator start <project>`, which refuses if one is still live.
5. **Any other status:** it is running; do not start another. Say its lane id, address and status.
6. **A message in the arguments:** pass the owner's words, word for word, in a quoted heredoc, so the
   shell runs none of their backticks or `$(...)`:
   ```sh
   bosun coordinator send <project> "$(cat <<'EOF'
   <the owner's words>
   EOF
   )"
   ```
7. **Report** in one or two lines: started or already running, and where.

- A warning or error from `bosun` goes to the owner as printed, with what it asks of them. A folder-trust
  prompt is theirs to answer; `bosun doctor` shows what is wrong.
- `bosun coordinator stop <project>` only when the owner asks for it.
