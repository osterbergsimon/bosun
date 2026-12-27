# budget: a weekly usage ceiling for lanes

A Gate (`budget`, `docs/architecture.md`) that holds back new lanes when the account's weekly usage nears
a ceiling, and `bosun-budget`, which prints the same reading on one line. Off unless a machine turns it
on. Neither writes the settings or the usage feed; `bosun-budget --tell` ("Tell running lanes") also sends
messages and keeps a state file.

## Turn it on

1. Make the status line write the usage feed (below).
2. Write the settings, `~/.config/bosun/budget.toml`:

   ```toml
   ceiling = 80          # the machine's weekly ceiling, percent
   ```

3. Load the extension and add the gate in the machine config, `~/.config/bosun/config.toml`:

   ```toml
   gates = ["clean-checkout", "lane-cap", "budget"]

   [extensions]
   budget = { module = "bosun_budget", path = "~/code/bosun/extensions/budget" }

   [gate.budget]
   required = true       # a project's own file cannot remove the gate
   ```

4. Optional: put the program on PATH:
   `ln -s ~/code/bosun/extensions/budget/bosun-budget ~/.local/bin/bosun-budget`

## The usage feed

A file of one JSON object per line, appended by a status line command:

```json
{"ts": 1893456000, "session": 0.23, "weekly": 0.41, "session_reset": 1893463200, "weekly_reset": 1893888000}
```

`ts` and the two reset times are epoch seconds; `session` (the 5-hour window) and `weekly` are fractions,
0 to 1. The default path is `~/.claude/usage-history.jsonl`. A line is skipped when it lacks one of the five
numbers, when `session` or `weekly` is outside 0 to 1, when a time is not epoch seconds (milliseconds, say)
or when it lies too far ahead of the time of reading: a `weekly_reset` more than 8 days, a `session_reset`
or a `ts` more than 6 hours.

Claude Code gives a status line command these figures on stdin (`rate_limits`, percentages 0 to 100) for
subscription accounts, after a session's first response. A short one (needs `jq`), saved as an executable
file:

```sh
#!/bin/sh
jq -c '.rate_limits | select(.five_hour and .seven_day) | {
  ts: (now | floor),
  session: (.five_hour.used_percentage / 100), weekly: (.seven_day.used_percentage / 100),
  session_reset: .five_hour.resets_at, weekly_reset: .seven_day.resets_at}' >> ~/.claude/usage-history.jsonl
echo ok   # what the status line shows
```

and named in Claude Code's `~/.claude/settings.json`:

```json
{"statusLine": {"type": "command", "command": "~/.claude/usage-statusline.sh"}}
```

With a status line of your own, add the `jq` line to it (read stdin once, then pipe it to both). The file
only grows, and all of it is read at every check (about 0.6 s per 100,000 lines, 10 MB, on a desktop):
trim it when you like, keeping the recent lines.

## The reading

The whole feed is read. The samples that count are those of the newest `weekly_reset` and, of those, the
ones of the newest `session_reset`; reset times jitter, so one up to 10 minutes before the newest is the
same window. The highest `weekly` and `session` among them is the reading. Within one window usage only
rises, so an idle session can only report too little, and a session from before an extra reset carries
older reset times and is left out. A window whose newest reset time has passed reads 0. The reading's age is
that of the newest sample that counted; an old reading still counts, as a lower bound.

One account per feed: two accounts writing one file would mix.

## The steps

| Step | From (weekly usage) | Lanes held back |
|---|---|---|
| 0 `ok` | | none |
| 2 `no-new-work` | ceiling − `margin_new` (7) | every role but `reviewer` and `design-reviewer`, so finished work can drain |
| 4 `stop` | ceiling − `margin_stop` (4) | every role |

A held lane is deferred (`bosun lane open` exits 3, retry after 300 s); the reason names the reading, its
age, the ceiling and the step. With no settings, unreadable settings or no usage sample the lane is denied,
with what is missing. A lane whose harness (its `--model`, else its tier's) is not listed in `harnesses`
passes. The 5-hour window is shown, never a reason to hold a lane.

The gate runs when a lane is opened. It does not stop running lanes (`bosun-budget --tell` asks them to,
below), and `lane restart` and `coordinator start` run no gates.

## Settings

One file outside every repo: `~/.config/bosun/budget.toml` (under `$XDG_CONFIG_HOME` when set), or the
file `$BOSUN_BUDGET_CONFIG` names. It is read at every check. The coordinator edits it only on the owner's
typed word.

```toml
ceiling = 80                               # required: the machine's weekly ceiling, percent
margin_new = 7                             # "no new work" this many points under the ceiling
margin_stop = 4                            # "stop" this many points under it; not more than margin_new
feed = "~/.claude/usage-history.jsonl"
harnesses = ["claude", "claude-team"]      # whose lanes the budget holds

[projects]                                 # a project's own ceiling, by its bosun name
orchard = 60

[override]                                 # optional; ignored once `until` has passed
until = 2030-01-31T18:00:00Z               # no offset means local time
note = "no wind down until 98% today"      # the owner's words
ceiling = 100                              # replaces every ceiling, the projects' too
margin_new = 2                             # margin_new and margin_stop are optional here as well
margin_stop = 2
```

A percent is a whole number. An unknown key or a wrong value is an error, never skipped.

## bosun-budget

```
$ bosun-budget --project orchard
main weekly=41 window=23 ceiling=60 step=0 none window_step=0
$ bosun-budget --steps
main ceiling=80 margins=7/4 no-new-work=73 stop=76
$ bosun-budget            # the feed gave no reading
main unknown (the usage feed gave no reading)
```

The lines match lane-control's `budget-state`, so checks and automations that parse it keep working: the
budget is named `main`, and the stdout/stderr split and exit codes are the same (exit 0 for a reading and
for "unknown", which is on stdout; exit 2, a line on stderr and nothing on stdout, when there are no
settings or they are wrong; `--steps` needs no reading). The differences that remain:

- two steps, not four: `step` is 0 `none`, 2 `no-new-work` or 4 `stop` (1 and 3 never occur), and
  `--steps` lists `margins=<new>/<stop>` with `no-new-work=` and `stop=` only;
- `window_step` is always 0;
- no `--mark`, no `unmetered` line, and one budget only.

The figures are whole percents. Without `--project` the machine's ceiling counts. `--tell` keeps exit 1 for
a failure, with the reason on stderr.

## Tell running lanes

`bosun-budget --tell` reads the reading as the gate does. For every registered project (or `--project P`)
whose weekly usage is at its stop step it sends, through `bosun` commands only:

1. to each open lane with a terminal, of every role, whose harness is in `harnesses`
   (`bosun lane send`): commit and push your work, write your report with status `blocked`, stop, start no
   new work. A lane whose report has been taken (phase `reported`) or that is `merged` is left alone until
   a send puts it back to work, and so is one whose agent has exited (status `exited`). One that wrote a report `lane wait` has not yet taken is asked to write it
   again with one added line under `## Notes`, so it still counts (on another machine an identical text would
   not be taken);
2. to the project's coordinator (`bosun coordinator send`): lanes were told to push and stop; write your
   handover, open no lanes, and wait. A coordinator whose agent has exited is skipped, as a lane is.

With no project at the stop step it prints one line and exits 0. It asks; it stops nothing itself. The
personas follow a message whose inbox header says it is from `the program bosun-budget`, or that opens
`Automatic message from bosun-budget:` as both texts above do (a typed message has no header), but only for
that step: a lane pushes, reports and stops; the coordinator writes its handover, opens no lanes and waits.
Neither form proves who sent it, so it orders nothing else (`personas/builder.md`).

A lane's harness is its `--model`'s, else its tier's, as for the gate; one that cannot be told counts.

Each lane and coordinator is told once per usage window: a new weekly or 5-hour reset time (more than 10
minutes off) allows one more message, so while usage stays at the stop step they hear it again about every
5 hours. A lane opened later, or one that got a new terminal, is told at the next run. What was sent is kept
in `$XDG_STATE_HOME/bosun/budget-tell.json` (else `~/.local/state/bosun/`), with a lock file beside it;
deleting it sends everything again.

Each target is recorded before its send and taken out again if the send fails; one that cannot be recorded
is not sent to.

`--dry-run` prints what would be sent, and sends and writes nothing. A send that fails, or a project whose
lanes cannot be listed, is one line on stderr; the others still go, the exit is 1, and the next run tries
again. No reading or no settings: exit 1, nothing sent.

The sends carry `--from bosun-budget`, so an inbox lane reads them as from `the program bosun-budget`,
never the owner; the text says it is automatic too (a typed message has no header). Each send waits 60 s for
an inbox to take it; a message bosun could neither confirm nor take back counts as told.

### Run it every 5 minutes

Nothing installs this. The units in `systemd/` run `~/.local/bin/bosun-budget --tell` (step 4 above) with
`bosun` on their `PATH`. From the bosun checkout:

```sh
mkdir -p ~/.config/systemd/user
cp -f extensions/budget/systemd/bosun-budget-tell.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now bosun-budget-tell.timer
loginctl enable-linger "$USER"                  # keep the timer running after logout, as lanes do
journalctl --user -u bosun-budget-tell -n 20     # what it did
```

The service does not see your shell's `BOSUN_BUDGET_CONFIG` or `XDG_*` variables: add any you set with
`systemctl --user edit bosun-budget-tell.service`. To remove it:

```sh
systemctl --user disable --now bosun-budget-tell.timer
rm -f ~/.config/systemd/user/bosun-budget-tell.service ~/.config/systemd/user/bosun-budget-tell.timer
systemctl --user daemon-reload
```
