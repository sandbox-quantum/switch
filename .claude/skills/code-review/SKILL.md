---
name: code-review
description: How to review code changes, diffs, or pull requests in Switch and emit machine-readable `switch-review-findings` blocks for the local flight recorder. Use when reviewing a diff, branch, or PR for correctness, reliability, security, concurrency, or style issues.
---

# Code review

Review the requested diff, files, or pull request carefully. Focus on concrete bugs, broken invariants, race conditions, error-handling gaps, security issues, and regressions rather than stylistic nitpicks.

Write a concise human-readable summary first, then end the review with a single fenced `switch-review-findings` JSON array listing every actionable finding.

## Output format

Each entry in the JSON array must be an object with these fields:

- `file_path`: repo-relative path using forward slashes (e.g. `console/packages/agent-providers/src/host/flight-recorder.ts`)
- `line_start`: 1-based starting line number (integer)
- `line_end`: 1-based ending line number (integer, `>= line_start`)
- `severity`: one of `critical`, `high`, `medium`, `low`
- `category`: short category such as `correctness`, `reliability`, `security`, `concurrency`, `performance`, or `style`
- `invariant`: the specific rule or promise that is violated, written so it stands on its own
- `suggested_fix`: concise, actionable change that restores the invariant

If there are no actionable findings, emit an empty array (`[]`).

## Example

```switch-review-findings
[
  {
    "file_path": "core/switch_core/delivery/router.py",
    "line_start": 142,
    "line_end": 158,
    "severity": "high",
    "category": "reliability",
    "invariant": "Every outbound HTTP request must specify an explicit timeout so a stalled peer cannot block the delivery loop.",
    "suggested_fix": "Pass timeout=httpx.Timeout(10.0) when constructing the client request."
  },
  {
    "file_path": "console/packages/agent-providers/src/host/flight-recorder.ts",
    "line_start": 895,
    "line_end": 902,
    "severity": "medium",
    "category": "correctness",
    "invariant": "Failed tool edits must not be recorded as applied file edits or open the follow-up-after-edit window.",
    "suggested_fix": "Check event.item.status === 'completed' before emitting edit_snapshot and record failed edits as tool_event."
  }
]
```
