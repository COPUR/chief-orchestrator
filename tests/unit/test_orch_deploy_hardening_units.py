"""Unit tests (ORCH-7 TDD): deploy/intake hardening, environment-backed secrets & Twelve-Factor deliverable."""
from __future__ import annotations

import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_intake_compose_enforces_hardening_and_environment_secrets() -> None:
    doc = yaml.safe_load((ROOT / "deploy/intake/compose.yaml").read_text(encoding="utf-8"))
    svc = doc["services"]["intake-http"]
    assert svc["user"] == "10001:10001"
    assert svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["tmpfs"]
    assert svc["mem_limit"] == "512m"
    assert svc["cpus"] == 1
    assert svc["ports"] == ["127.0.0.1:8770:8770"]
    assert "/healthz" in " ".join(svc["healthcheck"]["test"])
    assert "environment" in doc["secrets"]["chief.orch.intake-mcp-tokens"]


def test_intake_dockerfile_digest_pinned_and_non_root() -> None:
    df = (ROOT / "deploy/intake/Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM\s+\S+@sha256:[0-9a-f]{64}$", df, re.M)
    assert re.search(r"^USER\s+chief$", df, re.M)


def test_deliverable_orch_exists_with_twelve_factor_table_and_no_secrets() -> None:
    path = ROOT / "docs/DELIVERABLE-ORCH.md"
    assert path.exists(), "docs/DELIVERABLE-ORCH.md is required for ORCH-7"
    text = path.read_text(encoding="utf-8")
    assert "http://127.0.0.1:8770" in text
    assert "Twelve-Factor" in text
    for factor in ("I.", "II.", "III.", "IV.", "V.", "VI.", "VII.", "VIII.", "IX.", "X.", "XI.", "XII."):
        assert factor in text, f"missing Twelve-Factor row {factor}"
    assert not re.search(r"(ghp_[A-Za-z0-9]{20,}|cio_[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{20,})", text)
