# Trace Explorer

Local, browser-only visualizer for `debugmas` trace logs. It is intentionally dependency-free:
open [index.html](index.html) in a Chromium-based browser, choose a folder, and the app recursively
discovers every file named `trace.jsonl` inside it.

Nothing is uploaded. Run names, solvers, task outcomes, counts, events, and token totals are all
parsed from the selected trace files; the viewer does not assume a particular result directory,
task set, or number of runs.

The selected run gets a method-aware display:

- `workflow` follows localization, edits, public checks and review.
- `single_agent` shows tool calls and submissions in a single conversation.
- `mas_blackboard` and `mas_blackboard_no_evidence` show assignments and shared observations.
- `mas_debate` and `mas_debate_self_review` show candidate reviews and selection.
- `mas_sequential` is supported for older ConDefects traces.

Task outcomes and candidate attempts have separate filters. The attempt filter keeps the events
that led to accepted or rejected submissions, so an investigator can isolate a retry cycle.

Large prompts and test payloads are hidden behind expandable controls and truncated in the view so
that opening a trace remains responsive.

Repository traces are grouped by run, dataset, solver, task, and repeat. The dialogue
shows role assignments, evidence from the blackboard, patch submissions and reviews.
Its verdict comes from the final independent grade. Use **Replay** to play events
in order and **Watch trace live** in compatible browsers to follow a local JSONL file.
