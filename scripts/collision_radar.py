#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Trigger collision radar for local agent skills.

Scans the skill directories used by Claude Code (``.claude/skills``), the
shared ``.agents/skills`` convention and OpenAI Codex (``.codex/skills``),
parses each ``SKILL.md`` frontmatter without PyYAML, and scores every pair of
descriptions for overlap.

A pair is scored as ``0.45 * Jaccard + 0.55 * TF-IDF cosine`` over the
positive clause of each description (everything before the first exclusion
marker such as "Do NOT trigger" or "not for"). HIGH is >= 0.32, MEDIUM is
>= 0.18.

A skill is a *broad hijacker* when its description has no exclusion clause
and either lists four or more generic task verbs or runs past forty words.

Usage:
    python scripts/collision_radar.py [--extra-dir DIR] [--home DIR] [--json]

Zero third-party dependencies. Python 3.8+.
"""

import argparse
import json
import math
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

VERSION = "1.0.0"

DEFAULT_SKILL_DIRS = (
    (".claude", "skills"),
    (".agents", "skills"),
    (".codex", "skills"),
)

SOURCE_BY_DIR = {
    ".claude": "claude",
    ".agents": "agents",
    ".codex": "codex",
}

SKIP_DIRS = frozenset((
    ".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv",
    "dist", "build", "site-packages", ".tox", ".mypy_cache", ".pytest_cache",
))

HIGH_THRESHOLD = 0.32
MEDIUM_THRESHOLD = 0.18
JACCARD_WEIGHT = 0.45
COSINE_WEIGHT = 0.55

BROAD_MIN_VERBS = 4
BROAD_LONG_WORDS = 60

MAX_DISCOVERY_DEPTH = 3

STOPWORDS = frozenset("""
a about above after again against all am an and any are as at be because been
before being below between both but by can could did do does doing down during
each few for from further had has have having he her here hers him his how i if
in into is it its itself just me more most my no nor not now of off on once only
or other our out over own same she should so some such than that the their them
then there these they this those through to too under until up very was we were
what when where which while who whom why will with within without would you your
yours via per also each every using used use
""".split())

# Exclusions: the positive clause ends at the earliest of these markers.
NEGATIVE_MARKERS = (
    "do not trigger",
    "don't trigger",
    "do not use",
    "don't use",
    "do not invoke",
    "do not call",
    "do not apply",
    "not for",
    "not intended",
    "not meant",
    "never trigger",
    "never use",
    "not to be used",
    "avoid using",
    "exclude",
    "não use",
    "nao use",
    "não dispare",
    "nao dispare",
    "não acione",
    "nao acione",
    "não utilize",
    "nao utilize",
    "não é para",
    "nao e para",
    "não serve para",
    "nao serve para",
    "não sirva para",
    "nao sirva para",
)

_GENERIC_VERBS = frozenset("""
add analyze analyse apply assist audit automate build check clean configure
convert create debug define delete deploy design detect develop document edit
ensure explain extract fix format generate handle help implement improve
inspect install integrate list maintain manage migrate modify monitor move
optimize optimise orchestrate organize organise parse plan process provide
read recommend refactor remove rename render review run scaffold scan search
send set setup show split style suggest summarize summarise support sync test
track transform translate update validate verify write
""".split())


# --------------------------------------------------------------------------
# Frontmatter
# --------------------------------------------------------------------------

def _scalar(value: str) -> str:
    """Convert a YAML scalar to a plain string, without a YAML library."""
    value = value.strip()
    if not value:
        return ""
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        body = value[1:-1]
        body = body.replace("\\\\", "\\").replace('\\"', '"')
        body = body.replace("\\n", "\n").replace("\\t", "\t")
        return body
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    return value


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _skip_blank(lines: Sequence[str], index: int) -> int:
    while index < len(lines) and not lines[index].strip():
        index += 1
    return index


def _parse_block_scalar(lines: Sequence[str], index: int, indent: int,
                        style: str) -> Tuple[str, int]:
    collected = []  # type: List[str]
    while index < len(lines):
        nxt = lines[index]
        if not nxt.strip():
            collected.append("")
            index += 1
            continue
        if _line_indent(nxt) <= indent:
            break
        collected.append(nxt)
        index += 1
    while collected and not collected[-1].strip():
        collected.pop()
    indents = [_line_indent(item) for item in collected if item.strip()]
    trim = min(indents) if indents else 0
    stripped = [item[trim:] if len(item) >= trim else "" for item in collected]
    if style.startswith(">"):
        return " ".join(part.strip() for part in stripped if part.strip()), index
    return "\n".join(stripped), index


def _parse_mapping(lines: Sequence[str], index: int, indent: int,
                   errors: List[str]) -> Tuple[Dict[str, Any], int]:
    data = {}  # type: Dict[str, Any]
    while index < len(lines):
        raw = lines[index]
        number = index + 2  # 1-based line number in SKILL.md
        if not raw.strip() or raw.strip().startswith("#"):
            index += 1
            continue
        current = _line_indent(raw)
        text = raw.strip()
        if current < indent:
            break
        if current > indent:
            errors.append("line %d: unexpected indentation" % number)
            index += 1
            continue
        if text == "-" or text.startswith("- "):
            break

        key, separator, value = text.partition(":")
        if not separator:
            errors.append("line %d: expected 'key: value'" % number)
            index += 1
            continue
        key = key.strip()
        value = value.strip()
        index += 1
        if not key:
            errors.append("line %d: empty key" % number)
            continue

        if value in ("|", ">", "|-", ">-", "|+", ">+"):
            data[key], index = _parse_block_scalar(lines, index, indent, value)
            continue

        if value == "":
            child_index = _skip_blank(lines, index)
            if child_index < len(lines) and _line_indent(lines[child_index]) > indent:
                child_indent = _line_indent(lines[child_index])
                if lines[child_index].strip().startswith("-"):
                    data[key], index = _parse_list(lines, child_index, child_indent, errors)
                else:
                    data[key], index = _parse_mapping(lines, child_index, child_indent, errors)
            else:
                data[key] = ""
                index = child_index
            continue

        # A plain scalar may wrap over more-indented lines.
        while index < len(lines):
            nxt = lines[index]
            if not nxt.strip():
                index += 1
                continue
            if _line_indent(nxt) <= indent:
                break
            value = (value + " " + nxt.strip()).strip()
            index += 1
        data[key] = _scalar(value)

    return data, index


def _parse_list(lines: Sequence[str], index: int, indent: int,
                errors: List[str]) -> Tuple[List[Any], int]:
    items = []  # type: List[Any]
    while index < len(lines):
        raw = lines[index]
        number = index + 2
        if not raw.strip() or raw.strip().startswith("#"):
            index += 1
            continue
        current = _line_indent(raw)
        text = raw.strip()
        if current < indent:
            break
        if current > indent:
            errors.append("line %d: unexpected indentation" % number)
            index += 1
            continue
        if not (text == "-" or text.startswith("- ")):
            break

        rest = text[1:].strip()
        index += 1

        if not rest:
            child_index = _skip_blank(lines, index)
            if child_index < len(lines) and _line_indent(lines[child_index]) > indent:
                child_indent = _line_indent(lines[child_index])
                if lines[child_index].strip().startswith("-"):
                    child, index = _parse_list(lines, child_index, child_indent, errors)
                else:
                    child, index = _parse_mapping(lines, child_index, child_indent, errors)
                items.append(child)
            else:
                items.append("")
                index = child_index
            continue

        if ":" in rest and not rest.startswith(("'", '"')):
            key, _, value = rest.partition(":")
            key = key.strip()
            item = {key: _scalar(value)}  # type: Dict[str, Any]
            while index < len(lines):
                nxt = lines[index]
                if not nxt.strip():
                    index += 1
                    continue
                nindent = _line_indent(nxt)
                if nindent <= indent:
                    break
                ntext = nxt.strip()
                if ntext == "-" or ntext.startswith("- "):
                    child, index = _parse_list(lines, index, nindent, errors)
                    item[key] = child
                    continue
                nkey, nseparator, nvalue = ntext.partition(":")
                if not nseparator:
                    index += 1
                    continue
                item[nkey.strip()] = _scalar(nvalue)
                index += 1
            items.append(item)
            continue

        items.append(_scalar(rest))

    return items, index


def parse_frontmatter_block(block: str) -> Tuple[Dict[str, Any], List[str]]:
    """Parse the YAML subset used by SKILL.md frontmatter, without PyYAML.

    Supports nested mappings, block sequences (including lists of mappings),
    quoted scalars, plain-scalar continuations and ``|`` / ``>`` block
    scalars. Unknown shapes are reported in the error list instead of raising.
    """
    lines = block.split("\n")
    errors = []  # type: List[str]
    data, index = _parse_mapping(lines, 0, 0, errors)
    while index < len(lines):
        text = lines[index].strip()
        if text and not text.startswith("#"):
            errors.append("line %d: unexpected content" % (index + 2))
        index += 1
    return data, errors


def parse_skill(text: str) -> Tuple[Dict[str, Any], str, List[str]]:
    """Split a SKILL.md into (frontmatter, body, errors)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text, ["missing YAML frontmatter (line 1 must be ---)"]
    closing = None
    for index in range(1, len(lines)):
        if lines[index].strip() in ("---", "..."):
            closing = index
            break
    if closing is None:
        return {}, text, ["unterminated YAML frontmatter"]
    data, errors = parse_frontmatter_block("\n".join(lines[1:closing]))
    body = "\n".join(lines[closing + 1:])
    if not data.get("name"):
        errors.append("frontmatter has no name")
    if not data.get("description"):
        errors.append("frontmatter has no description")
    return data, body, errors


# --------------------------------------------------------------------------
# Text analysis
# --------------------------------------------------------------------------

def normalize(text: str) -> str:
    """Lowercase, strip accents and collapse whitespace."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(text.lower().split())


def tokenize(text: str) -> List[str]:
    tokens = re.findall(r"[a-z0-9]+", normalize(text))
    return [token for token in tokens if len(token) >= 2 and token not in STOPWORDS]


def split_positive(description: str) -> Tuple[str, str]:
    """Return (positive clause, exclusion clause)."""
    text = " ".join((description or "").split())
    lowered = text.lower()
    cut = len(text)
    for marker in NEGATIVE_MARKERS:
        found = lowered.find(marker)
        if 0 <= found < cut:
            cut = found
    positive = text[:cut].strip(" ,;.:-|")
    negative = text[cut:].strip() if cut < len(text) else ""
    return positive, negative


def verb_key(token: str) -> Optional[str]:
    """Return the canonical generic verb for a token, or None."""
    if token in _GENERIC_VERBS:
        return token
    if token.endswith("s") and token[:-1] in _GENERIC_VERBS:
        return token[:-1]
    if token.endswith("es") and token[:-2] in _GENERIC_VERBS:
        return token[:-2]
    if token.endswith("ed") and token[:-2] in _GENERIC_VERBS:
        return token[:-2]
    if token.endswith("ing"):
        base = token[:-3]
        if base in _GENERIC_VERBS:
            return base
        if base + "e" in _GENERIC_VERBS:
            return base + "e"
    return None


def generic_verbs(tokens: Sequence[str]) -> List[str]:
    found = set()  # type: set
    for token in tokens:
        key = verb_key(token)
        if key:
            found.add(key)
    return sorted(found)


def jaccard(left: Sequence[str], right: Sequence[str]) -> float:
    a, b = set(left), set(right)
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def tfidf_vectors(documents: Sequence[Sequence[str]]) -> List[Dict[str, float]]:
    document_frequency = {}  # type: Dict[str, int]
    for tokens in documents:
        for token in set(tokens):
            document_frequency[token] = document_frequency.get(token, 0) + 1
    total = float(len(documents))
    vectors = []  # type: List[Dict[str, float]]
    for tokens in documents:
        term_frequency = {}  # type: Dict[str, int]
        for token in tokens:
            term_frequency[token] = term_frequency.get(token, 0) + 1
        vector = {}  # type: Dict[str, float]
        for token, count in term_frequency.items():
            inverse = math.log((1.0 + total) / (1.0 + document_frequency[token])) + 1.0
            vector[token] = count * inverse
        vectors.append(vector)
    return vectors


def cosine(left: Dict[str, float], right: Dict[str, float]) -> float:
    if not left or not right:
        return 0.0
    dot = sum(value * right.get(token, 0.0) for token, value in left.items())
    norm_left = math.sqrt(sum(value * value for value in left.values()))
    norm_right = math.sqrt(sum(value * value for value in right.values()))
    if norm_left == 0.0 or norm_right == 0.0:
        return 0.0
    return dot / (norm_left * norm_right)


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------

def find_skill_files(root: Path, max_depth: int = MAX_DISCOVERY_DEPTH) -> List[Path]:
    """Find SKILL.md files under ``root``, never descending into a skill."""
    results = []  # type: List[Path]

    def walk(directory: Path, depth: int) -> None:
        skill_file = directory / "SKILL.md"
        if skill_file.is_file():
            results.append(skill_file)
            return
        if depth >= max_depth:
            return
        try:
            children = sorted(directory.iterdir())
        except OSError:
            return
        for child in children:
            if not child.is_dir():
                continue
            if child.name in SKIP_DIRS or child.name.startswith("."):
                continue
            walk(child, depth + 1)

    walk(Path(root), 0)
    return results


def candidate_roots(home: Path, cwd: Path,
                    extra_dirs: Optional[Iterable[str]] = None
                    ) -> List[Tuple[Path, str]]:
    roots = []  # type: List[Tuple[Path, str]]
    seen = set()  # type: set

    for base in (cwd, home):
        for parent, child in DEFAULT_SKILL_DIRS:
            path = Path(base) / parent / child
            if not path.is_dir():
                continue
            key = str(path.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            roots.append((path, SOURCE_BY_DIR[parent]))

    for raw in extra_dirs or ():
        path = Path(raw).expanduser()
        if not path.is_dir():
            continue
        key = str(path.resolve()).lower()
        if key in seen:
            continue
        seen.add(key)
        roots.append((path, "extra"))

    return roots


def load_skill(skill_file: Path, source: str) -> Dict[str, Any]:
    try:
        text = skill_file.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return {
            "name": skill_file.parent.name,
            "path": str(skill_file),
            "directory": str(skill_file.parent),
            "source": source,
            "description": "",
            "positive": "",
            "has_negative_clause": False,
            "generic_verbs": [],
            "word_count": 0,
            "passive_tokens": 0,
            "body_tokens": 0,
            "body": "",
            "meta_keys": [],
            "frontmatter_errors": ["cannot read file: %s" % exc],
            "broad_hijacker": False,
            "positive_tokens": [],
            "duplicate_installs": [],
        }

    data, body, errors = parse_skill(text)
    name = str(data.get("name") or skill_file.parent.name).strip() or skill_file.parent.name
    description = data.get("description") or ""
    if not isinstance(description, str):
        description = str(description)
    positive, negative = split_positive(description)
    tokens = tokenize(positive)
    verbs = generic_verbs(tokens)
    words = len(positive.split())
    has_negative = bool(negative)
    broad = (not has_negative) and (
        len(verbs) >= BROAD_MIN_VERBS or words >= BROAD_LONG_WORDS
    )

    return {
        "name": name,
        "path": str(skill_file),
        "directory": str(skill_file.parent),
        "source": source,
        "description": description,
        "positive": positive,
        "has_negative_clause": has_negative,
        "generic_verbs": verbs,
        "word_count": words,
        "passive_tokens": len(description) // 4,
        "body_tokens": len(body) // 4,
        "body": body,
        "meta_keys": sorted(str(key) for key in data.keys()),
        "frontmatter_errors": errors,
        "broad_hijacker": broad,
        "positive_tokens": tokens,
        "duplicate_installs": [],
    }


def discover_skills(home: Optional[Path] = None, cwd: Optional[Path] = None,
                    extra_dirs: Optional[Iterable[str]] = None
                    ) -> List[Dict[str, Any]]:
    home = Path(home) if home else Path.home()
    cwd = Path(cwd) if cwd else Path.cwd()
    skills = []  # type: List[Dict[str, Any]]
    seen = set()  # type: set

    for root, source in candidate_roots(home, cwd, extra_dirs):
        for skill_file in find_skill_files(root):
            key = str(skill_file.parent.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            skills.append(load_skill(skill_file, source))

    # The same skill is often installed once per agent. Identical copies are
    # one skill for audit purposes; same name with a different description is
    # real cross-agent drift and both copies are kept.
    order = {"claude": 0, "agents": 1, "codex": 2, "extra": 3}
    skills.sort(key=lambda item: (order.get(item["source"], 9),
                                  item["path"].lower()))
    unique = []  # type: List[Dict[str, Any]]
    by_name = {}  # type: Dict[str, Dict[str, Any]]
    for skill in skills:
        key = skill["name"].lower()
        if key in by_name:
            first = by_name[key]
            if skill["description"].strip() == first["description"].strip():
                first["duplicate_installs"].append(skill["path"])
                continue
        else:
            by_name[key] = skill
        unique.append(skill)

    unique.sort(key=lambda item: (item["name"].lower(), item["path"].lower()))
    return unique


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def public_skill(skill: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "name": skill["name"],
        "path": skill["path"],
        "source": skill["source"],
        "description": skill["description"],
        "positive": skill["positive"],
        "has_negative_clause": skill["has_negative_clause"],
        "generic_verbs": skill["generic_verbs"],
        "word_count": skill["word_count"],
        "passive_tokens": skill["passive_tokens"],
        "body_tokens": skill["body_tokens"],
        "meta_keys": skill["meta_keys"],
        "frontmatter_errors": skill["frontmatter_errors"],
        "broad_hijacker": skill["broad_hijacker"],
        "duplicate_installs": skill["duplicate_installs"],
    }


def analyze(skills: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    documents = [skill["positive_tokens"] for skill in skills]
    vectors = tfidf_vectors(documents)
    collisions = []  # type: List[Dict[str, Any]]

    for left in range(len(skills)):
        for right in range(left + 1, len(skills)):
            if skills[left]["name"].lower() == skills[right]["name"].lower():
                continue
            overlap = jaccard(documents[left], documents[right])
            angle = cosine(vectors[left], vectors[right])
            score = JACCARD_WEIGHT * overlap + COSINE_WEIGHT * angle
            if score >= HIGH_THRESHOLD:
                severity = "HIGH"
            elif score >= MEDIUM_THRESHOLD:
                severity = "MEDIUM"
            else:
                continue
            collisions.append({
                "a": skills[left]["name"],
                "b": skills[right]["name"],
                "a_path": skills[left]["path"],
                "b_path": skills[right]["path"],
                "score": round(score, 4),
                "jaccard": round(overlap, 4),
                "cosine": round(angle, 4),
                "severity": severity,
            })

    collisions.sort(key=lambda item: (-item["score"], item["a"], item["b"]))
    sources = {}  # type: Dict[str, int]
    for skill in skills:
        sources[skill["source"]] = sources.get(skill["source"], 0) + 1

    summary = {
        "skills": len(skills),
        "high": sum(1 for item in collisions if item["severity"] == "HIGH"),
        "medium": sum(1 for item in collisions if item["severity"] == "MEDIUM"),
        "broad_hijackers": sum(1 for skill in skills if skill["broad_hijacker"]),
        "invalid": sum(1 for skill in skills if skill["frontmatter_errors"]),
        "duplicates": sum(len(skill["duplicate_installs"]) for skill in skills),
        "sources": sources,
        "always_on_tokens": sum(skill["passive_tokens"] for skill in skills),
    }

    return {
        "version": VERSION,
        "skills": [public_skill(skill) for skill in skills],
        "collisions": collisions,
        "summary": summary,
    }


def render(report: Dict[str, Any]) -> str:
    summary = report["summary"]
    lines = []  # type: List[str]
    lines.append("TRIGGER COLLISION RADAR")
    lines.append(
        "skills: %d   high: %d   medium: %d   broad hijackers: %d   invalid: %d"
        % (summary["skills"], summary["high"], summary["medium"],
           summary["broad_hijackers"], summary["invalid"])
    )
    sources = ", ".join("%s %d" % (key, value)
                        for key, value in sorted(summary["sources"].items()))
    if sources:
        lines.append("sources: %s" % sources)
    lines.append("")

    lines.append("SKILLS SCANNED")
    for skill in report["skills"][:15]:
        flags = []  # type: List[str]
        if skill["broad_hijacker"]:
            flags.append("broad")
        if skill["frontmatter_errors"]:
            flags.append("invalid")
        suffix = ("  [" + ", ".join(flags) + "]") if flags else ""
        lines.append("  - %-32s %-6s ~%d tokens%s"
                     % (skill["name"][:32], skill["source"],
                        skill["passive_tokens"], suffix))
    if len(report["skills"]) > 15:
        lines.append("  ... and %d more" % (len(report["skills"]) - 15))
    if not report["skills"]:
        lines.append("  (none found)")
    lines.append("")

    if not report["collisions"]:
        lines.append("No collisions above the MEDIUM threshold (%.2f)."
                     % MEDIUM_THRESHOLD)
    else:
        width = max([len(item["a"]) for item in report["collisions"]]
                    + [len(item["b"]) for item in report["collisions"]] + [8])
        width = min(width, 34)
        lines.append("COLLISIONS  (0.45 * jaccard + 0.55 * tf-idf cosine)")
        for item in report["collisions"]:
            lines.append(
                "  [%-6s] %-*s <-> %-*s  %.3f"
                % (item["severity"], width, item["a"][:width],
                   width, item["b"][:width], item["score"])
            )

    hijackers = [skill for skill in report["skills"] if skill["broad_hijacker"]]
    lines.append("")
    if hijackers:
        lines.append("BROAD HIJACKERS  (no exclusion clause, broad trigger surface)")
        for skill in hijackers:
            lines.append(
                "  - %s  (%d generic verbs, %d words)"
                % (skill["name"], len(skill["generic_verbs"]), skill["word_count"])
            )
    else:
        lines.append("BROAD HIJACKERS: none.")

    invalid = [skill for skill in report["skills"] if skill["frontmatter_errors"]]
    if invalid:
        lines.append("")
        lines.append("FRONTMATTER ERRORS")
        for skill in invalid:
            lines.append("  - %s: %s" % (skill["name"], "; ".join(skill["frontmatter_errors"])))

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
        prog="collision_radar.py",
        description="Detect trigger collisions between local agent skills.",
    )
    parser.add_argument("--extra-dir", action="append", default=[], metavar="DIR",
                        help="additional directory containing skills (repeatable)")
    parser.add_argument("--home", default=None, metavar="DIR",
                        help="home directory used for discovery (default: your home)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--version", action="version",
                        version="collision_radar %s" % VERSION)
    args = parser.parse_args(argv)

    skills = discover_skills(home=args.home, extra_dirs=args.extra_dir)
    report = analyze(skills)
    if args.json:
        output(json.dumps(report, indent=2))
    else:
        output(render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
