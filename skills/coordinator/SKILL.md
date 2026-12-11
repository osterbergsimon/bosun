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
   are in, else ask. A repo that is not listed needs `bosun project init --key <KEY>`: ask the owner for
   the key, then tell them to commit the files it names before any lane.
2. **Is one running?** `bosun lane list --project <project>`. The row with role `coordinator` is it.
3. **None listed, or its status is `exited`:** `bosun coordinator start <project>` (add `--tier` only when
   the owner names one). It resumes from the project's memories by itself.
4. **One is running:** do not start another. Say its lane id, address and status. If the status is
   `unknown`, bosun cannot tell whether it is alive: say so, and do not stop it on your own.
5. **A message in the arguments:** `bosun coordinator send <project> "<the owner's words>"`, word for word.
6. **Report** in one or two lines: started or already running, and where.

- A warning or error from `bosun` goes to the owner as printed, with what it asks of them. A folder-trust
  prompt is theirs to answer; `bosun doctor` shows what is wrong.
- `bosun coordinator stop <project>` only when the owner asks for it.
