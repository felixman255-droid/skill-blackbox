# skill-blackbox

**Telemetry, trigger anti-cannibalization, and post-mortem self-healing for Claude Code & OpenAI Codex CLI skills.**

Your agent loads every installed skill description into context on every
session. After a few months you have forty of them, half of them trigger on
the same request, and nobody knows which ones actually fire. `skill-blackbox`
is a local, deterministic audit that answers three questions in one command:
*what is colliding, what is dead weight, and what did the last failed session
try to do?*

No API keys, no network calls, no third-party packages. Python 3.8+ on
Windows, macOS and Linux.

## The problem

- **Trigger shadowing.** Two skills both say "build React components", so the
  model picks one at random. The other never fires, and you cannot tell which
  one won.
- **Context bloat / parasite skills.** A skill with a 900-word body and zero
  hits in a month still costs tokens on every session, because its
  description is always on.
- **Cross-agent drift.** The same skill is installed for Claude and for Codex,
  the two copies have quietly diverged, and one of them still calls
  `TodoWrite` or hardcodes `C:\Users\...`.
- **Dead session logs.** The transcript that would explain a failure loop is
  a 40 MB JSONL file you will never open by hand.

## Install

```bash
npx skills add felixman255-droid/skill-blackbox
```

The skill installs from the repository root, where `SKILL.md` lives. Prefer a
manual, offline copy? Clone the repo and point your agent at the folder:

```bash
git clone https://github.com/felixman255-droid/skill-blackbox.git
```

Nothing is compiled and nothing is installed globally. The scripts run
straight from the clone.

## Quickstart

```bash
python scripts/blackbox.py
```

Add `--extra-dir "<path>"` for skill folders outside the standard locations,
`--days 14` to widen the session window, or `--json` for machine output.

Real output from a three-skill demo ecosystem (one HIGH collision, two broad
descriptions, one retry loop):

```text
+------------------------------------------------------------------+
|                  SKILL BLACKBOX // AUDIT REPORT                  |
+------------------------------------------------------------------+
|  ECOSYSTEM HEALTH SCORE : 68 / 100  [NEEDS TUNING]               |
|  Skills Scanned         : 3 (Extra 3)                            |
|  Always-On Context Cost : ~93 tokens/session                     |
|  Trigger Collisions     : 1 HIGH, 0 MEDIUM                       |
|  Broad Hijackers        : 2                                      |
|  Quarantine Candidates  : 0 parasite skills (0 hits in 7d)       |
|  Parity & Link Issues   : 2                                      |
|  Session Retry Loops    : 1 (last 7 days)                        |
+------------------------------------------------------------------+

TRIGGER COLLISIONS
  [HIGH  ] frontend-component-maker <-> react-ui-builder  1.000

BROAD HIJACKERS
  - frontend-component-maker  (4 generic verbs, 18 words)
  - react-ui-builder  (4 generic verbs, 18 words)

PARITY & LINK PROBLEMS
  - parity-demo  [absolute_path] hardcoded user path: C:\Users\
  - parity-demo  [agent_specific] agent-specific token: TodoWrite

SESSION POST-MORTEM  (last 7 days, 1 file(s))
  retry loops: 1   corrections: 1
  - loop at session.jsonl lines 2-3 (2 failures)
  - correction at session.jsonl:4  wrong, do not use PowerShell

NEXT ACTIONS
  1. Rewrite the 1 HIGH collision pair(s) with mutually exclusive
     "Use ONLY when ..." / "Do NOT trigger for ..." clauses.
  ...
```

Every run is read-only. The tool never edits a skill, a log or an instruction
file; it prints what to change and leaves the diff to you.

## Architecture

| Script | Responsibility |
| - | - |
| `scripts/collision_radar.py` | Discovers skills in `.claude/skills`, `.agents/skills`, `.codex/skills` (current directory and home) plus any `--extra-dir`, parses frontmatter without PyYAML, and scores every description pair as `0.45 * Jaccard + 0.55 * TF-IDF cosine`. HIGH >= 0.32, MEDIUM >= 0.18. Flags broad hijackers: no exclusion clause and either 4+ generic verbs or 60+ words. |
| `scripts/session_autopsy.py` | Streams recent `.jsonl` transcripts from `~/.claude/projects` and `~/.codex/sessions` line by line. Counts consecutive tool failures (retry loops), explicit user corrections in English and Portuguese, and real skill references (`skills/<name>/SKILL.md`, `/name`, `$name`). |
| `scripts/roi_linter.py` | Crosses passive token cost (`len(description) // 4`) and body cost with observed hits. Flags quarantine candidates (0 hits and >45 passive or >1200 body tokens), non-standard frontmatter keys, broken relative links, hardcoded home paths, and agent-specific tokens. |
| `scripts/blackbox.py` | Runs all three engines in-process, computes the 0-100 Ecosystem Health Score, prints the shareable ASCII report, and optionally gates CI with `--fail-under`. |

## Health Score

Each finding has a weight. Counts are density-normalised by
`10 / max(skills, 10)`, then each category is capped:

| Finding | Weight | Category cap |
| - | - | - |
| HIGH trigger collision | -12 each | -30 |
| MEDIUM trigger collision | -5 each | -15 |
| Broad hijacker without an exclusion clause | -6 each | -15 |
| Quarantine candidate | -4 each | -10 |
| Parity problem (agent-specific token, hardcoded path, broken link, name conflict) | -3 each | -10 |
| Session retry loop | -2 each | -5 |

The caps sum to 85, so the score lives between 15 and 100. That is deliberate:
a 231-skill ecosystem with 23 HIGH collisions should not read the same as one
with 230, and a score stuck at 0 stops being a progress meter. With
normalisation, 23 HIGH collisions in 231 skills costs about what one HIGH
collision costs in ten skills, and the number keeps moving as the ecosystem
gets cleaned up.

Status bands: **HEALTHY** >= 85, **GOOD** >= 70, **NEEDS TUNING** >= 55,
**CRITICAL** below that.

`--fail-under N` exits 1 when the score is below `N`, which is enough to put
the audit in CI.

## How detection works

- **Similarity** uses only the positive clause of a description. Everything
  from the first `Do NOT trigger`, `not for`, `não use` (and similar markers)
  onward is removed before tokenizing, so a well-scoped skill is not punished
  for the exclusions that make it well-scoped.
- **Duplicates are collapsed.** The same skill installed once for Claude and
  once for Codex is one skill for audit purposes when the descriptions match.
  When they differ, both are kept and flagged as a name conflict.
- **Loops are tool-level.** A retry loop is two or more failed tool results in
  a row, ignoring assistant commentary between them. Failure signals are
  structural (`is_error`, non-zero `exit_code`, error status) plus a small set
  of unambiguous text patterns (`exit code: 1`, `command not found`,
  `Traceback`).
- **Corrections are user-authored only.** Tool output is never scanned for
  corrections, and messages longer than 800 characters are ignored so a long
  design discussion cannot be mistaken for a correction.

## Output is encoding-proof

The report frame is pure ASCII (`+ - |`) and every box line is forced to
ASCII, so a Windows console on any code page cannot break it. On a pipe, the
scripts switch stdout to UTF-8 with replacement so a redirected run never
raises `UnicodeEncodeError`. `--json` is ASCII-escaped and always valid JSON.

## Tests

```bash
python -m unittest discover -s tests -v
```

Fifteen tests cover the required scenarios end to end: overlapping
descriptions produce a HIGH collision and two broad hijackers, a transcript
with two consecutive failures and a correction produces a retry loop, a skill
with `TodoWrite` and `C:\Users\...` is flagged and the score drops by exactly
6, a large messy ecosystem stays above the floor instead of saturating at
zero, plus the ASCII frame, `--fail-under`, the days window, nested list
frontmatter and non-ASCII content.

## License

MIT. See [LICENSE](LICENSE).
