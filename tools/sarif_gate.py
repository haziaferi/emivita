#!/usr/bin/env python3
"""Fails on a CodeQL result at or above a security severity (docs/SPEC.md R184).

    python tools/sarif_gate.py [--min-severity 7.0] PATH...    # SARIF files or folders of them
    python tools/sarif_gate.py --selftest

GitHub scores a security query 0.1 to 10: 7.0 and up is high, 9.0 and up critical. Quality
queries carry no score and never fail the gate. A result suppressed in the source is left out,
as code scanning leaves it out. Exits 1 on any result at or over the bar, and 2 when no SARIF
was found at all, so a gate that read nothing cannot pass (R180). Standard library only.
"""

import argparse
import glob
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")


def sarif_files(paths):
    out = []
    for p in paths:
        out += sorted(glob.glob(os.path.join(p, "*.sarif"))) if os.path.isdir(p) else [p]
    return [p for p in out if os.path.isfile(p)]


def rule_of(run, result):
    """The rule object a result points at, in the driver or in a query pack extension."""
    ref = result.get("rule") or {}
    index = ref.get("index", result.get("ruleIndex"))
    tool = run.get("tool") or {}
    comp = (ref.get("toolComponent") or {}).get("index")
    rules = (tool.get("driver") or {}).get("rules") or []
    if comp is not None:
        rules = ((tool.get("extensions") or [])[comp] or {}).get("rules") or []
    if index is not None and index < len(rules):
        return rules[index]
    rid = result.get("ruleId") or ref.get("id")
    every = [r for c in [tool.get("driver") or {}] + (tool.get("extensions") or []) for r in c.get("rules") or []]
    return next((r for r in every if r.get("id") == rid), {})


def findings(doc, bar):
    """(severity, rule id, location, message) for each unsuppressed result scored at or over bar."""
    out = []
    for run in doc.get("runs") or []:
        for res in run.get("results") or []:
            if res.get("suppressions"):
                continue
            rule = rule_of(run, res)
            score = (rule.get("properties") or {}).get("security-severity")
            if score is None or float(score) < bar:
                continue
            loc = ((res.get("locations") or [{}])[0].get("physicalLocation") or {})
            where = "%s:%s" % ((loc.get("artifactLocation") or {}).get("uri", "?"), (loc.get("region") or {}).get("startLine", "?"))
            out.append((float(score), res.get("ruleId") or rule.get("id"), where, (res.get("message") or {}).get("text", "")))
    return out


def selftest():
    rules = [{"id": "java/sql-injection", "properties": {"security-severity": "8.8"}},
             {"id": "java/unused", "properties": {}},
             {"id": "java/weak", "properties": {"security-severity": "5.0"}}]
    hit = {"ruleId": "java/sql-injection", "rule": {"index": 0, "toolComponent": {"index": 0}},
           "locations": [{"physicalLocation": {"artifactLocation": {"uri": "a.kt"}, "region": {"startLine": 3}}}],
           "message": {"text": "m"}}
    doc = {"runs": [{"tool": {"driver": {"rules": []}, "extensions": [{"rules": rules}]},
                     "results": [hit,
                                 {"ruleId": "java/unused", "rule": {"index": 1, "toolComponent": {"index": 0}}},
                                 {"ruleId": "java/weak", "rule": {"index": 2, "toolComponent": {"index": 0}}},
                                 dict(hit, suppressions=[{"kind": "inSource"}]),
                                 {"ruleId": "java/sql-injection"}]}]}
    got = findings(doc, 7.0)
    assert [(g[1], g[2]) for g in got] == [("java/sql-injection", "a.kt:3"), ("java/sql-injection", "?:?")], got
    assert len(findings(doc, 4.0)) == 3, findings(doc, 4.0)
    assert findings({"runs": [{"tool": {"driver": {"rules": rules}}, "results": [{"ruleId": "java/weak", "ruleIndex": 2}]}]}, 5.0)
    print("sarif_gate selftest: ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--min-severity", type=float, default=7.0)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return 0
    files = sarif_files(a.paths)
    if not files:
        print("sarif_gate: no SARIF file under %s" % (", ".join(a.paths) or "(nothing)"))
        return 2
    bad = 0
    for path in files:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        hits = findings(doc, a.min_severity)
        total = sum(len(r.get("results") or []) for r in doc.get("runs") or [])
        print("%s: %d results, %d at security severity %.1f or more" % (path, total, len(hits), a.min_severity))
        for score, rid, where, msg in sorted(hits, reverse=True):
            print("  %.1f %s %s: %s" % (score, rid, where, msg.splitlines()[0] if msg else ""))
        bad += len(hits)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
