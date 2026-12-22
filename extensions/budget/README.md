# budget: a weekly usage ceiling for lanes

A Gate (`budget`, `docs/architecture.md`) that holds back new lanes when the account's weekly usage nears
a ceiling, and `bosun-budget`, which prints the same reading on one line. Off unless a machine turns it
on. Both only read: bosun never writes the settings or the usage feed.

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

The gate runs when a lane is opened. It does not stop running lanes, and `lane restart` and
`coordinator start` run no gates.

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
weekly=41 window=23 ceiling=60 step=0 ok window_step=0
$ bosun-budget --steps
ceiling=80 margins=7/4 no-new-work=73 stop=76
```

The figures are whole percents; `step` is 0, 2 or 4 as above and `window_step` is always 0. Without
`--project` the machine's ceiling counts. When it cannot tell (no settings, no sample) it prints why on
stderr and exits 1.
