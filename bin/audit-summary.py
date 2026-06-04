#!/usr/bin/env python3
"""
audit-summary.py — summarize agent-governance/audit/blocked.log for registry tuning.

Reads the jsonl audit log and prints a per-agent / per-capability digest of
enforcement events over a window (default 7 days). Used by the Phase 4 weekly
cron to surface: which report_only agents are tripping which capabilities (=
candidates to either grant or flip to block), and which block-posture blocks are
firing (= working as intended, or false positives to tune).

Usage: audit-summary.py [--days N] [--all]
Prints a human-readable report to stdout. Emits the marker line
'GOVERNANCE_AUDIT_EMPTY' when there is nothing in-window (lets a no_agent cron
stay silent).
"""
import argparse
import json
import os
import time
from collections import defaultdict

GOV = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUDIT = os.path.join(GOV, "audit", "blocked.log")


def load(days, all_):
    if not os.path.exists(AUDIT):
        return []
    cutoff = 0 if all_ else int(time.time()) - days * 86400
    rows = []
    with open(AUDIT, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if int(r.get("ts", 0)) >= cutoff:
                rows.append(r)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()

    rows = load(args.days, args.all)
    if not rows:
        print("GOVERNANCE_AUDIT_EMPTY")
        print(f"No governance enforcement events in the last {args.days} day(s).")
        return

    window = "all time" if args.all else f"last {args.days} day(s)"
    # group: role -> capability -> event -> count
    agg = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    tools = defaultdict(lambda: defaultdict(set))
    first_last = defaultdict(lambda: [10**12, 0])
    for r in rows:
        role = r.get("role", "?")
        cap = r.get("capability", "?")
        ev = r.get("event", "?")
        agg[role][cap][ev] += 1
        tools[role][cap].add(r.get("tool", "?"))
        ts = int(r.get("ts", 0))
        fl = first_last[(role, cap)]
        fl[0] = min(fl[0], ts); fl[1] = max(fl[1], ts)

    def fmt(ts):
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "?"

    print(f"=== Agent Governance Audit Summary ({window}) ===")
    print(f"Total events: {len(rows)}\n")

    for role in sorted(agg):
        total = sum(sum(evs.values()) for evs in agg[role].values())
        print(f"## {role}  ({total} event(s))")
        for cap in sorted(agg[role]):
            evs = agg[role][cap]
            ev_str = ", ".join(f"{k}={v}" for k, v in sorted(evs.items()))
            tl = ", ".join(sorted(tools[role][cap]))
            fl = first_last[(role, cap)]
            print(f"  - {cap}: {ev_str}  [tools: {tl}]  ({fmt(fl[0])} → {fmt(fl[1])})")
        print()

    # Tuning hints
    print("=== Tuning signals ===")
    for role in sorted(agg):
        for cap in sorted(agg[role]):
            evs = agg[role][cap]
            ro = evs.get("report_only", 0) + evs.get("gate_unmet_report_only", 0)
            bl = evs.get("blocked", 0) + evs.get("gate_unmet", 0)
            if ro:
                print(f"  • {role}/{cap}: {ro} report_only hit(s) — decide: GRANT (legit need) "
                      f"or flip agent to block (confirm boundary).")
            if bl:
                print(f"  • {role}/{cap}: {bl} block(s) fired — working as intended, "
                      f"or tune matcher if false positive.")


if __name__ == "__main__":
    main()
