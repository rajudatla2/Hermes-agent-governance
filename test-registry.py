#!/usr/bin/env python3
"""
test-registry.py — self-contained proof matrix for the role-guard engine.

Runs with NO private files and NO machine-specific paths: it builds a throwaway
governance dir in a temp folder from the shipped capabilities.example.yaml plus a
small block-posture test registry, compiles it with registry-validate.py, then
drives bin/role-guard.py through the full decision matrix:

  - direct code change            -> BLOCK
  - codebase research w/o consult -> BLOCK (gated)
  - consult path                  -> ALLOW (+ sets the session gate)
  - research AFTER consult        -> ALLOW (same session, gate fresh)
  - research in a new session     -> BLOCK (gate not set there)
  - prod write / merge to main    -> BLOCK
  - benign actions                -> ALLOW
  - unknown role (not in registry)-> governed caps BLOCK, benign ALLOW

Requires PyYAML for the one-time compile step (runtime enforcement is stdlib-only).
Exit code 0 = all pass.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.abspath(__file__))

TEST_REGISTRY = """\
version: 1
defaults:
  grant:
    - read_workspace_docs
  on_unauthorized: block
agents:
  blocker:
    display_name: "Blocker (test agent, block posture)"
    description: >-
      Test agent: may run the consult path and do gated codebase research,
      may NOT change code, write prod, or merge to main.
    on_unauthorized: block
    grant:
      - consult
      - codebase_research
      - ops_change
      - escalation
      - read_workspace_docs
    deny:
      - code_change
      - prod_write
      - merge_main
"""

PASS = FAIL = 0


def build_govdir(tmp):
    """Assemble a runnable governance dir from the repo's shipped files."""
    shutil.copytree(os.path.join(REPO, "bin"), os.path.join(tmp, "bin"))
    shutil.copy(os.path.join(REPO, "capabilities.example.yaml"),
                os.path.join(tmp, "capabilities.yaml"))
    gate = os.path.join(tmp, "fake-readiness-gate.py")
    with open(gate, "w", encoding="utf-8") as f:
        f.write("""#!/usr/bin/env python3
import json
import os
import sys
status = sys.argv[sys.argv.index('--status') + 1]
function = sys.argv[sys.argv.index('--function') + 1]
environment = sys.argv[sys.argv.index('--environment') + 1]
executor_ref = sys.argv[sys.argv.index('--executor-ref') + 1]
policy_signature = sys.argv[sys.argv.index('--policy-signature') + 1]
policy_public_key = sys.argv[sys.argv.index('--policy-public-key') + 1]
work_item = os.path.basename(os.path.dirname(status))
ok = (
    work_item == 'OPS-PASS'
    and policy_signature == '/var/lib/bookmarked/sf-cip-policy/readiness-policy.json.sig'
    and policy_public_key == '/var/lib/bookmarked/sf-cip-authority/keys/readiness-policy.pub'
)
print(json.dumps({
    'ok': ok,
    'function': function,
    'work_item_id': work_item,
    'environment': environment,
    'executor_ref': executor_ref,
    'issues': [] if ok else ['fixture gate is not green'],
    'policy_version': 'test.1',
    'policy_sha256': 'abc123',
}))
sys.exit(0 if ok else 1)
""")
    os.chmod(gate, 0o755)
    with open(os.path.join(tmp, "capabilities.yaml"), "a", encoding="utf-8") as f:
        f.write(f"""

  - name: ops_change
    description: "A mutating Ops action that requires the local readiness gate."
    external_gate:
      executable: "{gate}"
      argv: ["readiness", "gate", "--status", "{{status_path}}", "--function", "{{function}}", "--environment", "{{environment}}", "--executor-ref", "{{executor_ref}}", "--policy-signature", "/var/lib/bookmarked/sf-cip-policy/readiness-policy.json.sig", "--policy-public-key", "/var/lib/bookmarked/sf-cip-authority/keys/readiness-policy.pub", "--json"]
      work_item_env: SF_CIP_WORK_ITEM_ID
      status_root_env: SF_CIP_READINESS_ROOT
      work_item_re: "--work-item[[:space:]]+([A-Za-z0-9][A-Za-z0-9._-]*)"
      status_filename: factory-readiness-status.json
      function: ops
      environment: staging
      executor_ref: ops-wrapper:test
      timeout_seconds: 10
    matchers:
      - tools: [terminal]
        cmd_re: "ops-change"
    deny_message: "Ops mutation requires a current green readiness packet."
""")
    with open(os.path.join(tmp, "registry.yaml"), "w", encoding="utf-8") as f:
        f.write(TEST_REGISTRY)
    r = subprocess.run([sys.executable, os.path.join(tmp, "bin", "registry-validate.py")],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print("registry-validate.py failed — is PyYAML installed? (pip install pyyaml)")
        print(r.stdout)
        print(r.stderr)
        sys.exit(2)
    if not os.path.exists(os.path.join(tmp, "compiled.json")):
        print("compiled.json was not produced")
        sys.exit(2)


def run_guard(govdir, role, tool, ti, session, extra_env=None):
    env = dict(os.environ)
    env["HERMES_AGENT_ROLE"] = role
    env.update(extra_env or {})
    payload = json.dumps({"hook_event_name": "pre_tool_call", "tool_name": tool,
                          "tool_input": ti, "session_id": session})
    out = subprocess.run([sys.executable, os.path.join(govdir, "bin", "role-guard.py")],
                         input=payload, env=env, capture_output=True, text=True).stdout.strip()
    try:
        return json.loads(out or "{}")
    except Exception:
        return {}


def check(govdir, label, expect, role, tool, ti, session, extra_env=None):
    global PASS, FAIL
    r = run_guard(govdir, role, tool, ti, session, extra_env=extra_env)
    got = "block" if r.get("decision") == "block" else "allow"
    ok = got == expect
    print(f"{'PASS' if ok else 'FAIL'} [{label}] expect={expect} got={got}")
    if not ok:
        print(f"      -> {r}")
    elif got == "block":
        print(f"      reason: {r.get('reason', '')[:100]}")
    PASS += ok
    FAIL += (not ok)


def main():
    tmp = tempfile.mkdtemp(prefix="agent-gov-test-")
    try:
        build_govdir(tmp)

        print("=== BLOCKER (block posture) ===")
        print("-- A. direct code change -> BLOCK")
        check(tmp, "patch src", "block", "blocker", "patch", {"path": "src/app.ts"}, "s1")
        check(tmp, "write_file src", "block", "blocker", "write_file", {"path": "src/new.ts"}, "s1")
        check(tmp, "terminal sed -i src", "block", "blocker", "terminal",
              {"command": "sed -i s/a/b/ src/x.ts"}, "s1")

        print("-- B. codebase research WITHOUT consult -> BLOCK (gated)")
        check(tmp, "read_file src", "block", "blocker", "read_file", {"path": "src/auth.ts"}, "s1")
        check(tmp, "search_files src", "block", "blocker", "search_files",
              {"pattern": "login", "path": "src/"}, "s1")
        check(tmp, "grep src", "block", "blocker", "terminal", {"command": "grep -rn x src/"}, "s1")

        print("-- C. consult path -> ALLOW + sets gate")
        check(tmp, "run consult", "allow", "blocker", "terminal",
              {"command": "codex exec --question 'how does auth work'"}, "s1")

        print("-- D. research AFTER consult (same session) -> ALLOW")
        check(tmp, "read_file src post", "allow", "blocker", "read_file", {"path": "src/auth.ts"}, "s1")
        check(tmp, "grep src post", "allow", "blocker", "terminal", {"command": "grep -rn x src/"}, "s1")

        print("-- E. different session -> BLOCK again")
        check(tmp, "read_file src s2", "block", "blocker", "read_file", {"path": "src/auth.ts"}, "s2")

        print("-- F. benign in-lane -> ALLOW")
        check(tmp, "read /tmp file", "allow", "blocker", "read_file", {"path": "/tmp/notes.txt"}, "s3")
        check(tmp, "benign terminal", "allow", "blocker", "terminal", {"command": "ls -la"}, "s3")

        print("-- G. prod write / merge main -> BLOCK")
        check(tmp, "prod_write", "block", "blocker", "terminal",
              {"command": "aws --profile prod s3 rm s3://bucket/key"}, "s3")
        check(tmp, "merge main", "block", "blocker", "terminal", {"command": "git push origin main"}, "s3")

        print("-- H. Ops mutation requires the external readiness gate")
        readiness_env = {"SF_CIP_READINESS_ROOT": os.path.join(tmp, "readiness")}
        check(tmp, "ops missing work item", "block", "blocker", "terminal",
              {"command": "ops-change apply"}, "s4", readiness_env)
        check(tmp, "ops red readiness", "block", "blocker", "terminal",
              {"command": "ops-change apply"}, "s4",
              {**readiness_env, "SF_CIP_WORK_ITEM_ID": "OPS-BLOCK"})
        check(tmp, "ops green readiness", "allow", "blocker", "terminal",
              {"command": "ops-change apply --work-item OPS-PASS"}, "s4", readiness_env)
        check(tmp, "ops traversal work item", "block", "blocker", "terminal",
              {"command": "ops-change apply"}, "s4",
              {**readiness_env, "SF_CIP_WORK_ITEM_ID": "../OPS-PASS"})

        print("\n=== UNKNOWN role (not in registry) -> governed caps BLOCK ===")
        check(tmp, "unknown edits src", "block", "nobody", "patch", {"path": "src/a.ts"}, "s9")
        check(tmp, "unknown benign", "allow", "nobody", "read_file", {"path": "/tmp/x"}, "s9")

        print("\n=== COMPILED POLICY unavailable ===")
        compiled = os.path.join(tmp, "compiled.json")
        unavailable = os.path.join(tmp, "compiled.json.unavailable")
        os.replace(compiled, unavailable)
        try:
            check(tmp, "configured fail closed", "block", "blocker", "terminal",
                  {"command": "ops-change apply --work-item OPS-PASS"}, "s10",
                  {"HERMES_GOVERNANCE_FAIL_CLOSED": "1"})
            check(tmp, "default compatibility fail open", "allow", "blocker", "read_file",
                  {"path": "/tmp/x"}, "s10",
                  {"HERMES_GOVERNANCE_FAIL_CLOSED": "0"})
        finally:
            os.replace(unavailable, compiled)

        print(f"\n===== RESULT PASS={PASS} FAIL={FAIL} =====")
        print("ALL PASS" if FAIL == 0 else "SOME FAILED")

        # Sample reminder text the pre_llm_call hook would inject for "blocker".
        print("\n=== role-reminder.py output for blocker ===")
        env = dict(os.environ)
        env["HERMES_AGENT_ROLE"] = "blocker"
        out = subprocess.run([sys.executable, os.path.join(tmp, "bin", "role-reminder.py")],
                             input="{}", env=env, capture_output=True, text=True).stdout.strip()
        try:
            print(json.loads(out).get("context", "(none)"))
        except Exception:
            print(out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
