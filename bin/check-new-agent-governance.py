#!/usr/bin/env python3
"""
check-new-agent-governance.py — new-agent activation gate for Hermes agent-governance.

Use this during specialist-agent provisioning BEFORE marking the agent ready/live.
It verifies that a new agent is represented in registry.yaml, that its config.yaml
is wired to the shared pre_tool_call/pre_llm_call hooks, and that the runtime will
resolve the intended role via HERMES_AGENT_ROLE or the engine's HERMES_HOME fallback.

Examples:
  python3 bin/check-new-agent-governance.py --agent-id alice --role alice
  python3 bin/check-new-agent-governance.py --agent-id alice-reviewer --role alice-reviewer --strict
  python3 bin/check-new-agent-governance.py --agent-home /path/to/agents/foo --role foo --service-unit ~/.config/systemd/user/hermes-gateway-foo.service

Exit codes:
  0 = pass
  1 = one or more required checks failed
  2 = invalid invocation or unreadable inputs
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

GOVDIR = Path(__file__).resolve().parents[1]
# Best-effort default agents root, assuming the common Hermes layout
# <root>/workspace/agent-governance with agents at <root>/agents. Override with
# --agent-home if your layout differs.
DEFAULT_ROOT = GOVDIR.parents[1]
DEFAULT_AGENTS_ROOT = DEFAULT_ROOT / "agents"


def c(mark: str, msg: str) -> None:
    print(f"{mark} {msg}")


def load_yaml(path: Path) -> Any:
    try:
        import yaml  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("PyYAML is required for this provisioning-time check") from exc
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def default_role(agent_id: str | None, agent_home: Path | None) -> str | None:
    # Mirror _engine.resolve_role()'s HERMES_HOME fallback: the role key is the
    # agent id / home directory name (lowercased). Pass --role explicitly if your
    # registry uses a different key than the agent's directory name.
    if agent_id:
        return agent_id.strip().lower()
    if agent_home:
        return agent_home.name.strip().lower()
    return None


def parse_config(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    data = load_yaml(path)
    return {"text": text, "data": data}


def find_service_unit(agent_id: str | None) -> Path | None:
    if not agent_id:
        return None
    p = Path.home() / ".config" / "systemd" / "user" / f"hermes-gateway-{agent_id}.service"
    return p if p.exists() else None


def service_has_role(unit_text: str, role: str) -> bool:
    # Accept either a direct Environment=HERMES_AGENT_ROLE=role line or a quoted
    # combined Environment="HERMES_HOME=..." "HERMES_AGENT_ROLE=role" form.
    return re.search(rf"(?:^|[\s\"'])HERMES_AGENT_ROLE={re.escape(role)}(?:$|[\s\"'])", unit_text, re.M) is not None


def engine_resolves_role(agent_home: Path, role: str) -> bool:
    code = (
        "import os, sys; "
        f"sys.path.insert(0, {str(GOVDIR / 'bin')!r}); "
        "import _engine; "
        f"os.environ['HERMES_HOME']={str(agent_home)!r}; "
        "os.environ.pop('HERMES_AGENT_ROLE', None); "
        "print(_engine.resolve_role())"
    )
    proc = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True, timeout=10)
    return proc.returncode == 0 and proc.stdout.strip() == role


def hook_commands(data: dict[str, Any]) -> tuple[bool, bool]:
    hooks = data.get("hooks") or {}
    pre_tool = hooks.get("pre_tool_call") or []
    pre_llm = hooks.get("pre_llm_call") or []
    guard = any("role-guard.py" in str(h.get("command", "")) for h in pre_tool if isinstance(h, dict))
    reminder = any("role-reminder.py" in str(h.get("command", "")) for h in pre_llm if isinstance(h, dict))
    return guard, reminder


def print_registry_template(role: str, display_name: str | None) -> None:
    dn = display_name or f"{role} (new specialist agent)"
    print("\nSuggested registry.yaml starter entry (edit grants/denies to the approved lane):")
    print(f"\n  {role}:")
    print(f"    display_name: \"{dn}\"")
    print("    description: >-")
    print("      TODO: narrow role/lane, authority gates, explicit refusals.")
    print("    on_unauthorized: report_only   # start new/unvalidated agents in shakedown")
    print("    grant:")
    print("      - escalation")
    print("      - read_workspace_docs")
    print("    deny:")
    print("      - code_change")
    print("      - prod_write")
    print("      - merge_main")


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify a new Hermes agent is governed before activation")
    ap.add_argument("--agent-id", help="Agent service/profile id, e.g. alice or alice-reviewer")
    ap.add_argument("--agent-home", help="Agent HERMES_HOME; defaults to <agents-root>/<agent-id>")
    ap.add_argument("--config", help="config.yaml path; defaults to <agent-home>/config.yaml")
    ap.add_argument("--role", help="Registry role key; defaults to the agent-id / home directory name")
    ap.add_argument("--service-unit", help="systemd user service file to inspect, if present")
    ap.add_argument("--display-name", help="Display name used only in the suggested registry starter entry")
    ap.add_argument("--strict", action="store_true", help="Require explicit HERMES_AGENT_ROLE in service/config env, not only path-derived fallback")
    args = ap.parse_args()

    agent_home = Path(args.agent_home).expanduser().resolve() if args.agent_home else None
    if agent_home is None:
        if not args.agent_id:
            c("✗", "provide --agent-id or --agent-home")
            return 2
        agent_home = (DEFAULT_AGENTS_ROOT / args.agent_id).resolve()
    config = Path(args.config).expanduser().resolve() if args.config else agent_home / "config.yaml"
    role = args.role or default_role(args.agent_id, agent_home)
    if not role:
        c("✗", "could not infer role; pass --role")
        return 2

    failures: list[str] = []
    warnings: list[str] = []

    print(f"Agent governance activation check")
    print(f"  agent_id:   {args.agent_id or '(not supplied)'}")
    print(f"  agent_home: {agent_home}")
    print(f"  config:     {config}")
    print(f"  role:       {role}")

    # Registry present + role entry.
    registry_path = GOVDIR / "registry.yaml"
    try:
        reg = load_yaml(registry_path)
    except Exception as exc:  # noqa: BLE001
        c("✗", f"cannot read {registry_path}: {exc}")
        return 2
    agents = reg.get("agents", {}) or {}
    if role in agents:
        c("✓", f"registry.yaml has agents.{role}")
    else:
        failures.append(f"registry.yaml is missing agents.{role}")
        c("✗", f"registry.yaml is missing agents.{role}")
        print_registry_template(role, args.display_name)

    # Compiled model matches registry.
    compiled = GOVDIR / "compiled.json"
    try:
        model = json.loads(compiled.read_text(encoding="utf-8"))
        if role in (model.get("agents") or {}):
            c("✓", "compiled.json includes the role")
        else:
            failures.append("compiled.json is stale or missing this role; run python3 bin/registry-validate.py")
            c("✗", "compiled.json is stale or missing this role; run python3 bin/registry-validate.py")
    except Exception as exc:  # noqa: BLE001
        failures.append(f"compiled.json unreadable: {exc}; run python3 bin/registry-validate.py")
        c("✗", failures[-1])

    # Config wiring.
    if not config.exists():
        failures.append(f"config.yaml not found: {config}")
        c("✗", failures[-1])
    else:
        try:
            parsed = parse_config(config)
            data = parsed["data"]
            guard, reminder = hook_commands(data)
            if guard:
                c("✓", "config.yaml has pre_tool_call role-guard.py")
            else:
                failures.append("config.yaml missing pre_tool_call role-guard.py; run bin/wire-governance-hooks.py <config>")
                c("✗", failures[-1])
            if reminder:
                c("✓", "config.yaml has pre_llm_call role-reminder.py")
            else:
                failures.append("config.yaml missing pre_llm_call role-reminder.py; run bin/wire-governance-hooks.py <config>")
                c("✗", failures[-1])
            if data.get("hooks_auto_accept") is True:
                c("✓", "hooks_auto_accept: true")
            else:
                failures.append("config.yaml must set hooks_auto_accept: true for gateway/systemd agents")
                c("✗", failures[-1])
            env = data.get("environment") or data.get("env") or {}
            if isinstance(env, dict) and env.get("HERMES_AGENT_ROLE") == role:
                c("✓", "config environment sets HERMES_AGENT_ROLE")
            else:
                warnings.append("config does not explicitly set HERMES_AGENT_ROLE; check service env or fallback resolver")
                c("!", warnings[-1])
        except Exception as exc:  # noqa: BLE001
            failures.append(f"config.yaml could not be parsed: {exc}")
            c("✗", failures[-1])

    # Runtime role resolution.
    unit = Path(args.service_unit).expanduser().resolve() if args.service_unit else find_service_unit(args.agent_id)
    explicit_role = False
    if unit and unit.exists():
        text = unit.read_text(encoding="utf-8")
        if service_has_role(text, role):
            explicit_role = True
            c("✓", f"service unit sets HERMES_AGENT_ROLE={role}: {unit}")
        else:
            c("!", f"service unit found but does not set HERMES_AGENT_ROLE={role}: {unit}")
    else:
        c("!", "no service unit inspected; pass --service-unit after creating it")

    fallback_ok = engine_resolves_role(agent_home, role)
    if fallback_ok:
        c("✓", "_engine.resolve_role() derives the intended role from HERMES_HOME")
    else:
        c("!", "_engine.resolve_role() does not derive this role from HERMES_HOME")

    if explicit_role or fallback_ok:
        c("✓", "runtime role resolution has a path")
    else:
        failures.append("runtime would resolve as unknown; set HERMES_AGENT_ROLE in the service env or update _engine.py resolver")
        c("✗", failures[-1])

    if args.strict and not (unit and unit.exists()):
        failures.append("--strict requires an inspected service unit; pass --service-unit after creating it")
        c("✗", failures[-1])
    if args.strict and not (explicit_role or fallback_ok):
        failures.append("--strict requires a proven role-resolution path: HERMES_AGENT_ROLE in service env or exact HERMES_HOME fallback")
        c("✗", failures[-1])

    print("\nRequired follow-up proof before activation:")
    print(f"  HERMES_HOME={agent_home} hermes hooks list")
    print(f"  HERMES_HOME={agent_home} hermes hooks doctor")
    print(f"  HERMES_HOME={agent_home} HERMES_ACCEPT_HOOKS=1 hermes -z '<forbidden governed action for this role>'")

    if failures:
        print("\nFAIL — governance activation is incomplete:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\nPASS — static governance activation checks passed.")
    if warnings:
        print("Warnings:")
        for w in warnings:
            print(f"  - {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
