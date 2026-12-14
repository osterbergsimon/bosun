#!/usr/bin/env bash
# `orca-ide serve`, with pairing links kept out of its log: every start prints a new one. Get a link with
# `box pair` (or `orca-ide pair` on a box without a container). Arguments go to `orca-ide serve`.
set -eu
. "$(dirname "$(readlink -f "$0")")/redact.sh"
# Link bosun's skills for the agent; again on each start, so a newer image's skills are picked up.
bosun install >/dev/null 2>&1 || echo "box: warning: \`bosun install\` failed; run it to see why" >&2
# exec, so signals reach the server and not a shell in front of it.
exec orca-ide serve "$@" > >(redact -u) 2>&1
