#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Post-mortem for recent agent sessions.

Streams the JSONL transcripts that Claude Code writes under
``~/.claude/projects`` and that Codex writes under ``~/.codex/sessions`` and
extracts the signals a self-healing pass needs:

* real references to installed skills (``skills/<name>/SKILL.md``, ``/name``,
  ``$name``);
* retry loops, meaning two or more failed tool calls in a row;
* explicit user corrections, in English and Portuguese.

Files are read line by line, so a multi-gigabyte transcript never has to fit
in memory. Only the newest ``--limit`` files inside the ``--days`` window are
scanned.

Usage:
    python scripts/session_autopsy.py [--log-dir DIR] [--days 7] [--limit 15] [--json]

Zero third-party dependencies. Python 3.8+.
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

VERSION = "1.0.0"

SKIP_DIRS = frozenset((
    ".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build",
))

TOOL_RESULT_TYPES = frozenset((
    "tool_result", "function_call_output", "tool_output", "exec_command_output",
    "tool_response", "local_shell_call_output",
))

TOOL_CALL_TYPES = frozenset((
    "tool_use", "function_call", "local_shell_call", "custom_tool_call",
))

ERROR_STATUSES = frozenset(("error", "failed", "failure", "errored"))

SKILL_PATH_RE = re.compile(r"skills[/\\]([A-Za-z0-9][A-Za-z0-9._-]*)[/\\]SKILL\.md")
SLASH_COMMAND_RE = re.compile(r"(?:^|[\s\"'`(])/([a-z][a-z0-9]*(?:-[a-z0-9]+)*)")
DOLLAR_COMMAND_RE = re.compile(r"(?:^|[\s\"'`(])\$([a-z][a-z0-9]*(?:-[a-z0-9]+)*)")

# Path segments and file extensions that look like slash commands but are not.
COMMAND_STOPWORDS = frozenset("""
api app assets bin boot cmd config data dev etc home lib lib64 local media mnt
opt private proc program programdata python root run sbin srv sys temp tmp usr
var windows www
json jsonl html htm md mdx py js jsx ts tsx css scss png jpg jpeg gif svg ico
txt yml yaml toml ini cfg lock log csv tsv pdf zip tar gz exe dll so dylib sh
ps1 bat cmd exe
""".split())

EXIT_PATTERNS = (
    re.compile(r"process exited with (?:code|status)\s+(-?\d+)", re.IGNORECASE),
    re.compile(r"command exited with (?:code|status)\s+(-?\d+)", re.IGNORECASE),
    re.compile(r"exit code:?\s+(-?\d+)", re.IGNORECASE),
    re.compile(r"exited with (?:code|status)\s+(-?\d+)", re.IGNORECASE),
)

TEXT_FAILURE_PATTERNS = (
    re.compile(r"command not found", re.IGNORECASE),
    re.compile(r"Traceback \(most recent call last\)"),
    re.compile(r"is not recognized as an internal or external command", re.IGNORECASE),
    re.compile(r"No such file or directory", re.IGNORECASE),
    re.compile(r"Permission denied", re.IGNORECASE),
)

CORRECTION_PATTERNS = (
    re.compile(r"\bwrong\b", re.IGNORECASE),
    re.compile(r"\bstop\b", re.IGNORECASE),
    re.compile(r"\bdon'?t\b", re.IGNORECASE),
    re.compile(r"\brevert\b", re.IGNORECASE),
    re.compile(r"\bundo\b", re.IGNORECASE),
    re.compile(r"\bforgot\b", re.IGNORECASE),
    re.compile(r"\bincorrect\b", re.IGNORECASE),
    re.compile(r"\bthat'?s not\b", re.IGNORECASE),
    re.compile(r"\bnão\b", re.IGNORECASE),
    re.compile(r"\bnao\b", re.IGNORECASE),
    re.compile(r"\berrado\b", re.IGNORECASE),
    re.compile(r"\bpare\b", re.IGNORECASE),
    re.compile(r"\besqueceu\b", re.IGNORECASE),
    re.compile(r"\bdesfaz\b", re.IGNORECASE),
    re.compile(r"\bcorrija\b", re.IGNORECASE),
)

NOISE_PREFIXES = (
    "<command-name>", "<local-command", "<bash-input>", "Caveat: The messages",
    "This session is being continued",
)

MAX_CORRECTION_LENGTH = 800
MAX_EVIDENCE = 100


# --------------------------------------------------------------------------
# Record inspection
# --------------------------------------------------------------------------

def _iter_tool_results(node: Any) -> Any:
    if isinstance(node, dict):
        kind = node.get("type") or node.get("role")
        if isinstance(kind, str) and kind.lower() in TOOL_RESULT_TYPES:
            yield node
            return
        for value in node.values():
            for item in _iter_tool_results(value):
                yield item
    elif isinstance(node, list):
        for value in node:
            for item in _iter_tool_results(value):
                yield item


def _iter_strings(node: Any) -> Any:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            for item in _iter_strings(value):
                yield item
    elif isinstance(node, list):
        for value in node:
            for item in _iter_strings(value):
                yield item


def _text_failure(text: str) -> bool:
    for pattern in EXIT_PATTERNS:
        for match in pattern.finditer(text):
            try:
                if int(match.group(1)) != 0:
                    return True
            except (TypeError, ValueError):
                continue
    for pattern in TEXT_FAILURE_PATTERNS:
        if pattern.search(text):
            return True
    return False


def _node_failure(node: Dict[str, Any]) -> bool:
    for key in ("is_error", "isError"):
        if node.get(key) is True:
            return True
    for key in ("exit_code", "exitCode", "status_code"):
        value = node.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value != 0:
            return True
    status = node.get("status")
    if isinstance(status, str) and status.lower() in ERROR_STATUSES:
        return True
    for text in _iter_strings(node):
        if _text_failure(text):
            return True
    return False


def _has_tool_call(node: Any) -> bool:
    if isinstance(node, dict):
        kind = node.get("type")
        if isinstance(kind, str) and kind.lower() in TOOL_CALL_TYPES:
            return True
        return any(_has_tool_call(value) for value in node.values())
    if isinstance(node, list):
        return any(_has_tool_call(value) for value in node)
    return False


def _record_signal(record: Any) -> Optional[str]:
    """Classify a record as 'fail', 'ok' (a tool event) or None."""
    if not isinstance(record, dict):
        return None

    failures = 0
    results = list(_iter_tool_results(record))
    for node in results:
        if _node_failure(node):
            failures += 1

    if not results:
        # Codex and Claude both emit top-level error records for failed calls.
        kind = record.get("type")
        payload = record.get("payload")
        payload_kind = payload.get("type") if isinstance(payload, dict) else None
        if kind in ("error", "stream_error") or payload_kind in ("error", "stream_error"):
            failures += 1
        elif record.get("is_error") is True:
            failures += 1

    if failures:
        return "fail"
    if results or _has_tool_call(record):
        return "ok"
    return None


def _content_texts(content: Any) -> List[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        texts = []  # type: List[str]
        for block in content:
            if isinstance(block, dict):
                if block.get("type") in ("text", "input_text") and isinstance(block.get("text"), str):
                    texts.append(block["text"])
            elif isinstance(block, str):
                texts.append(block)
        return texts
    return []


def _is_noise(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in NOISE_PREFIXES)


def _user_texts(record: Any) -> List[str]:
    if not isinstance(record, dict):
        return []
    texts = []  # type: List[str]
    message = record.get("message")
    if isinstance(message, dict) and message.get("role") == "user":
        texts.extend(_content_texts(message.get("content")))
    elif record.get("type") == "user" and isinstance(message, str):
        texts.append(message)

    payload = record.get("payload")
    if isinstance(payload, dict):
        if payload.get("type") == "user_message" and isinstance(payload.get("message"), str):
            texts.append(payload["message"])
        if payload.get("type") == "message" and payload.get("role") == "user":
            texts.extend(_content_texts(payload.get("content")))

    return [text for text in texts if text.strip() and not _is_noise(text)]


def _skill_refs(text: str) -> List[str]:
    found = []  # type: List[str]
    for match in SKILL_PATH_RE.finditer(text):
        found.append(match.group(1))
    for pattern in (SLASH_COMMAND_RE, DOLLAR_COMMAND_RE):
        for match in pattern.finditer(text):
            name = match.group(1)
            if name in COMMAND_STOPWORDS:
                continue
            found.append(name)
    return found


def _corrections(text: str) -> bool:
    if len(text) > MAX_CORRECTION_LENGTH:
        return False
    return any(pattern.search(text) for pattern in CORRECTION_PATTERNS)


# --------------------------------------------------------------------------
# File scanning
# --------------------------------------------------------------------------

def scan_file(path: Path) -> Dict[str, Any]:
    result = {
        "path": str(path),
        "lines": 0,
        "records": 0,
        "failures": 0,
        "retry_loops": 0,
        "loops": [],
        "corrections": [],
        "skill_refs": {},
        "parse_errors": 0,
    }  # type: Dict[str, Any]

    run_start = None  # type: Optional[int]
    run_count = 0
    last_line = 0

    with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            result["lines"] = number
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except ValueError:
                result["parse_errors"] += 1
                continue
            result["records"] += 1

            signal = _record_signal(record)
            if signal == "fail":
                result["failures"] += 1
                if run_start is None:
                    run_start = number
                run_count += 1
                last_line = number
            elif signal == "ok":
                if run_count >= 2:
                    result["retry_loops"] += 1
                    result["loops"].append({
                        "file": str(path),
                        "start_line": run_start,
                        "end_line": last_line,
                        "failures": run_count,
                    })
                run_start = None
                run_count = 0

            for text in _user_texts(record):
                if _corrections(text):
                    result["corrections"].append({
                        "file": str(path),
                        "line": number,
                        "text": " ".join(text.split())[:300],
                    })

            for text in _iter_strings(record):
                for name in _skill_refs(text):
                    refs = result["skill_refs"]
                    refs[name] = refs.get(name, 0) + 1

    if run_count >= 2:
        result["retry_loops"] += 1
        result["loops"].append({
            "file": str(path),
            "start_line": run_start,
            "end_line": last_line,
            "failures": run_count,
        })

    return result


def collect_files(roots: Sequence[Tuple[str, Path]], days: int, limit: int,
                  now: Optional[float] = None) -> List[Tuple[float, str, Path]]:
    now = time.time() if now is None else now
    cutoff = now - days * 86400 if days > 0 else 0.0
    found = []  # type: List[Tuple[float, str, Path]]

    for label, root in roots:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(str(root)):
            dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
            for filename in filenames:
                if not filename.endswith(".jsonl"):
                    continue
                path = Path(dirpath) / filename
                try:
                    modified = path.stat().st_mtime
                except OSError:
                    continue
                if cutoff and modified < cutoff:
                    continue
                found.append((modified, label, path))

    found.sort(key=lambda item: (-item[0], str(item[2])))
    if limit > 0:
        found = found[:limit]
    return found


def scan(log_dirs: Optional[Sequence[str]] = None, days: int = 7, limit: int = 40,
         home: Optional[Path] = None, now: Optional[float] = None) -> Dict[str, Any]:
    home = Path(home) if home else Path.home()
    roots = [
        ("claude", home / ".claude" / "projects"),
        ("codex", home / ".codex" / "sessions"),
    ]  # type: List[Tuple[str, Path]]
    for raw in log_dirs or ():
        roots.append(("custom", Path(raw).expanduser()))

    files = collect_files(roots, days, limit, now=now)
    report = {
        "version": VERSION,
        "window_days": days,
        "limit": limit,
        "roots": [{"label": label, "path": str(path), "exists": path.is_dir()}
                  for label, path in roots],
        "files_scanned": len(files),
        "files": [],
        "lines": 0,
        "records": 0,
        "failures": 0,
        "retry_loops": 0,
        "loops": [],
        "corrections": [],
        "skill_refs": {},
        "parse_errors": 0,
    }  # type: Dict[str, Any]

    for _, label, path in files:
        single = scan_file(path)
        single["label"] = label
        report["files"].append({
            "path": single["path"],
            "label": label,
            "lines": single["lines"],
            "failures": single["failures"],
            "retry_loops": single["retry_loops"],
            "parse_errors": single["parse_errors"],
        })
        report["lines"] += single["lines"]
        report["records"] += single["records"]
        report["failures"] += single["failures"]
        report["retry_loops"] += single["retry_loops"]
        report["parse_errors"] += single["parse_errors"]
        report["loops"].extend(single["loops"])
        report["corrections"].extend(single["corrections"])
        for name, count in single["skill_refs"].items():
            report["skill_refs"][name] = report["skill_refs"].get(name, 0) + count

    report["loops"] = report["loops"][:MAX_EVIDENCE]
    report["corrections"] = report["corrections"][:MAX_EVIDENCE]
    report["skill_refs"] = dict(sorted(report["skill_refs"].items(),
                                       key=lambda item: (-item[1], item[0])))
    return report


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def render(report: Dict[str, Any]) -> str:
    lines = []  # type: List[str]
    lines.append("SESSION AUTOPSY  (last %d days)" % report["window_days"])
    lines.append(
        "files: %d   lines: %d   failures: %d   retry loops: %d   corrections: %d"
        % (report["files_scanned"], report["lines"], report["failures"],
           report["retry_loops"], len(report["corrections"]))
    )
    if report["files_scanned"] == 0:
        lines.append("")
        lines.append("No transcripts found. Point --log-dir at a session folder.")
        return "\n".join(lines)

    lines.append("")
    if report["loops"]:
        lines.append("RETRY LOOPS  (2+ failed tool calls in a row)")
        for item in report["loops"]:
            lines.append("  - %s lines %s-%s  (%d failures)"
                         % (Path(item["file"]).name, item["start_line"],
                            item["end_line"], item["failures"]))
    else:
        lines.append("RETRY LOOPS: none.")

    lines.append("")
    if report["corrections"]:
        lines.append("USER CORRECTIONS")
        for item in report["corrections"]:
            lines.append("  - %s:%s  %s"
                         % (Path(item["file"]).name, item["line"], item["text"]))
    else:
        lines.append("USER CORRECTIONS: none.")

    top = list(report["skill_refs"].items())[:15]
    lines.append("")
    if top:
        lines.append("SKILL REFERENCES")
        for name, count in top:
            lines.append("  - %-32s %d" % (name[:32], count))
    else:
        lines.append("SKILL REFERENCES: none.")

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
        prog="session_autopsy.py",
        description="Extract retry loops, corrections and skill hits from agent logs.",
    )
    parser.add_argument("--log-dir", action="append", default=[], metavar="DIR",
                        help="additional session log root (repeatable)")
    parser.add_argument("--home", default=None, metavar="DIR",
                        help="home directory used for the default log roots")
    parser.add_argument("--days", type=int, default=7, metavar="N",
                        help="only files modified in the last N days (0 = all)")
    parser.add_argument("--limit", type=int, default=40, metavar="N",
                        help="scan at most N files, newest first (0 = all)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--version", action="version",
                        version="session_autopsy %s" % VERSION)
    args = parser.parse_args(argv)

    if args.days < 0:
        parser.error("--days must be >= 0")
    if args.limit < 0:
        parser.error("--limit must be >= 0")

    report = scan(log_dirs=args.log_dir, days=args.days, limit=args.limit,
                  home=args.home)
    if args.json:
        output(json.dumps(report, indent=2))
    else:
        output(render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
