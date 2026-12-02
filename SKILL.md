---
name: skill-blackbox
description: Audit, debug, and self-heal your local agent skills ecosystem across Claude Code and OpenAI Codex CLI. Use ONLY when the user asks to audit installed skills, detect trigger collisions/shadowing, analyze failed agent sessions/logs to patch skills or CLAUDE.md/AGENTS.md, check cross-agent compatibility, or reduce skill token bloat. Do NOT trigger for general coding tasks, creating a brand-new skill from scratch, or normal debugging of application code.
license: MIT
compatibility: Works with Claude Code, OpenAI Codex CLI, Cursor, and Gemini CLI on Windows, macOS, and Linux (requires Python 3.8+).
metadata:
  version: "1.0.0"
  category: observability
---

# Skill Blackbox — Telemetry, Anti-Cannibalization & Self-Healing

You are running **Skill Blackbox**, a local diagnostic and self-healing engine for the `SKILL.md` ecosystem. Always run the deterministic Python scripts in `scripts/` instead of manually reading raw session logs or dozens of skill files into context.

## Execution Commands

1. **Full Ecosystem Audit & Health Score (Default)**:
   ```bash
   python scripts/blackbox.py
   ```

   *Append `--extra-dir "<path>"` if the user keeps skills in custom folders (e.g., `F:\skills`). Append `--json` for structured machine output.*

2. **Individual Modules (when requested specifically)**:
   * Trigger collisions only: `python scripts/collision_radar.py`
   * Session post-mortem only: `python scripts/session_autopsy.py --days 7 --limit 15`
   * Context diet & cross-agent linter only: `python scripts/roi_linter.py --days 14`

## Surgical Patching Protocol

After inspecting the script report:

1. **Fix Trigger Shadowing**: For any `HIGH` collision pair, rewrite the `description` fields of the overlapping `SKILL.md` files with mutually exclusive `Use ONLY when...` and `Do NOT trigger for...` boundaries.
2. **Heal Post-Mortem Failures**: For repeated error loops or user corrections detected in session logs, propose a minimal `git diff`-style patch targeting the responsible `SKILL.md`, `CLAUDE.md`, or `AGENTS.md`.
3. **Quarantine Parasite Skills**: For skills with `0` observed hits and high passive token footprint, recommend tightening their trigger or setting `disable-model-invocation: true` (Claude Code).
4. **Enforce Cross-Agent Parity**: Replace hardcoded agent-specific tool names (`Task(`, `TodoWrite`, `AskUserQuestion`, `apply_patch`, `update_plan`) or hardcoded user home paths (`C:\Users\...`, `/Users/...`) with portable instructions.

**Safety Rule**: Always present proposed file changes as a clear diff and ask for user confirmation before overwriting any file.
