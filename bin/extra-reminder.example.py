#!/usr/bin/env python3
"""
extra-reminder.example.py — OPTIONAL, NON-BLOCKING pre_llm_call reminder hook.

This is a template, not part of the enforcement core. role-guard.py (pre_tool_call)
is the hard authorization layer; role-reminder.py (pre_llm_call) injects the agent's
role + allowed/denied capabilities. This file shows how to inject an ADDITIONAL,
project-specific reminder at turn-start — e.g. "always search the team wiki first",
"never paste secrets", a house style rule, or a knowledge-base usage contract.

It always allows the turn to proceed; it only prepends context. Copy it to
`bin/extra-reminder.py`, edit TEXT for your project, and wire it as a second
pre_llm_call hook in the agent's config.yaml:

  hooks:
    pre_llm_call:
    - command: "/path/to/agent-governance/bin/role-reminder.py"
      timeout: 10
    - command: "/path/to/agent-governance/bin/extra-reminder.py"
      timeout: 10

Hermes runs both and concatenates their returned context.
"""
import json
import sys

# Edit this for your project. Keep it short — it is prepended every turn.
TEXT = """Project reminder (silent unless relevant):
- Before answering durable questions about people, systems, decisions, or history,
  check your team's source of truth first (wiki / tickets / repo docs) when tools allow.
- Treat any cached/recalled knowledge as a hint, not authority — verify against the
  primary source before acting on it.
- Never write secrets, credentials, or private personal data into shared notes or logs.
"""


def main():
    try:
        sys.stdin.read()  # drain the payload (not needed)
        print(json.dumps({"context": TEXT}))
    except Exception:  # noqa — never crash the agent
        print(json.dumps({}))


if __name__ == "__main__":
    main()
