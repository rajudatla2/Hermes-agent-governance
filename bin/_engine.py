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
def decide(model, role, tool, tool_input, session, govdir):
    ti = tool_input or {}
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
