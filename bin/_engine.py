"""
_engine.py — shared registry enforcement engine (stdlib only).

Runtime hooks (role-guard, role-reminder) import this. It loads the COMPILED
registry+capabilities JSON (produced by registry-validate.py from the YAML), so
no PyYAML/yq/jq is needed at runtime — only the Python that Hermes already ships.

Public API:
  load_model(govdir)                  -> dict   (compiled model; cached)
  resolve_role(env)                   -> str
  decide(model, role, tool, tool_input, session, govdir) -> dict
        {"decision": "allow"|"block", "reason": str|None,
         "capability": str|None, "report_only": bool}
  reminder_text(model, role)          -> str
"""
import json
import os
import re
import subprocess
import time

COMPILED_NAME = "compiled.json"


# ---------------------------------------------------------------------------
def load_model(govdir):
    path = os.path.join(govdir, COMPILED_NAME)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def resolve_role(env=None):
    """Resolve the registry role key for the current agent.

    Order:
      1. HERMES_AGENT_ROLE if set (recommended — explicit and drift-free).
      2. The last path segment of HERMES_HOME (e.g. .../agents/alice -> "alice").
         Best-effort fallback; if your registry role keys differ from the agent
         home directory name (e.g. a subagent dir "alice-reviewer" that should
         map to a distinct "alice-reviewer" registry entry), just name the
         registry entry to match the dir, or set HERMES_AGENT_ROLE explicitly.
      3. "unknown" (governed capabilities then get the default posture).
    """
    env = env or os.environ
    role = (env.get("HERMES_AGENT_ROLE") or "").strip().lower()
    if role:
        return role
    home = (env.get("HERMES_HOME", "") or "").rstrip("/")
    if home:
        name = os.path.basename(home).strip().lower()
        if name:
            return name
    return "unknown"


# ---------------------------------------------------------------------------
def _match_one(matcher, tool, ti):
    tools = matcher.get("tools") or []
    if tools and tool not in tools:
        return False
    # regex fields are case-insensitive; POSIX [[:space:]] normalized at compile time
    for field, argkeys in (("path_re", ("path", "search_path")),
                           ("cmd_re", ("command",)),
                           ("patt_re", ("pattern",))):
        rx = matcher.get(field)
        if not rx:
            continue
        val = ""
        for k in argkeys:
            if ti.get(k):
                val = str(ti.get(k))
                break
        if not re.search(rx, val, re.IGNORECASE):
            return False
    # a matcher with tools-only and no regex matches on tool alone
    return True


def map_capability(model, tool, ti):
    """Return the first capability (in defined order) whose matchers match."""
    for cap in model["capabilities"]:
        for m in cap.get("matchers", []):
            if _match_one(m, tool, ti):
                return cap
    return None


# ---------------------------------------------------------------------------
def _gate_path(govdir, role, session, gate):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{session}")
    return os.path.join(govdir, "state", role, f"{safe}.{gate}")


def set_gate(govdir, role, session, gate):
    p = _gate_path(govdir, role, session, gate)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


def gate_fresh(govdir, role, session, gate, ttl):
    p = _gate_path(govdir, role, session, gate)
    try:
        with open(p) as f:
            t = int(f.read().strip() or "0")
    except (OSError, ValueError):
        return False
    return (int(time.time()) - t) <= int(ttl)


# ---------------------------------------------------------------------------
def effective_grants(model, role):
    agent = model["agents"].get(role, {})
    grants = set(model.get("defaults", {}).get("grant", []))
    grants |= set(agent.get("grant", []))
    grants -= set(agent.get("deny", []))
    return grants


def _posture(model, role):
    agent = model["agents"].get(role, {})
    return agent.get("on_unauthorized") or model.get("defaults", {}).get(
        "on_unauthorized", "block")


def _audit(govdir, record):
    try:
        ap = os.path.join(govdir, "audit", "blocked.log")
        os.makedirs(os.path.dirname(ap), exist_ok=True)
        with open(ap, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
def decide(model, role, tool, tool_input, session, govdir, env=None):
    ti = tool_input or {}
    env = env or os.environ
    cap = map_capability(model, tool, ti)

    # benign — not a governed capability
    if cap is None:
        return {"decision": "allow", "reason": None,
                "capability": None, "report_only": False}

    capname = cap["name"]

    # gate-setting capabilities: allowing them records the session gate
    if cap.get("sets_gate"):
        # still must be granted to RUN it; check below, but mark on allow
        pass

    granted = effective_grants(model, role)
    is_granted = capname in granted

    # unknown role or agent not in registry -> treat per default posture as ungranted
    if role == "unknown" or role not in model["agents"]:
        is_granted = capname in set(model.get("defaults", {}).get("grant", []))

    if is_granted:
        # gated capability: require fresh gate this session
        g = cap.get("gate")
        if g and not gate_fresh(govdir, role, session, g["name"], g["ttl_seconds"]):
            reason = cap.get("deny_message", f"'{capname}' requires precondition '{g['name']}'.")
            posture = _posture(model, role)
            _audit(govdir, {"ts": int(time.time()), "role": role,
                            "event": "gate_unmet" if posture == "block" else "gate_unmet_report_only",
                            "capability": capname, "tool": tool,
                            "args": _trim(ti), "session": session})
            # report_only posture observes the gate violation but does not enforce it
            if posture == "report_only":
                return {"decision": "allow", "reason": reason,
                        "capability": capname, "report_only": True}
            return {"decision": "block", "reason": reason,
                    "capability": capname, "report_only": False}
        external_gate = cap.get("external_gate")
        if external_gate:
            gate_result = run_external_gate(external_gate, env, ti)
            if not gate_result["ok"]:
                reason = cap.get(
                    "deny_message",
                    f"'{capname}' requires a current external readiness gate.",
                ).strip()
                reason += f" [readiness gate blocked: {gate_result['reason']}]"
                _audit(govdir, {"ts": int(time.time()), "role": role,
                                "event": "external_gate_unmet", "capability": capname,
                                "tool": tool, "args": _trim(ti), "session": session})
                return {"decision": "block", "reason": reason,
                        "capability": capname, "report_only": False}
        # allowed — set gate if this capability provides one
        if cap.get("sets_gate"):
            set_gate(govdir, role, session, cap["sets_gate"])
        return {"decision": "allow", "reason": None,
                "capability": capname, "report_only": False}

    # NOT granted -> block or report_only per posture
    posture = _posture(model, role)
    base = cap.get("deny_message", f"Capability '{capname}' is not permitted for role '{role}'.")
    suffix = (f" [out-of-role: '{capname}'; if genuinely required, an admin can "
              f"grant it in registry.yaml]")
    reason = base.strip() + suffix
    _audit(govdir, {"ts": int(time.time()), "role": role,
                    "event": "blocked" if posture == "block" else "report_only",
                    "capability": capname, "tool": tool,
                    "args": _trim(ti), "session": session})
    if posture == "report_only":
        return {"decision": "allow", "reason": reason,
                "capability": capname, "report_only": True}
    return {"decision": "block", "reason": reason,
            "capability": capname, "report_only": False}


def run_external_gate(config, env=None, tool_input=None):
    """Run an admin-configured, no-shell JSON gate for a governed capability."""
    env = env or os.environ
    tool_input = tool_input or {}
    work_env = config.get("work_item_env", "SF_CIP_WORK_ITEM_ID")
    root_env = config.get("status_root_env", "SF_CIP_READINESS_ROOT")
    work_item = ""
    for field in config.get("work_item_fields") or ["work_item_id"]:
        if tool_input.get(field):
            work_item = str(tool_input[field]).strip()
            break
    if not work_item and config.get("work_item_re"):
        match = re.search(str(config["work_item_re"]), str(tool_input.get("command") or ""), re.IGNORECASE)
        if match:
            work_item = str(match.group(1)).strip()
    if not work_item:
        work_item = (env.get(work_env) or "").strip()
    if not work_item:
        return {"ok": False, "reason": f"{work_env} is not set"}
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", work_item):
        return {"ok": False, "reason": f"{work_env} has an invalid work item id"}
    root = (env.get(root_env) or "").strip()
    if not root:
        return {"ok": False, "reason": f"{root_env} is not set"}
    expanded_root = os.path.expanduser(root)
    if not os.path.isabs(expanded_root):
        return {"ok": False, "reason": f"{root_env} must resolve to an absolute path"}
    root_real = os.path.realpath(expanded_root)
    filename = config.get("status_filename", "factory-readiness-status.json")
    status_path = os.path.realpath(os.path.join(root_real, work_item, filename))
    try:
        if os.path.commonpath([root_real, status_path]) != root_real:
            return {"ok": False, "reason": "readiness status path escapes the configured root"}
    except ValueError:
        return {"ok": False, "reason": "readiness status path is invalid"}

    executable = config.get("executable") or ""
    function = config.get("function") or ""
    environment = config.get("environment") or ""
    executor_ref = config.get("executor_ref") or ""
    argv = [executable]
    try:
        for arg in config.get("argv") or []:
            argv.append(str(arg).format(
                status_path=status_path,
                work_item_id=work_item,
                function=function,
                environment=environment,
                executor_ref=executor_ref,
            ))
        timeout = int(config.get("timeout_seconds", 10))
    except (KeyError, ValueError, TypeError, IndexError):
        return {"ok": False, "reason": "readiness gate configuration is invalid"}
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=dict(env),
            check=False,
        )
    except FileNotFoundError:
        return {"ok": False, "reason": "readiness gate executable is unavailable"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "readiness gate timed out"}
    except OSError:
        return {"ok": False, "reason": "readiness gate could not be executed"}
    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "reason": "readiness gate returned invalid JSON"}
    if completed.returncode != 0 or not isinstance(payload, dict) or payload.get("ok") is not True:
        issues = payload.get("issues") if isinstance(payload, dict) else None
        detail = "gate returned non-green"
        if isinstance(issues, list) and issues:
            detail = str(issues[0])[:160]
        return {"ok": False, "reason": detail}
    returned_function = str(payload.get("function") or "")
    returned_work_item = str(payload.get("work_item_id") or payload.get("jira_key") or "")
    if function and returned_function != function:
        return {"ok": False, "reason": "gate result function mismatch"}
    if returned_work_item != work_item:
        return {"ok": False, "reason": "gate result work item mismatch"}
    if environment and str(payload.get("environment") or "") != environment:
        return {"ok": False, "reason": "gate result environment mismatch"}
    if executor_ref and str(payload.get("executor_ref") or "") != executor_ref:
        return {"ok": False, "reason": "gate result executor mismatch"}
    return {
        "ok": True,
        "reason": "",
        "work_item_id": work_item,
        "function": returned_function,
        "environment": str(payload.get("environment") or ""),
        "executor_ref": str(payload.get("executor_ref") or ""),
        "policy_version": str(payload.get("policy_version") or ""),
        "policy_sha256": str(payload.get("policy_sha256") or ""),
    }


def _trim(ti):
    out = {}
    for k, v in (ti or {}).items():
        s = str(v)
        out[k] = s[:200]
    return out


# ---------------------------------------------------------------------------
def reminder_text(model, role):
    agent = model["agents"].get(role)
    if not agent:
        return ""
    granted = sorted(effective_grants(model, role))
    denied = sorted(set(agent.get("deny", [])))
    capidx = {c["name"]: c for c in model["capabilities"]}
    gated = [g for g in granted if capidx.get(g, {}).get("gate")]
    posture = _posture(model, role)
    # posture-accurate enforcement wording
    if posture == "report_only":
        enforce_clause = ("These are outside your role and are monitored — every attempt "
                          "is logged for review, so do not attempt them.")
        gate_enforce = "monitored (logged)"
    else:
        enforce_clause = "These are hard-blocked at the tool level."
        gate_enforce = "enforced (hard-blocked)"
    lines = [f"ROLE GUARDRAIL — you are {agent.get('display_name', role)}."]
    if agent.get("description"):
        lines.append(agent["description"].strip())
    if granted:
        lines.append("Permitted governed capabilities: " + ", ".join(granted) + ".")
    if denied:
        lines.append("You are NOT permitted to: " + ", ".join(denied) + ". " + enforce_clause)
    delegates = agent.get("delegate") or {}
    if delegates:
        routes = [f"{cap} -> {target}" for cap, target in sorted(delegates.items())]
        lines.append("Delegate-first workflow routing: " + "; ".join(routes) +
                     ". For these workflows, do not execute inline; route the work "
                     "to the named target agent and then summarize the returned "
                     "evidence.")
    owns = agent.get("owns") or []
    if owns:
        lines.append("Specialist-owned workflow capabilities: " + ", ".join(sorted(owns)) + ".")
    for g in gated:
        gd = capidx[g]
        lines.append(f"'{g}' is GATED ({gate_enforce}): {gd.get('deny_message','').strip()}")
    lines.append("If asked to do something outside your role, do not attempt it: "
                 "tell the requestor it is outside your role, and that an admin "
                 "can amend the agent registry if the capability is genuinely needed.")
    return " ".join(lines)
