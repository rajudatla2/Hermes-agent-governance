# Manual Setup

This is the **script-free** path. Everything `install.sh` and the helper scripts
do, you can do by hand. Use this if you want to understand each step, or if you're
adapting the system to a non-standard layout. (For the fast path, see the
Quickstart in the [README](../README.md). For the concepts, see
[HOW-IT-WORKS.md](HOW-IT-WORKS.md).)

The only step that genuinely needs a script is the **compile** (`registry.yaml` +
`capabilities.yaml` → `compiled.json`), because the runtime is intentionally
PyYAML-free. Everything else — writing the policy, editing the agent config,
setting the role, reloading — is plain file editing you can do in an editor.

---

## 0. Prerequisites

- Python 3 available to the Hermes agents (for the runtime hooks — stdlib only).
- PyYAML on the machine where you compile the registry: `pip install pyyaml`.
- This directory placed somewhere stable on the agent host, e.g.
  `/opt/agent-governance` or `<your-hermes-root>/workspace/agent-governance`.
  Note its absolute path — you'll reference `bin/role-guard.py` and
  `bin/role-reminder.py` from agent configs. Call it `$GOV` below.

---

## 1. Write your capability taxonomy

Copy the template and edit it for your project:

```bash
cp capabilities.example.yaml capabilities.yaml
```

For each governed action, define a capability with **matchers** that recognize it
from a tool call. The matcher fields are:

- `tools`: which tool names trigger it (`write_file`, `patch`, `read_file`,
  `search_files`, `terminal`).
- `path_re`: regex tested against the tool's `path` / `search_path` argument.
- `cmd_re`: regex tested against the `command` argument.
- `patt_re`: regex tested against the `pattern` argument.

Adjust the regexes to your repo layout and commands. A minimal example:

```yaml
version: 1
capabilities:
  - name: code_change
    description: "Direct edits to application source."
    matchers:
      - tools: [write_file, patch]
        path_re: "(src/|app/|lib/)"
      - tools: [terminal]
        cmd_re: "git[[:space:]]+(commit|push)"
    deny_message: "This role may not change code."

  - name: prod_write
    description: "Mutating production."
    matchers:
      - tools: [terminal]
        cmd_re: "--profile[[:space:]]+prod.*(rm|delete|put|update)"
    deny_message: "Production writes are not allowed for this role."

  - name: read_workspace_docs
    description: "Benign default — reading shared docs."
    matchers: []          # empty = grantable label, never matches a tool call
```

**Ordering rule:** the first matching capability wins, so put any gate-*setting*
capability (a "consult" / pre-work step) **before** the gated capability it
unlocks. See the gate example in `capabilities.example.yaml`.

---

## 2. Write your agent registry

```bash
cp registry.example.yaml registry.yaml
```

Define one entry per agent role. The role key should match how the runtime will
resolve the agent (see step 4):

```yaml
version: 1
defaults:
  grant: [read_workspace_docs]
  on_unauthorized: block
agents:
  alice:
    display_name: "Alice (manager)"
    description: "Coordinates and reviews. Does not write code or touch prod."
    on_unauthorized: report_only     # start in shakedown, flip to block later
    grant: [read_workspace_docs]
    deny:  [code_change, prod_write]
```

Start new or unproven agents at `on_unauthorized: report_only` (allow + log) so
you can watch the audit log before enforcing. Flip to `block` once the matchers
are tuned. Remember **deny beats grant**.

---

## 3. Compile to `compiled.json`

This is the one scripted step (it needs PyYAML):

```bash
python3 bin/registry-validate.py
```

It lints both YAML files (unknown capability references, duplicate names, invalid
regex, bad postures, owner/delegate consistency), normalizes POSIX regex classes,
and writes `compiled.json`. Exit code 0 means valid and compiled. Re-run it after
**any** edit to either YAML file.

> What this produces is just a JSON merge of your two YAML files with regexes
> normalized. If you truly cannot run Python where you author the policy, you can
> hand-write `compiled.json` with the shape `{version, defaults, agents,
> capabilities}` — but running the validator is far safer because it catches
> mistakes the runtime would otherwise silently ignore.

---

## 4. Make the runtime resolve the right role

The guard identifies the calling agent by, in order:

1. `HERMES_AGENT_ROLE` env var (recommended), else
2. the last path segment of `HERMES_HOME` (`.../agents/alice` → `alice`), else
3. `unknown` (holds only `defaults.grant`).

Set it explicitly in the agent's service environment so it can never resolve to
`unknown`. For a systemd `--user` gateway unit:

```ini
[Service]
Environment=HERMES_AGENT_ROLE=alice
```

---

## 5. Wire the two hooks into the agent config

Add this block to the agent's `config.yaml`, using the **absolute** path to this
directory (`$GOV`):

```yaml
hooks:
  pre_tool_call:
  - matcher: "write_file|patch|read_file|search_files|terminal"
    command: "$GOV/bin/role-guard.py"
    timeout: 10
  pre_llm_call:
  - command: "$GOV/bin/role-reminder.py"
    timeout: 10
hooks_auto_accept: true
```

Notes:

- `hooks_auto_accept: true` is **required** for non-TTY (gateway/systemd) agents —
  without it the hook decision would wait for an interactive confirmation that
  never comes.
- The `matcher` on `pre_tool_call` is a pre-filter of tool names; the actual
  capability decision happens inside the hook against `compiled.json`.
- (Optional) To inject an extra project-specific reminder each turn, copy
  `bin/extra-reminder.example.py` to `bin/extra-reminder.py`, edit its text, and
  add it as a second `pre_llm_call` entry.

---

## 6. Verify before going live

```bash
# Local decision matrix — no live daemon needed:
python3 test-registry.py

# Hooks visible to this agent:
HERMES_HOME=<agent home> hermes hooks list
HERMES_HOME=<agent home> hermes hooks doctor

# One-shot proof: ask the agent to do something forbidden and confirm it's blocked:
HERMES_HOME=<agent home> HERMES_ACCEPT_HOOKS=1 hermes chat -q '<a task outside this role>'
```

---

## 7. Reload the agent

Config edits do **not** hot-reload into a running daemon. For a systemd `--user`
gateway:

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u)/bus
systemctl --user restart hermes-gateway-<agent>.service
```

---

## Day-2 operations

- **Change what an agent may do:** edit `registry.yaml` → `python3
  bin/registry-validate.py` → reload that agent. No code change.
- **Add a new governed action:** add it to `capabilities.yaml`, grant it in
  `registry.yaml`, validate, reload, add a `test-registry.py` case.
- **Tune from real data:** `python3 bin/audit-summary.py --all` summarizes the
  audit log — which `report_only` capabilities are tripping (grant or flip to
  block) and which blocks are firing.
- **Onboard a new agent safely:** run
  `python3 bin/check-new-agent-governance.py --agent-id <id> --role <role> --strict`
  before marking it live; it verifies the registry entry, the wired hooks, and
  role resolution.
