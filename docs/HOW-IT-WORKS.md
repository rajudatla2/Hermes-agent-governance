# How It Works

This document explains the whole system conceptually. You can read it end to end
without opening any script — by the end you'll understand exactly what decision is
made on every tool call and why.

---

## The two hooks

Hermes lets you attach **hooks** to an agent: small programs that run at fixed
points in the agent loop. This system uses two of them.

### 1. `pre_tool_call` → `role-guard.py` (the enforcer)

Runs **immediately before any tool call executes**. Hermes passes the hook a JSON
payload on stdin describing the call:

```json
{
  "hook_event_name": "pre_tool_call",
  "tool_name": "patch",
  "tool_input": { "path": "src/auth.ts" },
  "session_id": "abc123"
}
```

The hook prints a JSON decision on stdout:

- `{}` (empty) → **allow** the tool call to proceed.
- `{"decision": "block", "reason": "..."}` → **veto** it. The tool never runs;
  the `reason` is shown to the agent.

Because this is enforced *below* the model, the agent cannot argue its way past
it. This is the hard authorization layer.

### 2. `pre_llm_call` → `role-reminder.py` (the reminder)

Runs **before each turn's LLM call**. It returns `{"context": "..."}` which Hermes
prepends to the agent's input. The text states the agent's role, what it is
allowed to do, what it is forbidden to do, and any gated capabilities — generated
straight from the registry, so the reminder can never drift from what the guard
actually enforces. This is a *soft* layer: it improves cooperation, but the guard
is what guarantees the boundary.

---

## The two policy files

### `registry.yaml` — WHO + WHAT (per instance)

Maps each agent's **role** to the capabilities it holds. Example shape:

```yaml
version: 1
defaults:
  grant: [read_workspace_docs]      # everyone gets these
  on_unauthorized: block            # default posture if an agent doesn't set one
agents:
  alice:
    display_name: "Alice (manager)"
    description: "Coordinates work; does not write code."
    on_unauthorized: block
    grant:   [escalation, read_workspace_docs]
    deny:    [code_change, prod_write, merge_main]
```

Fields per agent:

| Field | Meaning |
|-------|---------|
| `display_name` / `description` | used in the role-reminder text |
| `on_unauthorized` | `block` (hard veto) or `report_only` (allow + log) |
| `grant` | capabilities this agent may use |
| `deny` | capabilities explicitly forbidden (also shown in the reminder; **deny wins** over grant) |
| `owns` | (optional) capabilities this agent is the sole executor of |
| `delegate` | (optional) `capability → target-agent` routing for delegate-first workflows |

### `capabilities.yaml` — the taxonomy (usually shared)

Defines each governed action and how to **recognize** it from a tool call:

```yaml
capabilities:
  - name: code_change
    description: "Direct code changes to application source."
    matchers:
      - tools: [write_file, patch]
        path_re: "(src/|app/|lib/)"
      - tools: [terminal]
        cmd_re: "(sed[[:space:]]+-i|git[[:space:]]+(commit|push))"
    deny_message: "Direct code changes are prohibited for this role."
```

A **matcher** matches when the tool name is in its `tools` list **and** every
regex field present also matches the corresponding argument:

| Field | Matched against |
|-------|-----------------|
| `path_re` | `tool_input.path` or `tool_input.search_path` |
| `cmd_re`  | `tool_input.command` |
| `patt_re` | `tool_input.pattern` |

Regexes are case-insensitive. POSIX classes like `[[:space:]]` are normalized to
Python equivalents at compile time, so you can write them naturally. A matcher
with `tools` only (no regex) matches on the tool name alone; a capability with an
empty `matchers: []` (like `escalation`) never matches a tool call and exists only
as a grantable label / reminder.

---

## The decision, step by step

For each tool call, the engine does this:

```
1. capability = first capability (in file order) whose matchers match the call
2. if capability is None:                       ALLOW   (benign — not governed)
3. effective_grants = defaults.grant + agent.grant − agent.deny
4. if capability in effective_grants:
       if capability is GATED and gate is stale: BLOCK   (precondition not met)
       else:                                      ALLOW   (and set a gate if it provides one)
5. else (not granted):
       posture == block       -> BLOCK
       posture == report_only -> ALLOW, but write an audit record
```

Two consequences worth internalizing:

- **Order matters in `capabilities.yaml`.** The first matching capability wins. Put
  gate-*setting* capabilities before the gated ones so a "consult" call is
  recognized as `consult` rather than as `codebase_research`.
- **`deny` always beats `grant`.** If a capability is in both lists for an agent,
  it is denied.

---

## Gates (do-the-work-first preconditions)

Some capabilities should only be allowed *after* the agent has done something
first. Example: let an agent read the codebase only after it has run an approved
"consult / understand the system" step in the same session.

You model this with a **gate**:

```yaml
- name: consult
  sets_gate: consult_done           # running this records a session marker
  matchers: [...]

- name: codebase_research
  gate: { name: consult_done, ttl_seconds: 7200 }   # requires a fresh marker
  matchers: [...]
```

- When a granted `sets_gate` capability runs and is allowed, the engine writes a
  marker file at `state/<role>/<session>.<gate>` containing a timestamp.
- A `gate`d capability is allowed only if a matching marker exists **and** is
  within `ttl_seconds`. Otherwise it blocks with the capability's `deny_message`.
- Markers are per **session** — a new session starts with no gates, so the
  precondition must be satisfied again. This is why research is allowed right
  after a consult in the same session, but blocked in a fresh one.

### External readiness gates

A governed capability can also execute an external, machine-readable gate on
every call:

```yaml
external_gate:
  executable: /home/raju/.local/bin/sf-cip
  argv: [readiness, gate, --status, "{status_path}", --function, "{function}", --environment, "{environment}", --executor-ref, "{executor_ref}", --json]
  work_item_env: SF_CIP_WORK_ITEM_ID
  status_root_env: SF_CIP_READINESS_ROOT
  work_item_fields: [work_item_id]
  work_item_re: "--work-item[[:space:]]+([A-Za-z0-9][A-Za-z0-9._-]*)"
  status_filename: factory-readiness-status.json
  function: ops
  environment: staging
  executor_ref: ops-wrapper:staging-change
  timeout_seconds: 10
```

The runtime does not use a shell. It accepts only a simple work-item identifier
from a structured field, the configured command capture, or the environment
fallback; constructs the status path below the configured root; executes the
absolute binary; and requires exit code zero plus JSON `ok: true`. The returned
function, work-item identifier, environment, and governed executor must match the
request. Missing input, path escape, timeout, executable failure, malformed JSON,
or a red result blocks the tool call.

---

## Roles at runtime

The guard needs to know which agent is calling. It resolves the role as:

1. `HERMES_AGENT_ROLE` environment variable, if set — **recommended**, explicit,
   never drifts.
2. Otherwise the last path segment of `HERMES_HOME`
   (`.../agents/alice` → `alice`).
3. Otherwise `unknown`.

An `unknown` role (or any role not in the registry) holds only the
`defaults.grant` capabilities — so governed actions are blocked by default. A new
agent that hasn't been added to the registry is therefore *fail-safe*: it can do
benign things but not governed ones.

---

## The audit log

Every block, gate-miss, and `report_only` allow is appended as one JSON line to
`audit/blocked.log`:

```json
{"ts": 1700000000, "role": "alice", "event": "blocked",
 "capability": "code_change", "tool": "patch",
 "args": {"path": "src/auth.ts"}, "session": "abc123"}
```

`bin/audit-summary.py` rolls this up per role/capability so you can see which
`report_only` capabilities are tripping (candidates to grant, or to flip to
`block`) and which blocks are firing as intended. Tool arguments are trimmed to
200 characters per field.

---

## Build vs runtime (why `compiled.json` exists)

The hooks must run with **zero dependencies** beyond the Python that Hermes
already ships — no PyYAML at runtime. So there are two phases:

- **Build:** `bin/registry-validate.py` reads the YAML (needs PyYAML), lints it
  (unknown capability references, duplicate names, bad regex, invalid postures,
  owner/delegate consistency), normalizes regexes, and writes `compiled.json`.
- **Runtime:** the hooks load only `compiled.json` with the stdlib `json` module.

If `compiled.json` is missing or unreadable, the guard **fails open** (allows the
call) rather than breaking the agent. A broken registry stops enforcement until
fixed — it never bricks the agent. Run the validator in CI so you catch that
early.

---

## Putting it together

```
  registry.yaml  +  capabilities.yaml
            │  (registry-validate.py, build-time, needs PyYAML)
            ▼
       compiled.json
            │  (loaded by the hooks, runtime, stdlib-only)
   ┌────────┴─────────┐
   ▼                  ▼
role-guard.py     role-reminder.py
(pre_tool_call)   (pre_llm_call)
   │                  │
 BLOCK/ALLOW      injects role + lane reminder
   │
 audit/blocked.log  +  state/<role>/<session>.<gate>
```

To set this up by hand, see [`MANUAL-SETUP.md`](MANUAL-SETUP.md).
