#!/usr/bin/env python3
"""
wire-governance-hooks.py — add agent-governance hooks to a Hermes config.yaml via
TARGETED TEXT EDITING (no YAML round-trip, preserves comments/order/formatting).

Handles two config shapes:
  (A) has 'hooks: {}' and 'hooks_auto_accept: <bool>'  -> replace those lines
  (B) has neither -> insert a hooks block before 'quick_commands:' or
      'personalities:' (top-level anchor), plus hooks_auto_accept: true

Idempotent: if 'role-guard.py' already present, skips.
Usage: wire-governance-hooks.py <config.yaml> ...
"""
import os
import re
import sys

# Self-locate: hooks live in the same bin/ dir as this script, so the bundle is
# portable — paths are derived at runtime, not hardcoded to one install location.
_BIN = os.path.dirname(os.path.abspath(__file__))
GUARD = os.path.join(_BIN, "role-guard.py")
REMIND = os.path.join(_BIN, "role-reminder.py")

BLOCK = (
    "hooks:\n"
    "  pre_tool_call:\n"
    "  - matcher: \"write_file|patch|read_file|search_files|terminal\"\n"
    f"    command: \"{GUARD}\"\n"
    "    timeout: 10\n"
    "  pre_llm_call:\n"
    f"  - command: \"{REMIND}\"\n"
    "    timeout: 10\n"
    "hooks_auto_accept: true\n"
)


def wire(path):
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()

    if "role-guard.py" in text:
        print(f"OK (already wired) {path}")
        return False

    # Shape A: replace 'hooks: {}' (+ following hooks_auto_accept line if present)
    if re.search(r"^hooks:\s*\{\}\s*$", text, re.MULTILINE):
        # remove an existing hooks_auto_accept line (we re-add it in BLOCK)
        text = re.sub(r"^hooks_auto_accept:\s*\w+\s*\n", "", text, flags=re.MULTILINE)
        text = re.sub(r"^hooks:\s*\{\}\s*\n", BLOCK, text, count=1, flags=re.MULTILINE)
        _write(path, text)
        print(f"WIRED (shape A) {path}")
        return True

    # Shape B: insert before a known top-level anchor
    for anchor in (r"^quick_commands:", r"^personalities:", r"^security:"):
        m = re.search(anchor, text, re.MULTILINE)
        if m:
            # drop any stray hooks_auto_accept first
            text = re.sub(r"^hooks_auto_accept:\s*\w+\s*\n", "", text, flags=re.MULTILINE)
            idx = m.start()
            text = text[:idx] + BLOCK + text[idx:]
            _write(path, text)
            print(f"WIRED (shape B, before {anchor}) {path}")
            return True

    print(f"WARN {path}: no standard anchor; appending hooks block at end of file")
    if not text.endswith("\n"):
        text += "\n"
    text = re.sub(r"^hooks_auto_accept:\s*\w+\s*\n", "", text, flags=re.MULTILINE)
    text += BLOCK
    _write(path, text)
    print(f"WIRED (appended) {path}")
    return True


def _write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: wire-governance-hooks.py <config.yaml> ...", file=sys.stderr)
        sys.exit(1)
    for p in sys.argv[1:]:
        try:
            wire(p)
        except Exception as e:  # noqa
            print(f"ERROR {p}: {e}", file=sys.stderr)
