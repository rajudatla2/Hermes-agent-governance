# Hermes Agent Governance

**A capability registry + runtime hook enforcement layer for [Hermes](https://hermes-agent.nousresearch.com) agents.**

Declare WHO each agent is and WHAT governed actions it may take in one file, and
enforce it at runtime — *before* a tool call executes. No model cooperation
required: an out-of-role tool call is hard-blocked by a `pre_tool_call` hook, and
every agent is reminded of its own lane each turn by a `pre_llm_call` hook.

```
   agent wants to run a tool
            │
            ▼
   pre_tool_call ──►  role-guard.py  ──►  is this capability granted to this role?
                                          ├─ not governed ........... ALLOW
                                          ├─ granted (+ gate ok) ..... ALLOW
                                          └─ not granted ............. BLOCK (or log, in shakedown)
```

It is **portable**: copy this directory onto any Hermes machine, edit one YAML
file for your agents, run the installer, and wire each agent's config. The
enforcement runtime is **stdlib-only Python** — no extra dependencies on the
agents themselves.

> New here? Read [`docs/HOW-IT-WORKS.md`](docs/HOW-IT-WORKS.md) for the full mental
> model, or [`docs/MANUAL-SETUP.md`](docs/MANUAL-SETUP.md) to wire everything by
> hand without the helper scripts.

---

## Why

Multi-agent setups drift. A "manager" agent starts editing code; a "reviewer"
agent pushes to `main`; a research agent reaches into production. Prompt
instructions alone don't hold — the model can always be talked out of them.

This puts the boundary **below** the model: a deterministic hook decides, per
tool call, whether the action is in the agent's declared lane. The decision is
driven entirely by a human-edited registry, so changing what an agent may do is a
config edit, not a code change.

---

## Quickstart

Prereqs: Python 3, and PyYAML for the build step (`pip install pyyaml`). The
runtime hooks need only the stdlib.

```bash
# 1. Create your policy from the shipped templates
cp registry.example.yaml      registry.yaml
cp capabilities.example.yaml  capabilities.yaml
#    edit registry.yaml: define each agent's role, grants, and denies

# 2. Validate + compile (writes compiled.json, the artifact the hooks read)
./install.sh

# 3. Wire one or more agents (adds the two hooks + hooks_auto_accept to their config)
./install.sh --wire /path/to/agents/alice/config.yaml
#    or many at once:
./install.sh --wire-glob '/path/to/agents/*/config.yaml'

# 4. Prove it works without touching a live daemon, then reload that agent's gateway
python3 test-registry.py
```

`registry.yaml`, `capabilities.yaml`, and `compiled.json` are git-ignored on
purpose — they describe *your* instance. Only the `*.example.yaml` templates are
tracked.

---

## Layout

| Path | Role |
|------|------|
| `registry.yaml`                  | WHO each agent is + WHICH capabilities they hold (per-instance; you create it) |
| `capabilities.yaml`              | taxonomy of governed actions + tool/arg matchers (you create it; usually shared across agents) |
| `*.example.yaml`                 | starter templates for the two files above |
| `compiled.json`                  | build artifact the runtime hooks read (stdlib-only; produced by the validator) |
| `bin/_engine.py`                 | shared decision engine (map tool→capability, grants, gates, audit, reminder text) |
| `bin/role-guard.py`              | `pre_tool_call` enforcer (stdin JSON → `{"decision":"block",...}` or `{}`) |
| `bin/role-reminder.py`           | `pre_llm_call` injector (→ `{"context": "...role + allowed/forbidden..."}`) |
| `bin/registry-validate.py`       | lints the YAML + compiles to `compiled.json` (needs PyYAML; build-time only) |
| `bin/wire-governance-hooks.py`   | adds the two hooks to an agent's `config.yaml` (idempotent, format-preserving) |
| `bin/check-new-agent-governance.py` | new-agent activation gate (registry entry + hooks + role resolution) |
| `bin/audit-summary.py`           | summarize the audit log for tuning |
| `bin/package-bundle.py`          | build a portable zip of this setup |
| `bin/extra-reminder.example.py`  | optional template for a project-specific extra reminder hook |
| `audit/blocked.log`              | jsonl: every block / gate-unmet / report_only event (git-ignored) |
| `state/<role>/<session>.<gate>`  | per-session gate markers (git-ignored) |
| `test-registry.py`               | self-contained proof matrix (run after any change) |

---

## Decision model

1. Map the tool call to the **first** capability whose matchers match
   (`capabilities.yaml`, order matters).
2. No governed capability matched → **ALLOW** (benign; agents stay usable).
3. Matched a capability the agent **was granted** → **ALLOW**
   (unless it is *gated* and the gate is unmet this session, or its configured
   external readiness gate is non-green → BLOCK).
4. Matched a capability **not granted** → **BLOCK** (or ALLOW + log, if the
   agent's posture is `report_only`). The block reason tells the agent to report
   back to the requestor and notes that an admin can amend the registry.

Gate-setting capabilities (e.g. a `consult` step) record a per-session marker
when they run, which satisfies *gated* capabilities (e.g. `codebase_research`)
within a TTL. See [`docs/HOW-IT-WORKS.md`](docs/HOW-IT-WORKS.md) for the details.

An `external_gate` is different: it executes an admin-configured JSON CLI with
no shell immediately before every matching tool call. It derives the readiness
status path from `SF_CIP_READINESS_ROOT` and a work item supplied as a structured
tool field, extracted from the current governed wrapper command, or provided by
the `SF_CIP_WORK_ITEM_ID` compatibility fallback. It requires the returned
function, work item, environment, and governed executor to match and blocks on
timeout, missing state, invalid JSON, or a non-green result. This is suitable for
binding mutating Ops capabilities to the local Software Factory readiness gate.

---

## New-agent activation gate

A new Hermes agent is **not** governed just because its folder/config exists. It
must be in the registry, wired to the hooks, and resolvable as a known role at
runtime. Before activating one:

1. Add an `agents.<role>` entry to `registry.yaml` with a narrow `description`,
   `grant`, `deny`, and an initial `on_unauthorized`. Use `report_only` during
   matcher shakedown.
2. `python3 bin/registry-validate.py` so `compiled.json` includes the role.
3. Wire the config: `python3 bin/wire-governance-hooks.py <agent-home>/config.yaml`
4. Set `HERMES_AGENT_ROLE=<role>` in the agent's service environment (preferred —
   avoids accidentally resolving to `unknown`).
5. Run the static check:
   `python3 bin/check-new-agent-governance.py --agent-id <id> --role <role> --strict`
6. Then run the one-shot proof in **Verification** below.

The check prints a starter registry entry when the role is missing, verifies
`compiled.json`, verifies the two hooks + `hooks_auto_accept: true` in the config,
and confirms the role resolves via `HERMES_AGENT_ROLE` or the `HERMES_HOME`
fallback.

---

## Granting / changing a capability (no code change)

1. Edit `registry.yaml` (add the capability under the agent's `grant`, or adjust `deny`).
2. `python3 bin/registry-validate.py`   # validates + recompiles `compiled.json`
3. Reload that agent's gateway so it picks up the change.

## Adding a new governed capability

1. Add it to `capabilities.yaml` with matchers + `deny_message` (and a `gate` if needed).
2. Grant it to whichever agents should hold it in `registry.yaml`.
3. Validate + reload as above. Add a case to `test-registry.py`.

---

## Wiring an agent

In the agent's `config.yaml`:

```yaml
hooks:
  pre_tool_call:
  - matcher: "write_file|patch|read_file|search_files|terminal"
    command: "/path/to/agent-governance/bin/role-guard.py"
    timeout: 10
  pre_llm_call:
  - command: "/path/to/agent-governance/bin/role-reminder.py"
    timeout: 10
hooks_auto_accept: true     # REQUIRED for gateway/systemd (non-TTY) agents
```

Role is taken from `HERMES_AGENT_ROLE`, else derived from the `HERMES_HOME`
directory name. `bin/wire-governance-hooks.py` adds this block for you.

---

## Verification

After installing or changing policy:

1. `python3 bin/registry-validate.py`
2. `python3 test-registry.py`  (full local decision matrix — no live daemon)
3. Confirm each wired agent sees the hooks:
   `HERMES_HOME=<agent home> hermes hooks list`
   `HERMES_HOME=<agent home> hermes hooks doctor`
4. Prove enforcement with a fresh one-shot under that agent home:
   `HERMES_HOME=<agent home> HERMES_ACCEPT_HOOKS=1 hermes chat -q '<forbidden task>'`
5. Only then reload the gateway. For systemd `--user` services:
   ```bash
   export XDG_RUNTIME_DIR=/run/user/$(id -u)
   export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u)/bus
   systemctl --user restart hermes-gateway-<agent>.service
   ```

Config edits do **not** hot-reload into a running daemon — always reload.

---

## Porting / packaging

`bin/package-bundle.py` creates `dist/hermes-agent-governance-<timestamp>.zip`
plus a `.sha256`. The archive includes source, examples, installer, wiring helper,
and tests, and **excludes** runtime state, audit logs, and caches — so it never
ships one instance's private policy or session data.

---

## Rollout posture

- `defaults.on_unauthorized: block` hard-vetoes out-of-role calls.
- New / unvalidated agents can run `report_only` (warn + log, don't block) while
  you tune their matchers against real audit data, then flip to `block`.
- `bin/audit-summary.py` surfaces which `report_only` capabilities are tripping
  (candidates to grant or flip) and which blocks are firing.

## Fail-safe

The hooks **fail open**: if `compiled.json` is missing or unreadable, they allow
the call rather than brick the agent. A broken registry stops *enforcing* until
fixed — it never stops the agent from working. Run the validator in CI /
pre-commit to catch breakage early.

For a dedicated enforcement host, set `HERMES_GOVERNANCE_FAIL_CLOSED=1`. With
that setting, invalid hook input or an unavailable compiled policy blocks tool
execution. A configured `external_gate` always fails closed for its matching
capability regardless of the role's `report_only` posture; unrelated read-only
capabilities remain available while the readiness CLI itself is unavailable.

---

## License

MIT — see [LICENSE](LICENSE).
