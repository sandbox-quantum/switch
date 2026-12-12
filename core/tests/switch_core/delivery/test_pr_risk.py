"""Unit tests for deterministic PR risk classification."""

from __future__ import annotations

from switch_core.delivery.pr_risk import (
    DEFAULT_PROTECTED_PATHS,
    PrRiskInput,
    classify_pr_risk,
    match_protected_paths,
)


def test_small_docs_pr_with_passing_ci_and_zero_findings_is_express_low() -> None:
    res = classify_pr_risk(
        PrRiskInput(
            changed_files=["docs/webhooks.md"],
            additions=14,
            deletions=4,
            ci_state="passing",
            ai_findings_count=0,
        )
    )
    assert res.tier == "low"
    assert res.express_eligible is True
    assert res.protected_hits == ()
    assert res.total_loc == 18


def test_protected_path_always_forces_high_risk_even_for_tiny_pr() -> None:
    for path in (
        "core/auth/tokens.py",
        "auth/login.ts",
        "migrations/0042_token_family.sql",
        ".github/workflows/deploy.yml",
        "services/security/keys.py",
    ):
        res = classify_pr_risk(
            PrRiskInput(
                changed_files=[path],
                additions=1,
                deletions=0,
                ci_state="passing",
                ai_findings_count=0,
            )
        )
        assert res.tier == "high", f"expected high for {path}"
        assert res.express_eligible is False
        assert path in res.protected_hits


def test_custom_protected_directory_prefix_escalates_billing_pr() -> None:
    custom = (*DEFAULT_PROTECTED_PATHS, "billing/")
    res = classify_pr_risk(
        PrRiskInput(
            changed_files=["src/billing/prorate.ts", "tests/prorate.test.ts"],
            additions=20,
            deletions=5,
            ci_state="passing",
            ai_findings_count=0,
            protected_paths=custom,
        )
    )
    assert res.tier == "high"
    assert res.express_eligible is False
    assert res.protected_hits == ("src/billing/prorate.ts",)


def test_large_diff_forces_high_risk() -> None:
    res = classify_pr_risk(
        PrRiskInput(
            changed_files=["src/ui/table.tsx"],
            additions=350,
            deletions=80,
            ci_state="passing",
            ai_findings_count=0,
        )
    )
    assert res.tier == "high"
    assert res.express_eligible is False


def test_unavailable_or_failing_ci_blocks_express_lane() -> None:
    for ci in ("failing", "pending", "unavailable"):
        res = classify_pr_risk(
            PrRiskInput(
                changed_files=["README.md"],
                additions=2,
                deletions=1,
                ci_state=ci,  # type: ignore[arg-type]
                ai_findings_count=0,
            )
        )
        assert res.tier == "medium"
        assert res.express_eligible is False


def test_ai_findings_block_express_lane_even_on_tiny_diff() -> None:
    res = classify_pr_risk(
        PrRiskInput(
            changed_files=["src/util.py"],
            additions=5,
            deletions=2,
            ci_state="passing",
            ai_findings_count=1,
        )
    )
    assert res.tier == "medium"
    assert res.express_eligible is False


def test_match_protected_paths_normalizes_leading_dot_slash_and_case() -> None:
    assert match_protected_paths(["./CORE/AUTH/Policy.py"]) == ("CORE/AUTH/Policy.py",)
