#!/usr/bin/env python3
"""
role-reminder.py — pre_llm_call context injector. Returns {"context": "..."} that
Hermes prepends to the user message each turn, reminding the agent of its role and
its allowed/forbidden/gated capabilities. Sourced from the registry so it never
drifts from what role-guard actually enforces. Stdlib only.

Wire in an agent's config.yaml:
  hooks:
    pre_llm_call:
    - command: "/path/to/agent-governance/bin/role-reminder.py"
      timeout: 10
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GOVDIR = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import _engine  # noqa: E402


def main():
    try:
        sys.stdin.read()  # drain payload (not needed)
        model = _engine.load_model(GOVDIR)
        role = _engine.resolve_role(os.environ)
        text = _engine.reminder_text(model, role)
    except Exception:  # noqa — never crash the agent
        print(json.dumps({})); return
    if text:
        print(json.dumps({"context": text}))
    else:
        print(json.dumps({}))


if __name__ == "__main__":
    main()
