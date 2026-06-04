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


def run_guard(govdir, role, tool, ti, session):
    env = dict(os.environ)
    env["HERMES_AGENT_ROLE"] = role
    payload = json.dumps({"hook_event_name": "pre_tool_call", "tool_name": tool,
                          "tool_input": ti, "session_id": session})
    out = subprocess.run([sys.executable, os.path.join(govdir, "bin", "role-guard.py")],
                         input=payload, env=env, capture_output=True, text=True).stdout.strip()
    try:
        return json.loads(out or "{}")
    except Exception:
        return {}


def check(govdir, label, expect, role, tool, ti, session):
    global PASS, FAIL
    r = run_guard(govdir, role, tool, ti, session)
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

        print("\n=== UNKNOWN role (not in registry) -> governed caps BLOCK ===")
        check(tmp, "unknown edits src", "block", "nobody", "patch", {"path": "src/a.ts"}, "s9")
        check(tmp, "unknown benign", "allow", "nobody", "read_file", {"path": "/tmp/x"}, "s9")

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
