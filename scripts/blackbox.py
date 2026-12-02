#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Skill Blackbox: one command that audits a local agent-skills ecosystem.

Runs the three engines in-process, turns their findings into an Ecosystem
Health Score from 0 to 100 and prints a shareable ASCII report:

    +------------------------------------------------------------------+
    |                  SKILL BLACKBOX // AUDIT REPORT                  |
    +------------------------------------------------------------------+
    |  ECOSYSTEM HEALTH SCORE : 68 / 100  [NEEDS TUNING]               |
    ...

Scoring: each category is density-normalised by 10 / max(skills, 10) and
capped, so the floor is 15/100 and large ecosystems keep a usable range:

    -12  per HIGH trigger collision      (cap -30)
     -5  per MEDIUM trigger collision    (cap -15)
     -6  per broad hijacker              (cap -15)
     -4  per quarantine candidate        (cap -10)
     -3  per parity problem              (cap -10)
     -2  per session retry loop          (cap  -5)

Usage:
    python scripts/blackbox.py [--extra-dir DIR] [--json] [--fail-under 70]

Zero third-party dependencies. Python 3.8+.
"""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

import collision_radar  # noqa: E402
import roi_linter  # noqa: E402
import session_autopsy  # noqa: E402

VERSION = "1.0.0"

BOX_WIDTH = 66

HIGH_PENALTY = 12
MEDIUM_PENALTY = 5
HIJACKER_PENALTY = 6
QUARANTINE_PENALTY = 4
PARITY_PENALTY = 3
LOOP_PENALTY = 2

# Density normalisation: raw counts are scaled by 10 / max(skills, 10), then
# each category is capped. The caps sum to 85, so a messy ecosystem keeps a
# readable score instead of saturating at zero.
MIN_DIVISOR = 10
CATEGORY_CAPS = {
    "high_collision": 30,
    "medium_collision": 15,
    "broad_hijacker": 15,
    "quarantine_candidate": 10,
    "parity_problem": 10,
    "retry_loop": 5,
}
SCORE_FLOOR = 100 - sum(CATEGORY_CAPS.values())

STATUS_BANDS = (
    (85, "HEALTHY"),
    (70, "GOOD"),
    (55, "NEEDS TUNING"),
    (0, "CRITICAL"),
)


def status_for(score: int) -> str:
    for floor, label in STATUS_BANDS:
        if score >= floor:
            return label
    return "CRITICAL"


def ascii_safe(text: str) -> str:
    """Keep the report frame independent of the console code page."""
    try:
        text.encode("ascii")
        return text
    except UnicodeEncodeError:
        return text.encode("ascii", "replace").decode("ascii")


def score_report(report: Dict[str, Any]) -> Dict[str, Any]:
    total_skills = max(1, int(report.get("skills", {}).get("total", 0)))
    divisor = max(total_skills, MIN_DIVISOR)
    factor = float(MIN_DIVISOR) / divisor
    deductions = []  # type: List[Dict[str, Any]]

    def apply(reason: str, count: int, points: int) -> float:
        if count <= 0:
            return 0.0
        cap = CATEGORY_CAPS[reason]
        raw = points * count * factor
        capped = min(float(cap), raw)
        deductions.append({
            "reason": reason,
            "count": count,
            "weight": points,
            "raw": round(raw, 2),
            "cap": cap,
            "points": round(capped, 2),
        })
        return capped

    penalty = 0.0
    penalty += apply("high_collision", report["collisions"]["high"], HIGH_PENALTY)
    penalty += apply("medium_collision", report["collisions"]["medium"], MEDIUM_PENALTY)
    penalty += apply("broad_hijacker", len(report["hijackers"]), HIJACKER_PENALTY)
    penalty += apply("quarantine_candidate", len(report["quarantine"]), QUARANTINE_PENALTY)
    penalty += apply("parity_problem", report["parity"]["problems"], PARITY_PENALTY)
    penalty += apply("retry_loop", report["sessions"]["retry_loops"], LOOP_PENALTY)

    report["normalization"] = {
        "divisor": divisor,
        "factor": round(factor, 4),
        "floor": SCORE_FLOOR,
    }
    report["deductions"] = deductions
    report["score"] = max(0, min(100, int(round(100 - penalty))))
    report["status"] = status_for(report["score"])
    return report


def next_actions(report: Dict[str, Any]) -> List[str]:
    actions = []  # type: List[str]
    if report["collisions"]["high"]:
        actions.append(
            "Rewrite the %d HIGH collision pair(s) with mutually exclusive "
            "\"Use ONLY when ...\" / \"Do NOT trigger for ...\" clauses."
            % report["collisions"]["high"]
        )
    if report["collisions"]["medium"]:
        actions.append(
            "Review the %d MEDIUM pair(s): they shadow each other on adjacent requests."
            % report["collisions"]["medium"]
        )
    if report["hijackers"]:
        actions.append(
            "Add an exclusion clause to %d broad description(s) that never say "
            "when NOT to trigger." % len(report["hijackers"])
        )
    if report["quarantine"]:
        actions.append(
            "Quarantine %d zero-hit skill(s): tighten the trigger or set "
            "disable-model-invocation: true." % len(report["quarantine"])
        )
    if report["parity"]["problems"]:
        actions.append(
            "Replace agent-specific tokens and hardcoded user paths in %d "
            "place(s) to keep the ecosystem portable." % report["parity"]["problems"]
        )
    if report["sessions"]["retry_loops"]:
        actions.append(
            "Patch the skill or instruction file behind %d retry loop(s); "
            "see SESSION POST-MORTEM." % report["sessions"]["retry_loops"]
        )
    if not actions:
        actions.append("No action needed: the ecosystem is clean.")
    return actions


def build_report(skills: Sequence[Dict[str, Any]],
                 collisions: Dict[str, Any],
                 linter: Dict[str, Any],
                 sessions: Dict[str, Any],
                 window_days: int) -> Dict[str, Any]:
    high_pairs = [item for item in collisions["collisions"] if item["severity"] == "HIGH"]
    medium_pairs = [item for item in collisions["collisions"] if item["severity"] == "MEDIUM"]
    hijackers = [skill for skill in skills if skill["broad_hijacker"]]
    quarantine = [row for row in linter["skills"] if row["quarantine"]]
    parity_items = [
        {"skill": row["name"], "code": problem["code"], "detail": problem["detail"]}
        for row in linter["skills"] for problem in row["problems"]
    ]

    by_source = {}  # type: Dict[str, int]
    for skill in skills:
        by_source[skill["source"]] = by_source.get(skill["source"], 0) + 1

    report = {
        "version": VERSION,
        "window_days": window_days,
        "skills": {
            "total": len(skills),
            "by_source": dict(sorted(by_source.items())),
            "always_on_tokens": sum(skill["passive_tokens"] for skill in skills),
            "invalid": sum(1 for skill in skills if skill["frontmatter_errors"]),
            "broad_hijackers": len(hijackers),
        },
        "collisions": {
            "high": len(high_pairs),
            "medium": len(medium_pairs),
            "pairs": collisions["collisions"],
        },
        "hijackers": [
            {"name": skill["name"], "verbs": skill["generic_verbs"],
             "words": skill["word_count"], "path": skill["path"]}
            for skill in hijackers
        ],
        "quarantine": [
            {"name": row["name"], "hits": row["hits"],
             "passive_tokens": row["passive_tokens"],
             "body_tokens": row["body_tokens"], "path": row["path"]}
            for row in quarantine
        ],
        "parity": {
            "problems": len(parity_items),
            "by_code": dict(sorted(linter["summary"]["by_code"].items())),
            "items": parity_items,
        },
        "sessions": {
            "files": sessions["files_scanned"],
            "lines": sessions["lines"],
            "retry_loops": sessions["retry_loops"],
            "corrections": len(sessions["corrections"]),
            "loops": sessions["loops"],
            "corrections_list": sessions["corrections"],
            "skill_refs": sessions["skill_refs"],
        },
    }
    score_report(report)
    report["next_actions"] = next_actions(report)
    return report


def _box(body_lines: Sequence[str], title: str) -> List[str]:
    width = max([BOX_WIDTH] + [len(line) + 2 for line in body_lines])
    border = "+" + "-" * width + "+"
    output = [border, "|" + ascii_safe(title.center(width)) + "|", border]
    for line in body_lines:
        output.append("|" + ascii_safe(line.ljust(width)) + "|")
    output.append(border)
    return output


def _row(label: str, value: str) -> str:
    return "  %-23s: %s" % (label, value)


def render(report: Dict[str, Any]) -> str:
    days = report["window_days"]
    sources = report["skills"]["by_source"]
    source_text = ", ".join("%s %d" % (name.title(), count)
                            for name, count in sources.items()) or "none"

    body = [
        _row("ECOSYSTEM HEALTH SCORE",
             "%d / 100  [%s]" % (report["score"], report["status"])),
        _row("Skills Scanned",
             "%d (%s)" % (report["skills"]["total"], source_text)),
        _row("Always-On Context Cost",
             "~%d tokens/session" % report["skills"]["always_on_tokens"]),
        _row("Trigger Collisions",
             "%d HIGH, %d MEDIUM" % (report["collisions"]["high"],
                                     report["collisions"]["medium"])),
        _row("Broad Hijackers", str(len(report["hijackers"]))),
        _row("Quarantine Candidates",
             "%d parasite skills (0 hits in %dd)" % (len(report["quarantine"]), days)),
        _row("Parity & Link Issues", str(report["parity"]["problems"])),
        _row("Session Retry Loops",
             "%d (last %d days)" % (report["sessions"]["retry_loops"], days)),
    ]

    lines = _box(body, "SKILL BLACKBOX // AUDIT REPORT")
    lines.append("")

    pairs = report["collisions"]["pairs"][:10]
    if pairs:
        lines.append("TRIGGER COLLISIONS")
        for item in pairs:
            lines.append("  [%-6s] %s <-> %s  %.3f"
                         % (item["severity"], item["a"], item["b"], item["score"]))
    else:
        lines.append("TRIGGER COLLISIONS: none.")

    lines.append("")
    if report["hijackers"]:
        lines.append("BROAD HIJACKERS")
        for item in report["hijackers"][:10]:
            lines.append("  - %s  (%d generic verbs, %d words)"
                         % (item["name"], len(item["verbs"]), item["words"]))
    else:
        lines.append("BROAD HIJACKERS: none.")

    lines.append("")
    if report["quarantine"]:
        lines.append("QUARANTINE CANDIDATES")
        for item in report["quarantine"][:10]:
            lines.append("  - %s  %d hits  ~%d passive / ~%d body tokens"
                         % (item["name"], item["hits"], item["passive_tokens"],
                            item["body_tokens"]))
    else:
        lines.append("QUARANTINE CANDIDATES: none.")

    lines.append("")
    if report["parity"]["items"]:
        lines.append("PARITY & LINK PROBLEMS")
        for item in report["parity"]["items"][:15]:
            lines.append("  - %s  [%s] %s"
                         % (item["skill"], item["code"], item["detail"]))
    else:
        lines.append("PARITY & LINK PROBLEMS: none.")

    lines.append("")
    lines.append("SESSION POST-MORTEM  (last %d days, %d file(s))"
                 % (days, report["sessions"]["files"]))
    lines.append("  retry loops: %d   corrections: %d"
                 % (report["sessions"]["retry_loops"],
                    report["sessions"]["corrections"]))
    for item in report["sessions"]["loops"][:5]:
        lines.append("  - loop at %s lines %s-%s (%d failures)"
                     % (Path(item["file"]).name, item["start_line"],
                        item["end_line"], item["failures"]))
    for item in report["sessions"]["corrections_list"][:5]:
        lines.append("  - correction at %s:%s  %s"
                     % (Path(item["file"]).name, item["line"], item["text"]))

    lines.append("")
    lines.append("NEXT ACTIONS")
    for index, action in enumerate(report["next_actions"], 1):
        lines.append("  %d. %s" % (index, action))

    return "\n".join(lines)


def output(text: str) -> None:
    """Print without crashing when the reader closes the pipe early."""
    try:
        print(text)
    except BrokenPipeError:
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="blackbox.py",
        description="Audit local agent skills and print an Ecosystem Health Score.",
    )
    parser.add_argument("--extra-dir", action="append", default=[], metavar="DIR",
                        help="additional directory containing skills (repeatable)")
    parser.add_argument("--log-dir", action="append", default=[], metavar="DIR",
                        help="additional session log root (repeatable)")
    parser.add_argument("--home", default=None, metavar="DIR",
                        help="home directory used for discovery and logs")
    parser.add_argument("--days", type=int, default=7, metavar="N",
                        help="session window in days (0 = all)")
    parser.add_argument("--limit", type=int, default=40, metavar="N",
                        help="scan at most N log files, newest first")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--fail-under", type=int, default=None, metavar="SCORE",
                        help="exit 1 when the health score is below SCORE")
    parser.add_argument("--version", action="version",
                        version="skill-blackbox %s" % VERSION)
    args = parser.parse_args(argv)

    if args.days < 0:
        parser.error("--days must be >= 0")
    if args.limit < 0:
        parser.error("--limit must be >= 0")
    if args.fail_under is not None and not 0 <= args.fail_under <= 100:
        parser.error("--fail-under must be between 0 and 100")

    skills = collision_radar.discover_skills(
        home=args.home, extra_dirs=args.extra_dir
    )
    collisions = collision_radar.analyze(skills)
    sessions = session_autopsy.scan(
        log_dirs=args.log_dir, days=args.days, limit=args.limit, home=args.home
    )
    linter = roi_linter.lint(skills, sessions["skill_refs"])
    report = build_report(skills, collisions, linter, sessions, args.days)

    if args.json:
        output(json.dumps(report, indent=2))
    else:
        output(render(report))

    if args.fail_under is not None and report["score"] < args.fail_under:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
