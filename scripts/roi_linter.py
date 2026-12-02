#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Context diet and cross-agent parity linter for local agent skills.

Crosses the passive token cost of every installed skill with the real usage
observed in recent session logs, then reports four classes of problem:

* ``quarantine``      - zero hits and a large description or body footprint;
* ``nonstandard_key`` - frontmatter keys outside the agentskills.io spec;
* ``broken_link``     - a relative markdown link that does not resolve;
* ``absolute_path``   - a hardcoded ``C:\\Users\\...``, ``/Users/...`` or
                        ``/home/...`` path;
* ``agent_specific``  - a tool or directory name that only exists in one
                        agent (``TodoWrite``, ``Task(``, ``.claude/``...).

Usage:
    python scripts/roi_linter.py [--extra-dir DIR] [--log-dir DIR] [--days 14] [--json]

Zero third-party dependencies. Python 3.8+.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))

import collision_radar  # noqa: E402
import session_autopsy  # noqa: E402

VERSION = "1.0.0"

QUARANTINE_PASSIVE_TOKENS = 45
QUARANTINE_BODY_TOKENS = 1200

STANDARD_KEYS = frozenset((
    "name", "description", "license", "compatibility", "metadata",
    "allowed-tools", "allowed_tools",
))

AGENT_SPECIFIC_TOKENS = (
    ("TodoWrite", "agent_specific"),
    ("AskUserQuestion", "agent_specific"),
    ("Task(", "agent_specific"),
    ("apply_patch", "agent_specific"),
    ("update_plan", "agent_specific"),
    (".claude/", "agent_specific"),
    (".codex/", "agent_specific"),
)

ABSOLUTE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]Users[\\/]"
    r"|[A-Za-z]:[\\/]Documents and Settings[\\/]"
    r"|/Users/"
    r"|/home/)"
)

LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")

SKIP_LINK_PREFIXES = ("http://", "https://", "mailto:", "#", "data:", "/", "\\\\")


def _link_targets(body: str) -> List[str]:
    targets = []  # type: List[str]
    for match in LINK_RE.finditer(body):
        target = match.group(1).strip()
        if not target or target.startswith(SKIP_LINK_PREFIXES):
            continue
        if any(marker in target for marker in ("{", "}", "<", ">", "$", "*")):
            continue
        target = target.split("#", 1)[0].split("?", 1)[0]
        target = unquote(target)
        if target:
            targets.append(target)
    return targets


def _broken_links(skill: Dict[str, Any]) -> List[str]:
    directory = Path(skill["directory"])
    broken = []  # type: List[str]
    for target in _link_targets(skill["body"]):
        candidate = Path(target)
        if candidate.is_absolute():
            continue
        if not (directory / candidate).exists():
            broken.append(target)
    return broken


def lint_skill(skill: Dict[str, Any], hits: int,
               name_conflict: bool = False) -> Dict[str, Any]:
    problems = []  # type: List[Dict[str, str]]

    if name_conflict:
        problems.append({
            "code": "name_conflict",
            "detail": ("the same skill name has a different description in "
                       "another agent install"),
        })

    for key in skill["meta_keys"]:
        if key not in STANDARD_KEYS:
            problems.append({
                "code": "nonstandard_key",
                "detail": "frontmatter key %r is not in the agentskills.io spec" % key,
            })

    for target in _broken_links(skill):
        problems.append({
            "code": "broken_link",
            "detail": "relative link does not resolve: %s" % target,
        })

    body = skill["body"]
    absolute = sorted(set(match.group(0) for match in ABSOLUTE_PATH_RE.finditer(body)))
    for path in absolute:
        problems.append({
            "code": "absolute_path",
            "detail": "hardcoded user path: %s" % path,
        })

    for token, code in AGENT_SPECIFIC_TOKENS:
        if token in body:
            problems.append({
                "code": code,
                "detail": "agent-specific token: %s" % token,
            })

    quarantine = (
        hits == 0
        and (skill["passive_tokens"] > QUARANTINE_PASSIVE_TOKENS
             or skill["body_tokens"] > QUARANTINE_BODY_TOKENS)
    )

    return {
        "name": skill["name"],
        "path": skill["path"],
        "source": skill["source"],
        "hits": hits,
        "passive_tokens": skill["passive_tokens"],
        "body_tokens": skill["body_tokens"],
        "quarantine": quarantine,
        "problems": problems,
    }


def lint(skills: Sequence[Dict[str, Any]], hits: Dict[str, int]) -> Dict[str, Any]:
    rows = []  # type: List[Dict[str, Any]]
    by_code = {}  # type: Dict[str, int]
    always_on = 0

    conflicts = set()  # type: set
    first_by_name = {}  # type: Dict[str, Dict[str, Any]]
    for skill in skills:
        key = skill["name"].lower()
        if key in first_by_name:
            if first_by_name[key]["description"].strip() != skill["description"].strip():
                conflicts.add(key)
        else:
            first_by_name[key] = skill

    for skill in skills:
        directory_name = Path(skill["directory"]).name
        count = max(hits.get(skill["name"], 0), hits.get(directory_name, 0))
        row = lint_skill(skill, count, skill["name"].lower() in conflicts)
        rows.append(row)
        always_on += row["passive_tokens"]
        for problem in row["problems"]:
            by_code[problem["code"]] = by_code.get(problem["code"], 0) + 1

    rows.sort(key=lambda item: (-len(item["problems"]), -item["body_tokens"],
                                item["name"].lower()))
    return {
        "version": VERSION,
        "skills": rows,
        "summary": {
            "skills": len(rows),
            "quarantine": sum(1 for row in rows if row["quarantine"]),
            "problems": sum(len(row["problems"]) for row in rows),
            "by_code": dict(sorted(by_code.items())),
            "always_on_tokens": always_on,
        },
    }


def render(report: Dict[str, Any]) -> str:
    summary = report["summary"]
    lines = []  # type: List[str]
    lines.append("CONTEXT DIET & CROSS-AGENT LINTER")
    lines.append(
        "skills: %d   always-on cost: ~%d tokens/session   problems: %d   quarantine: %d"
        % (summary["skills"], summary["always_on_tokens"],
           summary["problems"], summary["quarantine"])
    )
    if summary["by_code"]:
        lines.append("by code: " + ", ".join(
            "%s %d" % (code, count) for code, count in summary["by_code"].items()
        ))
    lines.append("")

    quarantine = [row for row in report["skills"] if row["quarantine"]]
    if quarantine:
        lines.append("QUARANTINE CANDIDATES  (0 hits, large description or body footprint)")
        for row in quarantine:
            lines.append(
                "  - %-30s  %d hits  ~%d passive / ~%d body tokens"
                % (row["name"][:30], row["hits"], row["passive_tokens"],
                   row["body_tokens"])
            )
    else:
        lines.append("QUARANTINE CANDIDATES: none.")

    flagged = [row for row in report["skills"] if row["problems"]]
    lines.append("")
    if flagged:
        lines.append("PARITY & LINK PROBLEMS")
        for row in flagged:
            lines.append("  %s  (%d hits)" % (row["name"], row["hits"]))
            for problem in row["problems"]:
                lines.append("    [%s] %s" % (problem["code"], problem["detail"]))
    else:
        lines.append("PARITY & LINK PROBLEMS: none.")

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
        prog="roi_linter.py",
        description="Find parasite skills and cross-agent drift in installed skills.",
    )
    parser.add_argument("--extra-dir", action="append", default=[], metavar="DIR",
                        help="additional directory containing skills (repeatable)")
    parser.add_argument("--log-dir", action="append", default=[], metavar="DIR",
                        help="additional session log root (repeatable)")
    parser.add_argument("--home", default=None, metavar="DIR",
                        help="home directory used for discovery and logs")
    parser.add_argument("--days", type=int, default=14, metavar="N",
                        help="usage window in days (0 = all)")
    parser.add_argument("--limit", type=int, default=40, metavar="N",
                        help="scan at most N log files, newest first")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--version", action="version",
                        version="roi_linter %s" % VERSION)
    args = parser.parse_args(argv)

    if args.days < 0:
        parser.error("--days must be >= 0")

    skills = collision_radar.discover_skills(
        home=args.home, extra_dirs=args.extra_dir
    )
    sessions = session_autopsy.scan(
        log_dirs=args.log_dir, days=args.days, limit=args.limit, home=args.home
    )
    report = lint(skills, sessions["skill_refs"])
    report["hits_window_days"] = args.days

    if args.json:
        output(json.dumps(report, indent=2))
    else:
        output(render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
