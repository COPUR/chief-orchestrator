"""Spec-contract verification tests for PLT-747 (nightly ML locked eval v2m hash alignment).

Trace: PLT-747 / UC-PLT-747 / PLT-FS-747 / PLT-F-747.
Spec-only contract tests: verifies acceptance specs agree with the live v2m locked eval hash
without modifying runtime behavior.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from orchestrator import nightly_ml as NML  # noqa: E402

PLT_747_FEATURE = REPO_ROOT / "features" / "nightly_eval_v2m_acceptance_spec.feature"
NIGHTLY_FEATURE = REPO_ROOT / "tests" / "acceptance" / "features" / "plt" / "95_nightly_ml_timer_colab_mcp.feature"
NIGHTLY_SH = REPO_ROOT / "deploy" / "vm" / "nightly-ml" / "nightly.sh"
NIGHTLY_TRAIN = REPO_ROOT / "deploy" / "vm" / "nightly-ml" / "nightly_train.py"

OUTDATED_V2_EVAL_SHA256 = "af738183476df6cbfb1ad8fd22395697a9134e0006aaacd40b09b0c72bb9f78a"
_EVAL_SPEC_RE = re.compile(r"locked eval (v2m|v2)\s+with expected SHA-256\s+([0-9a-f]{64})", re.IGNORECASE)
_SH_SHA_RE = re.compile(r'readonly\s+EVAL_SHA="([0-9a-f]{64})"')
_TRAIN_SHA_RE = re.compile(r'LOCKED_EVAL_SHA\s*=\s*"([0-9a-f]{64})"')


def verify_acceptance_spec_eval_contract(
    spec_text: str,
    *,
    expected_version: str = "v2m",
    expected_sha256: str = NML.LOCKED_EVAL_V2_SHA256,
) -> tuple[str, str]:
    """Fail closed if acceptance spec eval version or SHA-256 drifts from the live locked eval."""
    if OUTDATED_V2_EVAL_SHA256 in spec_text:
        raise ValueError(
            f"Locked eval hash drift: acceptance spec still references outdated v2 hash {OUTDATED_V2_EVAL_SHA256[:12]}... "
            f"(expected live {expected_version} hash {expected_sha256[:12]}...)"
        )
    m = _EVAL_SPEC_RE.search(spec_text)
    if not m:
        raise ValueError(
            f"Locked eval hash drift: acceptance spec missing 'locked eval {expected_version} with expected SHA-256 <sha256>'"
        )
    found_ver, found_sha = m.group(1).lower(), m.group(2).lower()
    if found_ver != expected_version.lower():
        raise ValueError(
            f"Locked eval version drift: spec declares {found_ver!r}, expected live {expected_version!r}"
        )
    if found_sha != expected_sha256.lower():
        raise ValueError(
            f"Locked eval hash drift: spec has {found_sha[:12]}..., expected live {expected_version} hash {expected_sha256[:12]}..."
        )
    return found_ver, found_sha


def test_plt_747_gherkin_feature_declares_all_three_scenarios() -> None:
    """Gherkin source of truth defines all three PLT-747 scenarios."""
    assert PLT_747_FEATURE.is_file(), f"Missing Gherkin feature: {PLT_747_FEATURE}"
    text = PLT_747_FEATURE.read_text(encoding="utf-8")
    for token in (
        "@PLT-747",
        "@UC-PLT-747",
        "@PLT-FS-747",
        "@PLT-F-747",
        "Scenario: Spec references v2m locked eval hash",
        "Scenario: Contract test fails on hash drift",
        "Scenario: No runtime code modified",
    ):
        assert token in text, f"Missing expected Gherkin token: {token}"


def test_nightly_acceptance_spec_matches_live_v2m_locked_eval_hash() -> None:
    """Scenario 1: Nightly ML acceptance spec matches live v2m hash across nightly_ml, nightly_train, and nightly.sh."""
    sh_match = _SH_SHA_RE.search(NIGHTLY_SH.read_text(encoding="utf-8"))
    train_match = _TRAIN_SHA_RE.search(NIGHTLY_TRAIN.read_text(encoding="utf-8"))
    assert sh_match is not None and train_match is not None
    live_sha = NML.LOCKED_EVAL_V2_SHA256
    assert sh_match.group(1) == live_sha
    assert train_match.group(1) == live_sha
    assert live_sha != OUTDATED_V2_EVAL_SHA256

    spec_text = NIGHTLY_FEATURE.read_text(encoding="utf-8")
    ver, sha = verify_acceptance_spec_eval_contract(spec_text, expected_version="v2m", expected_sha256=live_sha)
    assert ver == "v2m"
    assert sha == live_sha
    assert OUTDATED_V2_EVAL_SHA256 not in spec_text


def test_spec_verifier_fails_closed_on_hash_or_version_drift() -> None:
    """Scenario 2: Mismatched eval hash, outdated v2 hash, wrong version, or missing hash fails closed with drift diagnostic."""
    live_sha = NML.LOCKED_EVAL_V2_SHA256
    bad_sha = "0" * 64

    with pytest.raises(ValueError, match="drift"):
        verify_acceptance_spec_eval_contract(
            f"Given locked eval v2m with expected SHA-256 {bad_sha}",
            expected_version="v2m",
            expected_sha256=live_sha,
        )

    with pytest.raises(ValueError, match="outdated v2"):
        verify_acceptance_spec_eval_contract(
            f"Given locked eval v2 with expected SHA-256 {OUTDATED_V2_EVAL_SHA256}",
            expected_version="v2m",
            expected_sha256=live_sha,
        )

    with pytest.raises(ValueError, match="version drift"):
        verify_acceptance_spec_eval_contract(
            f"Given locked eval v2 with expected SHA-256 {live_sha}",
            expected_version="v2m",
            expected_sha256=live_sha,
        )

    with pytest.raises(ValueError, match="missing"):
        verify_acceptance_spec_eval_contract("Feature: empty", expected_version="v2m", expected_sha256=live_sha)


def test_plt_747_scope_guard_forbids_runtime_changes_when_comparing_branch_diff() -> None:
    """Scenario 3: Spec-only scope validator rejects any runtime file under src/ or deploy/."""
    allowed_prefixes = ("features/", "tests/", "regression/", "docs/")

    def validate_changed_paths(paths: list[str]) -> list[str]:
        return [p for p in paths if not p.startswith(allowed_prefixes)]

    assert validate_changed_paths(
        [
            "features/nightly_eval_v2m_acceptance_spec.feature",
            "tests/acceptance/features/plt/95_nightly_ml_timer_colab_mcp.feature",
            "tests/unit/test_nightly_eval_v2m_acceptance_spec.py",
            "regression/chief-orch.manifest",
        ]
    ) == []
    assert validate_changed_paths(["src/orchestrator/nightly_ml.py"]) == ["src/orchestrator/nightly_ml.py"]

    proc = subprocess.run(
        ["git", "diff", "--name-only", "origin/main...HEAD"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        changed = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        # Enforce spec-only diff when running on the PLT-747 docs branch
        branch_proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if branch_proc.returncode == 0 and "plt-747" in branch_proc.stdout.strip().lower():
            assert validate_changed_paths(changed) == [], f"Runtime files must not be modified: {changed}"
