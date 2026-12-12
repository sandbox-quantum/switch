"""Deterministic pull-request risk classifier for PR Review Express.

Protected-path detection, diff size thresholds, and CI failure checks are
evaluated deterministically in Python so prompt-injected PR descriptions or
diffs can never downgrade a high-risk PR (e.g., touching `auth/`,
`migrations/`, or `.github/workflows/`) into the Express lane.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import Literal

RiskTier = Literal["low", "medium", "high"]
CiState = Literal["passing", "failing", "pending", "unavailable"]

DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    "auth/**",
    "**/auth/**",
    "migrations/**",
    "**/migrations/**",
    ".github/workflows/**",
    "**/security/**",
    "**/*secret*",
    "**/*.sql",
)

EXPRESS_MAX_LOC = 40
EXPRESS_MAX_FILES = 3
HIGH_RISK_MIN_LOC = 400


@dataclass(frozen=True)
class PrRiskInput:
    changed_files: Sequence[str]
    additions: int
    deletions: int
    ci_state: CiState = "unavailable"
    ai_findings_count: int = 0
    protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS


@dataclass(frozen=True)
class PrRiskAssessment:
    tier: RiskTier
    total_loc: int
    protected_hits: tuple[str, ...]
    reasons: tuple[str, ...]
    express_eligible: bool


def match_protected_paths(
    changed_files: Sequence[str],
    protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
) -> tuple[str, ...]:
    """Return every changed file matching any protected path pattern or prefix."""
    hits: list[str] = []
    for raw_path in changed_files:
        path = raw_path.strip()
        while path.startswith("./"):
            path = path[2:]
        path = path.lstrip("/")
        if not path:
            continue
        lowered = path.lower()
        for raw_pattern in protected_paths:
            pattern = raw_pattern.strip()
            while pattern.startswith("./"):
                pattern = pattern[2:]
            pattern = pattern.lstrip("/").lower()
            if not pattern:
                continue
            # Support both glob patterns (`**/auth/**`, `*.sql`) and simple
            # directory prefixes (`billing/`, `auth/`).
            if pattern.endswith("/"):
                matched = lowered.startswith(pattern) or f"/{pattern}" in lowered
            else:
                matched = fnmatch(lowered, pattern) or fnmatch(
                    f"/{lowered}", f"/{pattern}"
                )
            if matched:
                hits.append(path)
                break
    return tuple(hits)


def classify_pr_risk(pr: PrRiskInput) -> PrRiskAssessment:
    """Deterministically classify a pull request into `low`, `medium`, or `high`.

    Rules (evaluated strictly in order; LLM findings can only escalate risk,
    never downgrade a deterministic high-risk classification):
    1. Any protected path hit OR total LOC >= HIGH_RISK_MIN_LOC -> `high`.
    2. CI failing OR pending -> at least `medium` (never Express).
    3. Total LOC <= EXPRESS_MAX_LOC AND files <= EXPRESS_MAX_FILES AND
       CI == `passing` AND ai_findings_count == 0 -> `low` (Express-eligible).
    4. Otherwise -> `medium`.
    """
    total_loc = max(0, pr.additions) + max(0, pr.deletions)
    hits = match_protected_paths(pr.changed_files, pr.protected_paths)
    reasons: list[str] = []

    if hits:
        reasons.append(f"touches protected path(s): {', '.join(hits)}")
    if total_loc >= HIGH_RISK_MIN_LOC:
        reasons.append(f"large diff ({total_loc} lines >= {HIGH_RISK_MIN_LOC})")

    if hits or total_loc >= HIGH_RISK_MIN_LOC:
        return PrRiskAssessment(
            tier="high",
            total_loc=total_loc,
            protected_hits=hits,
            reasons=tuple(reasons),
            express_eligible=False,
        )

    if pr.ci_state == "failing":
        reasons.append("CI checks are failing")
    elif pr.ci_state == "pending":
        reasons.append("CI checks are still running")
    elif pr.ci_state == "unavailable":
        reasons.append("CI check status unavailable")

    if pr.ai_findings_count > 0:
        reasons.append(f"{pr.ai_findings_count} AI review finding(s) flagged")

    if total_loc > EXPRESS_MAX_LOC:
        reasons.append(
            f"diff size ({total_loc} lines) exceeds Express threshold ({EXPRESS_MAX_LOC})"
        )
    if len(pr.changed_files) > EXPRESS_MAX_FILES:
        reasons.append(
            f"{len(pr.changed_files)} files changed exceeds Express threshold ({EXPRESS_MAX_FILES})"
        )

    express_eligible = (
        total_loc <= EXPRESS_MAX_LOC
        and len(pr.changed_files) <= EXPRESS_MAX_FILES
        and pr.ci_state == "passing"
        and pr.ai_findings_count == 0
    )
    if express_eligible:
        return PrRiskAssessment(
            tier="low",
            total_loc=total_loc,
            protected_hits=(),
            reasons=("small diff, safe paths, CI passing, 0 findings",),
            express_eligible=True,
        )
    return PrRiskAssessment(
        tier="medium",
        total_loc=total_loc,
        protected_hits=(),
        reasons=tuple(reasons) or ("standard code review",),
        express_eligible=False,
    )
