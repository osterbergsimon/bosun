# bosun-herdr

The `Orchestrator` port over `hc` (herdr-core). Capabilities: `parent_child`,
`labels`, `persona_templates`, `remote`, `ui`.

    registry.load_extension("bosun_herdr", path="adapters/herdr")
    registry.create("Orchestrator", "herdr")

- `spawn` -> `hc run --bg --json --name N --cwd C --label k=v... [--on M] [--parent P] --keep (TEMPLATE [TASK] | -- ARGV...)`
- `send` -> `hc send`; `stop` -> `hc kill`; `list` -> `hc ls --json` + `hc get --json` per terminal
  (ls omits labels), kept when any `bosun.*` label is set.
- `next_event` -> `hc wait --children any --json`, then a diff of the lane terminals (see the class docstring).
- `install_persona` -> `~/.config/herdr-core/templates/bosun-<role>-<tier>.md`.

hc limits: no env flag (env is applied via `env K=V`, refused with a template); a plain launch cannot carry a
first message, so the task is sent after `hc wait` for readiness; `spec.files` is not placed.
Integration test: `BOSUN_HERDR_IT=1 python -m unittest tests.test_herdr_orchestrator` (spawns `sleep`, kills it).
