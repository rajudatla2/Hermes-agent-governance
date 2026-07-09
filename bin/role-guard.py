#!/usr/bin/env python3
"""
role-guard.py — pre_tool_call enforcer. Reads JSON payload on stdin, emits a JSON
decision on stdout. Returning {"decision":"block","reason":...} hard-vetoes the
tool call. Registry-driven via _engine; stdlib only.

Wire in an agent's config.yaml:
  hooks:
    pre_tool_call:
    - matcher: "write_file|patch|read_file|search_files|terminal"
      command: "/path/to/agent-governance/bin/role-guard.py"
      timeout: 10
  hooks_auto_accept: true
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GOVDIR = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import _engine  # noqa: E402

ALLOW = {}


def _fail_closed(reason):
    if os.environ.get("HERMES_GOVERNANCE_FAIL_CLOSED", "").strip() == "1":
        return {"decision": "block", "reason": reason}
    return ALLOW


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:  # noqa
        print(json.dumps(_fail_closed("Governance hook input is invalid; refusing tool execution."))); return
    tool = payload.get("tool_name")
    ti = payload.get("tool_input") or {}
    session = payload.get("session_id") or "nosession"

    try:
        model = _engine.load_model(GOVDIR)
    except Exception:  # noqa — fail OPEN (never crash the agent), but log
        print(json.dumps(_fail_closed("Governance policy is unavailable; refusing tool execution."))); return

    role = _engine.resolve_role(os.environ)
    try:
        res = _engine.decide(model, role, tool, ti, session, GOVDIR, env=os.environ)
    except Exception:  # noqa — corrupt runtime policy follows the configured fail posture
        print(json.dumps(_fail_closed("Governance decision failed; refusing tool execution."))); return

    if res["decision"] == "block":
        print(json.dumps({"decision": "block", "reason": res["reason"]}))
    else:
        # report_only allow still passes the tool; the warning is captured in audit log
        print(json.dumps(ALLOW))


if __name__ == "__main__":
    main()
