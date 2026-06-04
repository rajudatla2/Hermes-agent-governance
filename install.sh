#!/usr/bin/env bash
# =============================================================================
# install.sh — set up the Hermes agent capability registry + hook enforcement
# in ANY Hermes instance. Self-locating and portable: run it from wherever the
# agent-governance/ bundle was copied to.
#
# What it does:
#   1. Verifies prerequisites (python3, PyYAML for the build step, jq optional).
#   2. Compiles registry.yaml + capabilities.yaml -> compiled.json (runtime artifact).
#   3. Optionally wires one or more agent config.yaml files with the two hooks
#      (pre_tool_call role-guard + pre_llm_call role-reminder + hooks_auto_accept).
#   4. Prints exactly how to verify and reload.
#
# Usage:
#   ./install.sh                          # validate + compile only
#   ./install.sh --wire <config.yaml> ... # also wire the given agent configs
#   ./install.sh --wire-glob '<root>/agents/*/config.yaml'   # wire many at once
#
# Nothing is restarted automatically — wiring takes effect on the agent's next
# gateway reload. The script tells you the reload command for your setup.
# =============================================================================
set -euo pipefail

GOV="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="$GOV/bin"

c_ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
c_warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
c_err()  { printf '  \033[31m✗\033[0m %s\n' "$*"; }
hdr()    { printf '\n\033[1m%s\033[0m\n' "$*"; }

# --- 1. prerequisites -------------------------------------------------------
hdr "1. Prerequisites"
if ! command -v python3 >/dev/null; then c_err "python3 not found (required)"; exit 1; fi
c_ok "python3: $(command -v python3)"
if python3 -c "import yaml" 2>/dev/null; then
  c_ok "PyYAML present (needed for the build step)"
else
  c_err "PyYAML missing. Install: pip install pyyaml  (build step only; runtime is stdlib-only)"; exit 1
fi
command -v jq >/dev/null && c_ok "jq present (optional)" || c_warn "jq not found (optional; runtime does not need it)"

# --- 2. files present -------------------------------------------------------
hdr "2. Bundle integrity"
for f in registry.yaml capabilities.yaml bin/_engine.py bin/role-guard.py bin/role-reminder.py bin/registry-validate.py bin/wire-governance-hooks.py bin/check-new-agent-governance.py; do
  if [[ -f "$GOV/$f" ]]; then c_ok "$f"; else c_err "missing: $f"; exit 1; fi
done
chmod +x "$BIN"/*.py 2>/dev/null || true

# --- 3. compile -------------------------------------------------------------
hdr "3. Validate + compile registry"
if python3 "$BIN/registry-validate.py"; then
  c_ok "compiled.json written"
else
  c_err "validation failed — fix registry.yaml / capabilities.yaml and re-run"; exit 1
fi

# --- 4. optional wiring -----------------------------------------------------
WIRE=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --wire) shift; while [[ $# -gt 0 && "$1" != --* ]]; do WIRE+=("$1"); shift; done ;;
    --wire-glob) shift; for g in $1; do WIRE+=("$g"); done; shift ;;
    -h|--help) sed -n '2,30p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) c_warn "ignoring unknown arg: $1"; shift ;;
  esac
done

if [[ ${#WIRE[@]} -gt 0 ]]; then
  hdr "4. Wiring agent configs"
  for cfg in "${WIRE[@]}"; do
    [[ -f "$cfg" ]] || { c_warn "skip (not a file): $cfg"; continue; }
    python3 "$BIN/wire-governance-hooks.py" "$cfg"
    if python3 -c "import yaml,sys; yaml.safe_load(open(sys.argv[1]))" "$cfg" 2>/dev/null; then
      c_ok "valid YAML after wiring: $cfg"
    else
      c_err "WIRING PRODUCED INVALID YAML: $cfg (restore from backup!)"
    fi
  done
else
  hdr "4. Wiring"
  c_warn "no configs wired (pass --wire <config.yaml> ... or --wire-glob '<root>/agents/*/config.yaml')"
fi

# --- 5. next steps ----------------------------------------------------------
hdr "Done. Next steps"
cat <<EOF
  • Edit $GOV/registry.yaml to define each agent's role + grants/denies.
    (Role resolves from HERMES_AGENT_ROLE, else derived from the HERMES_HOME path.)
    After any edit:  python3 $BIN/registry-validate.py
  • New-agent activation gate before marking any new agent live:
      python3 $BIN/check-new-agent-governance.py --agent-id <agent-id> --role <role> --strict
  • For each wired agent, verify hook registration:
      HERMES_HOME=<agent home> hermes hooks list
      HERMES_HOME=<agent home> hermes hooks doctor
  • Reload each agent so it loads the hooks. For systemd --user gateways:
      export XDG_RUNTIME_DIR=/run/user/\$(id -u)
      export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/\$(id -u)/bus
      systemctl --user restart hermes-gateway-<agent>.service
  • Prove enforcement: see $GOV/README.md > Verification.
  • Audit log: $GOV/audit/blocked.log   Summary: python3 $BIN/audit-summary.py --all
EOF
