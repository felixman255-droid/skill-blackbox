"""Tests for the skill-blackbox audit engine.

Standard library only. Run with:

    python -m unittest discover -s tests -v
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def write_skill(root, name, description, body="# Skill\n", extra=""):
    """Create <root>/<name>/SKILL.md with a minimal, valid frontmatter."""
    safe_description = description.replace('"', '\\"')
    content = (
        "---\n"
        "name: %s\n"
        'description: "%s"\n'
        "%s"
        "---\n"
        "\n"
        "%s\n" % (name, safe_description, extra, body)
    )
    write_text(Path(root) / name / "SKILL.md", content)
    return Path(root) / name


def write_jsonl(path, records):
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    write_text(Path(path), "\n".join(lines) + "\n")


def run_script(name, *args, **kwargs):
    cwd = kwargs.pop("cwd", None)
    if kwargs:
        raise AssertionError("unexpected keyword arguments: %r" % (kwargs,))
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    command = [sys.executable, str(SCRIPTS / name)] + [str(arg) for arg in args]
    completed = subprocess.run(
        command,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return (
        completed.returncode,
        completed.stdout.decode("utf-8", "replace"),
        completed.stderr.decode("utf-8", "replace"),
    )


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def cli(self, script, *args):
        # Run from the sandbox so discovery never sees the real machine.
        return run_script(script, "--home", str(self.home), *args, cwd=self.root)

    def json_cli(self, script, *args):
        code, out, err = self.cli(script, *args, "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)


DESC_A = (
    "Build and style React UI components for dashboards, generating reusable "
    "frontend components with responsive layouts and accessible design"
)
DESC_B = (
    "Build and style frontend components for dashboards, generating reusable "
    "React UI components with responsive layouts and accessible design"
)


class CollisionRadarTests(Base):
    def test_overlapping_descriptions_are_high_and_broad(self):
        skills = self.root / "skills"
        write_skill(skills, "react-ui-builder", DESC_A)
        write_skill(skills, "frontend-component-maker", DESC_B)

        report = self.json_cli("collision_radar.py", "--extra-dir", skills)

        self.assertEqual(report["summary"]["skills"], 2)
        self.assertEqual(len(report["collisions"]), 1)
        pair = report["collisions"][0]
        self.assertEqual(pair["severity"], "HIGH")
        self.assertGreaterEqual(pair["score"], 0.32)
        self.assertEqual(pair["a"], "frontend-component-maker")
        self.assertEqual(pair["b"], "react-ui-builder")

        hijackers = {skill["name"] for skill in report["skills"]
                     if skill["broad_hijacker"]}
        self.assertEqual(hijackers, {"react-ui-builder", "frontend-component-maker"})

    def test_negative_clause_is_stripped_and_prevents_hijacker(self):
        skills = self.root / "skills"
        write_skill(
            skills,
            "scoped-skill",
            "Build React components. Do NOT trigger for general coding tasks.",
        )
        report = self.json_cli("collision_radar.py", "--extra-dir", skills)
        skill = report["skills"][0]
        self.assertTrue(skill["has_negative_clause"])
        self.assertFalse(skill["broad_hijacker"])
        self.assertNotIn("Do NOT trigger", skill["positive"])

    def test_missing_frontmatter_is_reported_not_fatal(self):
        skills = self.root / "skills"
        write_text(skills / "broken" / "SKILL.md", "# No frontmatter here\n")
        report = self.json_cli("collision_radar.py", "--extra-dir", skills)
        self.assertEqual(report["summary"]["invalid"], 1)
        self.assertTrue(report["skills"][0]["frontmatter_errors"])

    def test_list_frontmatter_is_parsed(self):
        skills = self.root / "skills"
        write_text(
            skills / "listed" / "SKILL.md",
            "---\n"
            "name: listed\n"
            'description: "Handle release notes. Do NOT trigger for code."\n'
            "triggers:\n"
            "  - release\n"
            "  - changelog\n"
            "---\n"
            "\n"
            "# Body\n",
        )
        report = self.json_cli("collision_radar.py", "--extra-dir", skills)
        self.assertEqual(report["summary"]["invalid"], 0)
        self.assertIn("triggers", report["skills"][0]["meta_keys"])


class SessionAutopsyTests(Base):
    def build_log(self, records=None, name="session.jsonl"):
        logs = self.root / "logs"
        write_jsonl(logs / name, records or [
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Bash",
                 "input": {"command": "cat .claude/skills/parity-demo/SKILL.md"}}]}},
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "is_error": True,
                 "content": "PowerShell is not recognized"}]}},
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "is_error": True,
                 "content": "command failed again"}]}},
            {"type": "user", "message": {"role": "user",
                                         "content": "wrong, do not use PowerShell"}},
        ])
        return logs

    def test_two_consecutive_failures_and_a_correction(self):
        logs = self.build_log()
        report = self.json_cli("session_autopsy.py", "--log-dir", logs, "--days", "7")

        self.assertEqual(report["files_scanned"], 1)
        self.assertGreaterEqual(report["retry_loops"], 1)
        self.assertEqual(report["failures"], 2)
        corrections = " ".join(item["text"] for item in report["corrections"])
        self.assertIn("do not use PowerShell", corrections)
        self.assertGreaterEqual(report["skill_refs"].get("parity-demo", 0), 1)

    def test_files_outside_the_window_are_ignored(self):
        logs = self.build_log()
        old = time.time() - 30 * 86400
        os.utime(str(logs / "session.jsonl"), (old, old))

        report = self.json_cli("session_autopsy.py", "--log-dir", logs, "--days", "7")
        self.assertEqual(report["files_scanned"], 0)
        self.assertEqual(report["retry_loops"], 0)


class RoiLinterTests(Base):
    def build_fixture(self):
        skills = self.root / "skills"
        write_skill(
            skills,
            "parity-demo",
            "Audit one deployment pipeline and report the failing stage. "
            "Do NOT trigger for general coding tasks.",
            body=(
                "# Parity demo\n"
                "\n"
                "Track the work with TodoWrite before editing.\n"
                "\n"
                "Config lives at C:\\Users\\Test\\file.py on the author machine.\n"
            ),
        )
        logs = self.root / "logs"
        write_jsonl(logs / "session.jsonl", [
            {"type": "user", "message": {"role": "user",
                                         "content": "run .claude/skills/parity-demo/SKILL.md"}},
        ])
        return skills, logs

    def test_agent_specific_and_absolute_path_are_flagged(self):
        skills, logs = self.build_fixture()
        report = self.json_cli(
            "roi_linter.py", "--extra-dir", skills, "--log-dir", logs, "--days", "7"
        )
        skill = report["skills"][0]
        codes = {problem["code"] for problem in skill["problems"]}
        self.assertEqual(codes, {"agent_specific", "absolute_path"})
        self.assertFalse(skill["quarantine"])
        self.assertEqual(skill["hits"], 1)

    def test_quarantine_candidate_needs_zero_hits_and_a_big_footprint(self):
        skills = self.root / "skills"
        write_skill(
            skills,
            "parasite",
            "Build, create, generate, design, implement and manage many things "
            "for any project without any exclusion clause",
            body="# Parasite\n\n" + ("token heavy body. " * 300),
        )
        report = self.json_cli("roi_linter.py", "--extra-dir", skills, "--days", "7")
        skill = report["skills"][0]
        self.assertEqual(skill["hits"], 0)
        self.assertTrue(skill["quarantine"])


class UnifiedReportTests(Base):
    def build_fixture(self):
        skills = self.root / "skills"
        write_skill(
            skills,
            "parity-demo",
            "Audit one deployment pipeline and report the failing stage. "
            "Do NOT trigger for general coding tasks.",
            body=(
                "# Parity demo\n"
                "\n"
                "Track the work with TodoWrite before editing.\n"
                "\n"
                "Config lives at C:\\Users\\Test\\file.py on the author machine.\n"
            ),
        )
        logs = self.root / "logs"
        write_jsonl(logs / "session.jsonl", [
            {"type": "user", "message": {"role": "user",
                                         "content": "run .claude/skills/parity-demo/SKILL.md"}},
        ])
        return skills, logs

    def test_score_deducts_parity_problems(self):
        skills, logs = self.build_fixture()
        report = self.json_cli(
            "blackbox.py", "--extra-dir", skills, "--log-dir", logs, "--days", "7"
        )
        self.assertEqual(report["score"], 94)
        self.assertEqual(report["status"], "HEALTHY")
        self.assertEqual(report["parity"]["problems"], 2)

    def test_ascii_box_matches_json_score(self):
        skills, logs = self.build_fixture()
        code, out, err = self.cli(
            "blackbox.py", "--extra-dir", skills, "--log-dir", logs, "--days", "7"
        )
        self.assertEqual(code, 0, err)
        lines = out.replace("\r\n", "\n").split("\n")
        self.assertTrue(lines[0].startswith("+---"), lines[0])
        self.assertTrue(lines[0].endswith("+"), lines[0])
        box = [line for line in lines if line.startswith("|")]
        self.assertTrue(box)
        for line in box:
            line.encode("ascii")  # the frame must never depend on a code page
        self.assertIn("SKILL BLACKBOX // AUDIT REPORT", out)
        self.assertIn("ECOSYSTEM HEALTH SCORE : 94 / 100  [HEALTHY]", out)

    def test_fail_under_turns_the_score_into_a_gate(self):
        skills, logs = self.build_fixture()
        args = ("--extra-dir", skills, "--log-dir", logs, "--days", "7")
        code, _, _ = self.cli("blackbox.py", *args, "--fail-under", "95")
        self.assertEqual(code, 1)
        code, _, _ = self.cli("blackbox.py", *args, "--fail-under", "90")
        self.assertEqual(code, 0)

    def test_empty_ecosystem_scores_one_hundred(self):
        report = self.json_cli("blackbox.py")
        self.assertEqual(report["score"], 100)
        self.assertEqual(report["status"], "HEALTHY")
        self.assertEqual(report["skills"]["total"], 0)


class ScoreModelTests(unittest.TestCase):
    def setUp(self):
        if str(SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SCRIPTS))
        import blackbox

        self.blackbox = blackbox

    def make_report(self, total, high=0, medium=0, hijackers=0,
                    quarantine=0, parity=0, loops=0):
        return {
            "skills": {"total": total},
            "collisions": {"high": high, "medium": medium},
            "hijackers": [{}] * hijackers,
            "quarantine": [{}] * quarantine,
            "parity": {"problems": parity},
            "sessions": {"retry_loops": loops},
        }

    def test_small_ecosystems_keep_the_linear_weights(self):
        report = self.blackbox.score_report(self.make_report(total=3, high=1))
        self.assertEqual(report["score"], 88)
        self.assertEqual(report["normalization"]["divisor"], 10)

    def test_large_messy_ecosystems_do_not_saturate_at_zero(self):
        report = self.blackbox.score_report(
            self.make_report(total=231, high=23, medium=64, hijackers=109,
                             quarantine=154, parity=251, loops=9)
        )
        self.assertGreaterEqual(report["score"], 15)
        self.assertLessEqual(report["score"], 85)
        self.assertEqual(report["normalization"]["divisor"], 231)
        for item in report["deductions"]:
            self.assertLessEqual(item["points"], item["cap"])


class EncodingTests(Base):
    def test_non_ascii_content_never_crashes_or_corrupts_json(self):
        skills = self.root / "skills"
        write_skill(
            skills,
            "acentuado",
            "Ação concluída — 日本語 and an emoji",
            body="# Ação\n\nConteúdo com acentuação e 日本語.\n",
        )
        code, out, err = self.cli("collision_radar.py", "--extra-dir", skills, "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["skills"][0]["name"], "acentuado")
        self.assertIn("ação", report["skills"][0]["description"].lower())

        code, out, err = self.cli("collision_radar.py", "--extra-dir", skills)
        self.assertEqual(code, 0, err)
        self.assertIn("acentuado", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
