#!/usr/bin/env python3
"""
registry-validate.py — lint registry.yaml + capabilities.yaml and COMPILE to
compiled.json (the stdlib-only runtime artifact the hooks read).

Run after any registry/capabilities edit:
    python3 bin/registry-validate.py
Exit code 0 = valid + compiled; non-zero = errors (compiled.json not updated).

Why compile: runtime hooks must not depend on PyYAML/yq/jq. This step (which can
require PyYAML) turns the human-edited YAML into a JSON the engine loads with the
stdlib only. POSIX bracket classes like [[:space:]] in matcher regexes are
normalized to Python-compatible \\s here so authors can keep writing them.
"""
import json
import os
import re
import sys

GOVDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

POSIX = {
    "[[:space:]]": r"\s", "[[:alpha:]]": "[A-Za-z]", "[[:digit:]]": r"\d",
    "[[:alnum:]]": "[A-Za-z0-9]", "[[:upper:]]": "[A-Z]", "[[:lower:]]": "[a-z]",
}


def normalize_re(rx):
    for k, v in POSIX.items():
        rx = rx.replace(k, v)
    re.compile(rx)  # raises if invalid
    return rx


def load_yaml(name):
    import yaml
    with open(os.path.join(GOVDIR, name), "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def main():
    errors, warnings = [], []
    try:
        caps_raw = load_yaml("capabilities.yaml")
        reg_raw = load_yaml("registry.yaml")
    except Exception as e:  # noqa
        print(f"ERROR loading YAML: {e}", file=sys.stderr)
        return 2

    # --- capabilities ---
    caps = caps_raw.get("capabilities", [])
    cap_names = set()
    for c in caps:
        n = c.get("name")
        if not n:
            errors.append("capability with no name")
            continue
        if n in cap_names:
            errors.append(f"duplicate capability: {n}")
        cap_names.add(n)
        for m in c.get("matchers", []) or []:
            for field in ("path_re", "cmd_re", "patt_re"):
                if field in m:
                    try:
                        m[field] = normalize_re(m[field])
                    except re.error as e:
                        errors.append(f"{n}.{field} bad regex: {e}")
        g = c.get("gate")
        if g and "name" not in g:
            errors.append(f"{n}.gate missing name")
        external = c.get("external_gate")
        if external is not None:
            if not isinstance(external, dict):
                errors.append(f"{n}.external_gate must be an object")
                continue
            executable = str(external.get("executable") or "")
            if not (executable and os.path.isabs(executable)):
                errors.append(f"{n}.external_gate.executable must be an absolute path")
            argv = external.get("argv")
            if not isinstance(argv, list) or not argv or any(not isinstance(item, str) for item in argv):
                errors.append(f"{n}.external_gate.argv must be a non-empty string list")
            elif "{status_path}" not in argv:
                errors.append(f"{n}.external_gate.argv must include {{status_path}}")
            for field in ("work_item_env", "status_root_env"):
                value = str(external.get(field) or "")
                if not re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
                    errors.append(f"{n}.external_gate.{field} must be an uppercase environment variable")
            fields = external.get("work_item_fields", ["work_item_id"])
            if not isinstance(fields, list) or not fields or any(
                not isinstance(value, str) or not value for value in fields
            ):
                errors.append(f"{n}.external_gate.work_item_fields must be a non-empty string list")
            work_item_re = external.get("work_item_re")
            if work_item_re:
                try:
                    external["work_item_re"] = normalize_re(str(work_item_re))
                    if re.compile(external["work_item_re"]).groups < 1:
                        errors.append(f"{n}.external_gate.work_item_re requires a capture group")
                except re.error as e:
                    errors.append(f"{n}.external_gate.work_item_re bad regex: {e}")
            filename = str(external.get("status_filename") or "factory-readiness-status.json")
            if os.path.basename(filename) != filename or filename in {"", ".", ".."}:
                errors.append(f"{n}.external_gate.status_filename must be a basename")
            try:
                timeout = int(external.get("timeout_seconds", 10))
            except (TypeError, ValueError):
                timeout = 0
            if not 1 <= timeout <= 60:
                errors.append(f"{n}.external_gate.timeout_seconds must be between 1 and 60")
            if not str(external.get("function") or "").strip():
                errors.append(f"{n}.external_gate.function is required")
            if not str(external.get("environment") or "").strip():
                errors.append(f"{n}.external_gate.environment is required")
            if not str(external.get("executor_ref") or "").strip():
                errors.append(f"{n}.external_gate.executor_ref is required")

    # --- registry references ---
    reg_agents = reg_raw.get("agents", {})
    def check_caps(where, lst):
        for cap in lst or []:
            if cap not in cap_names:
                errors.append(f"{where} references unknown capability '{cap}'")
    check_caps("defaults.grant", reg_raw.get("defaults", {}).get("grant"))
    owners = {}
    delegates = []
    for role, a in reg_agents.items():
        check_caps(f"{role}.grant", a.get("grant"))
        check_caps(f"{role}.deny", a.get("deny"))
        check_caps(f"{role}.owns", a.get("owns"))
        for cap in a.get("owns", []) or []:
            owners.setdefault(cap, []).append(role)
        for cap, target in (a.get("delegate") or {}).items():
            if cap not in cap_names:
                errors.append(f"{role}.delegate references unknown capability '{cap}'")
            if target not in reg_agents:
                errors.append(f"{role}.delegate {cap} targets unknown agent '{target}'")
            delegates.append((role, cap, target))
        overlap = set(a.get("grant", [])) & set(a.get("deny", []))
        if overlap:
            warnings.append(f"{role}: capability in BOTH grant and deny (deny wins): {sorted(overlap)}")
        own_delegate_overlap = set(a.get("owns", [])) & set((a.get("delegate") or {}).keys())
        if own_delegate_overlap:
            errors.append(f"{role}: cannot both own and delegate {sorted(own_delegate_overlap)}")
        posture = a.get("on_unauthorized")
        if posture and posture not in ("block", "report_only"):
            errors.append(f"{role}.on_unauthorized invalid: {posture}")

    for cap, roles in owners.items():
        if len(roles) > 1:
            errors.append(f"capability '{cap}' has multiple owners: {roles}")
    for role, cap, target in delegates:
        if target in reg_agents and cap not in set(reg_agents[target].get("owns", [])):
            errors.append(f"{role}.delegate {cap} targets '{target}', but target does not own it")
    dposture = reg_raw.get("defaults", {}).get("on_unauthorized", "block")
    if dposture not in ("block", "report_only"):
        errors.append(f"defaults.on_unauthorized invalid: {dposture}")

    for w in warnings:
        print(f"WARN: {w}")
    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        print(f"\n{len(errors)} error(s). compiled.json NOT updated.", file=sys.stderr)
        return 1

    model = {
        "version": reg_raw.get("version", 1),
        "defaults": reg_raw.get("defaults", {}),
        "agents": reg_agents,
        "capabilities": caps,
    }
    out = os.path.join(GOVDIR, "compiled.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(model, f, indent=2)
    print(f"OK: validated {len(cap_names)} capabilities, {len(reg_agents)} agents.")
    print(f"Compiled -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
