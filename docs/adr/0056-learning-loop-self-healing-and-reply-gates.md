# 0056: Learning loop, self-healing and reply gates ship with the department

Status: Accepted
Decision date: 2026-12-18
Recorded date: 2026-12-18
Owner: Department maintainers
Supersedes: None
Superseded by: None

## Context

The owner asked for the way the department learns, works and improves to be portable: the same on every machine
and for every expertise, with nothing tied to one project. A project-free kit already described that method (an
improvement loop, general lessons, a self-improvement and a self-healing procedure, learning-file templates, a
Learning loop for every role and a set of reply gates). The department shipped none of it: workers had no shared
lessons to read, nothing recorded misses or decisions on a machine, and interrupted work had no recovery procedure.

## Decision

- The core method and the general lessons ship as autonomous-development references (`core-method.md`,
  `lessons.md`) and are linked from autonomous-development, craftsman and frank. They name no project, tool,
  company, person or path.
- Two skills join the department: `self-improvement` (corrections, decisions, review metrics, lessons, promoting a
  twice-missed rule to a hook, the daily shrink pass) and `self-healing` (interrupted agents, resets, orphaned
  processes, low resources, failed routine steps, denials, stale state).
- Learning-file templates (misses, decisions, knowledge, metrics, ledger, handoff) ship inside self-improvement.
  `scripts/install.py install` places each template in `.ai-department/learning/` of the target only when that file
  is absent. These files belong to the user: they are not in the ownership manifest, are never overwritten, and
  uninstall leaves them in place. Plugin users copy the templates themselves.
- Every Frank role ends with a Learning loop: read the core method, the lessons and the machine's learning files
  first, self-check before handing back, and end the hand-back with a LESSONS section.
- The reply gates (question, fact, over-engineering, no-schedule, stable claim) ship as
  `skills/self-improvement/scripts/reply_gates.py`, an opt-in Stop hook. It blocks a stop once, passes when the hook
  is already active, and passes on any error.
- QA environment and long-run guidance the delivery reference lacked is merged into `delivery.md`; tiers, rounds,
  snapshots and gates keep their existing Utopia contracts.

## Alternatives considered

- Let the installer write the Stop hook into Claude settings: rejected. The installer never edits account or
  project settings (ADR 0001), and an automatic hook would change every reply without the user's choice.
  `--stop-hook` prints the exact entry instead.
- Track learning files in the ownership manifest: rejected. Uninstall would delete the user's learning, and any
  edit would make the next update refuse as "installed file changed".
- Keep one learning folder per assistant (`.claude/`, `.codex/`): rejected. Learning belongs to the machine, so both
  assistants share one folder.
- A sync service for learning across machines: not built. Each machine keeps its own files; shared lessons move
  through this repository.

## Consequences

- Workers start every task with the same written lessons and leave what they learned in one place per machine.
- The core method asks for the option that adds the least; craftsman keeps "simplicity breaks ties between equally
  capable designs". Where they differ, the owner's goal and decisions decide.
- The reply gates are pattern checks on wording. They can block a harmless reply once (a second stop passes) and
  can miss a guess phrased in other words.
- A learning file created by another program between the installer's plan and its write would be replaced; the
  plan and the write run under the same target lock.

## Verification and review

`tests/test_reply_gates.py` covers each gate (blocks once, passes on `stop_hook_active`, passes on unreadable input
and never raises). `tests/test_install.py` covers seeding only absent learning files, keeping user edits on
reinstall and after uninstall, and the printed Stop hook entry. `scripts/package_plugin.py --check` proves the
plugin matches the canonical sources. Live model behaviour with the new instructions is not measured.

## Revisit when

The gates block too many harmless replies, a learning file format needs a migration, or the owner wants learning
shared across machines.
