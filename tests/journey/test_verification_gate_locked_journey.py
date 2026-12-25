"""Locked journey (UC-PLT-70 / PLT-FS-21 / PLT-F115): Independent PR verification gate.

Owner mandate (owner, 16:29 TSİ, phone chat, 25 Dec 2026):
"Olmaz öyle güven, esas denetim şart" (no trust-based checks; independent audit is mandatory).

Public interface contract (must be satisfied without guessing):
1. Module `orchestrator.verification_gate`:
   - `sign_evidence(payload: dict, signing_key: str) -> dict`
     Pure HMAC-SHA256 signer. Requires non-empty `signing_key` (raises `ValueError` if empty).
     Returns a copy of `payload` with `"algorithm": "hmac-sha256"` and 64-hex `"signature"`.
     Never embeds `signing_key` in the returned dict.
   - `verify_evidence(evidence: dict | None, *, expected_head_sha: str, signing_key: str,
                      ci_status: dict | None = None, min_coverage: float = 85.0) -> dict`
     Pure deterministic verifier. Rejects missing evidence, advisory/pre-push evidence
     (`authority != "independent_container"` or `advisory is True`), missing/forged/tampered
     HMAC-SHA256 signatures, stale SHAs (`head_sha != expected_head_sha` or
     `checked_out_sha != expected_head_sha`), container isolation breaches
     (`reused_workspace is True` or non-empty `mounted_secrets`), any failed or missing suite
     among `("full", "regression", "bdd")` (`exit_code != 0` or `failed > 0` or `passed <= 0`),
     GitHub CI missing/empty/red/disagreeing (`ci_status` missing, `checks` empty, or
     `ci_status.get("ok") is not True`), bundle coverage `< min_coverage`, any module in
     `coverage["modules"]` `< min_coverage` (or empty `modules`), and any open `[BLOCKER]`
     finding in `findings` (`[STANDARD]` findings remain advisory).
     Returns:
       `{"ok": bool, "status": "GREEN" | "RED", "head_sha": str | None,
         "expected_head_sha": str, "signature_valid": bool, "ci_agreed": bool,
         "bundle_coverage_pct": float | None, "min_module_coverage_pct": float | None,
         "low_coverage_modules": list[str], "failed_suites": list[str],
         "blocker_findings": list[str], "findings": list[str], "reasons": list[str]}`
     where `reasons` uses machine codes including `"missing_evidence"`,
     `"advisory_evidence_rejected"`, `"invalid_signature"`, `"stale_sha"`,
     `"isolation_violation"`, `"suite_failed"`, `"ci_disagreement"`,
     `"bundle_coverage_below_85"`, `"module_coverage_below_85"`, `"open_blocker_finding"`.
   - `run_independent_verification(cfg: dict, *, repo: str, pr_number: int, head_sha: str,
         card_id: str | None = None, ci_status: dict | None = None,
         container_runner: Callable[[dict], dict],
         gh_poster: Callable[[str, int, str], Any] | None = None,
         kaneo_poster: Callable[[str, str], Any] | None = None,
         clock: Any | None = None) -> dict`
     Reads per-repo verification commands (`full`, `regression`, `bdd`), container image,
     timeout, minimum coverage, Kaneo rate limit (`<= 1.0` req/s), and `signing_key_file`
     from `cfg["verification_gate"]` (loaded through `orchestrator.config.load`).
     Invokes `container_runner(spec)` with:
       `{"repo": repo, "pr_number": pr_number, "head_sha": head_sha, "image": str,
         "fresh_checkout": True, "mounts": [], "env": dict[str, str],
         "network_enabled": False, "commands": {"full": [...], "regression": [...], "bdd": [...]},
         "timeout_s": int}`
     with zero host secrets in `env` and zero workspace mounts. Signs the resulting evidence
     (`authority="independent_container"`), evaluates via `verify_evidence`, posts a secret-free
     anonymous summary to PR (`gh_poster(repo, pr_number, summary)`) and Kaneo
     (`kaneo_poster(card_id, summary)`), throttles Kaneo calls to `<= 1` request/s via `clock`
     (`monotonic()` / `sleep(s)`), honours `Retry-After` on HTTP 429, and returns:
       `{**verdict, "evidence": signed_evidence, "summary": str,
         "pr_commented": bool, "kaneo_commented": bool}`.
   - `reset_kaneo_rate_limiter() -> None` (resets module-level Kaneo throttle timestamp if any).
2. Module `orchestrator.mergegates`:
   - `"independent_verification"` is included in `ORDER`.
   - `merge_gates(ci, ap, tdd, sec, pol, threshold=THRESHOLD, verification=None, head_sha=None)`
     sets `"independent_verification"` to `True` only when `verification` is a green verified
     result (`ok is True`, `status == "GREEN"`, `signature_valid is True`, `ci_agreed is True`,
     `ci.get("ok") is True`, `bundle_coverage_pct >= 85.0`, `min_module_coverage_pct >= 85.0`,
     no `blocker_findings`/`failed_suites`/`reasons`, matching `head_sha` when provided, and
     signed `evidence` with `authority == "independent_container"`), failing closed (`False`)
     when `verification` is `None`, stale, unsigned/forged, or red.

Locked: never edit, skip, xfail, or weaken this file.
"""
from __future__ import annotations

import copy
import email.message
import importlib
import io
import json
import urllib.error
from pathlib import Path

import yaml

from orchestrator import config as C
from orchestrator import mergegates as MG

REPO = Path(__file__).resolve().parents[2]
REPO_SLUG = "COPUR/chief-orchestrator"
HEAD_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
OLD_SHA = "1111111122222222333333334444444455555555"
SIGNING_KEY = "vg-hmac-signing-key-test-only-9876543210"

EXPECTED_COMMANDS = {
    "full": ["pytest", "tests/unit", "tests/functional", "-q"],
    "regression": ["pytest", "--manifest", "regression/chief-orch.manifest", "-q"],
    "bdd": ["pytest", "tests/acceptance", "tests/journey", "-q"],
}

GREEN_CI = {
    "ok": True,
    "checks": [
        {"name": "docs-and-hygiene", "conclusion": "SUCCESS"},
        {"name": "shift-left-security", "conclusion": "SUCCESS"},
    ],
}


def _vg():
    return importlib.import_module("orchestrator.verification_gate")


def _merge_dict(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _cfg(tmp_path: Path, overrides: dict | None = None) -> dict:
    cfg_src = REPO / "config/orchestrator.yaml"
    base = yaml.safe_load((cfg_src if cfg_src.exists() else C.DEFAULT_FILE).read_text(encoding="utf-8"))
    key_file = tmp_path / "verification-signing.key"
    key_file.write_text(SIGNING_KEY + "\n", encoding="utf-8")
    kaneo_secret = tmp_path / "kaneo.env"
    kaneo_secret.write_text("KANEO_API_KEY=sentinel-kaneo-not-for-container\n", encoding="utf-8")
    overlay = _merge_dict(
        {
            "paths": {"var_dir": str(tmp_path / "var")},
            "release": {"store": "file", "file_dir": str(tmp_path / "events"), "var_dir": str(tmp_path / "rv")},
            "intake": {
                "store_dir": str(tmp_path / "intake"),
                "secrets": {"dir": str(tmp_path / "secrets"), "keychain": False},
            },
            "reports": {
                "dir": str(tmp_path / "reports"),
                "kpi_file": str(tmp_path / "kpi.json"),
                "sweep_file": str(tmp_path / "sweep.jsonl"),
                "junit_file": str(tmp_path / "junit.xml"),
                "steward_audit": str(tmp_path / "steward.jsonl"),
            },
            "vm_dispatch": {"kaneo_secret_file": str(kaneo_secret)},
            "verification_gate": {
                "signing_key_file": str(key_file),
                "min_coverage_pct": 85.0,
                "kaneo_max_rps": 1.0,
                "timeout_s": 900,
                "image": "python:3.12-slim",
                "repos": {
                    REPO_SLUG: {
                        "image": "python:3.12-slim",
                        "timeout_s": 900,
                        "commands": copy.deepcopy(EXPECTED_COMMANDS),
                    }
                },
            },
        },
        overrides or {},
    )
    cfg_file = tmp_path / "orchestrator.test.yaml"
    cfg_file.write_text(yaml.safe_dump(_merge_dict(base, overlay)), encoding="utf-8")
    return C.load(path=cfg_file, env={})


def _clean_container_report(head_sha: str = HEAD_SHA, **overrides) -> dict:
    base = {
        "checked_out_sha": head_sha,
        "reused_workspace": False,
        "mounted_secrets": [],
        "suites": {
            "full": {"exit_code": 0, "passed": 142, "failed": 0, "output": "142 passed"},
            "regression": {"exit_code": 0, "passed": 310, "failed": 0, "output": "310 passed"},
            "bdd": {"exit_code": 0, "passed": 18, "failed": 0, "output": "18 scenarios passed"},
        },
        "coverage": {
            "bundle_pct": 93.4,
            "modules": {
                "orchestrator/config.py": 91.2,
                "orchestrator/gates.py": 94.8,
                "orchestrator/mergegates.py": 96.0,
                "orchestrator/verification_gate.py": 92.5,
            },
        },
        "findings": [],
    }
    return _merge_dict(base, overrides)


def _good_other_gates() -> dict:
    return {
        "ci": {"ok": True},
        "ap": {"ok": True},
        "tdd": {
            "ok": True,
            "violations": [],
            "metrics": {"coverage_lines": 93.4, "ignore_pragmas_added": 0, "inherited_missing": 0},
        },
        "sec": {"ok": True},
        "pol": {"ok": True},
    }


class _Clock:
    def __init__(self, start: float = 10_000.0):
        self.now = float(start)
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        s = float(seconds)
        self.sleeps.append(s)
        self.now += s


# 1. Happy path: clean container run -> signed evidence -> PR & Kaneo comments -> merge gate GREEN
def test_locked_happy_path_clean_container_signs_evidence_posts_summaries_and_opens_merge_gate(tmp_path):
    VG = _vg()
    if hasattr(VG, "reset_kaneo_rate_limiter"):
        VG.reset_kaneo_rate_limiter()
    cfg = _cfg(tmp_path)
    clock = _Clock()
    seen_specs: list[dict] = []
    pr_comments: list[tuple[str, int, str]] = []
    kaneo_comments: list[tuple[str, str]] = []

    def runner(spec: dict) -> dict:
        seen_specs.append(copy.deepcopy(spec))
        return _clean_container_report(HEAD_SHA)

    res = VG.run_independent_verification(
        cfg,
        repo=REPO_SLUG,
        pr_number=70,
        head_sha=HEAD_SHA,
        card_id="task-plt-70",
        ci_status=GREEN_CI,
        container_runner=runner,
        gh_poster=lambda r, pr, body: pr_comments.append((r, pr, body)),
        kaneo_poster=lambda cid, body: kaneo_comments.append((cid, body)),
        clock=clock,
    )

    assert len(seen_specs) == 1
    spec = seen_specs[0]
    assert spec["repo"] == REPO_SLUG and spec["pr_number"] == 70 and spec["head_sha"] == HEAD_SHA
    assert spec["fresh_checkout"] is True
    assert spec["mounts"] == []
    assert spec["commands"] == EXPECTED_COMMANDS
    assert isinstance(spec["timeout_s"], int) and 0 < spec["timeout_s"] <= 3600
    env_dump = json.dumps(spec.get("env") or {})
    assert SIGNING_KEY not in env_dump and "sentinel-kaneo-not-for-container" not in env_dump
    for forbidden_key in ("KANEO_API_KEY", "GH_TOKEN", "GITHUB_TOKEN"):
        assert forbidden_key not in (spec.get("env") or {})

    assert res["ok"] is True and res["status"] == "GREEN"
    assert res["signature_valid"] is True and res["ci_agreed"] is True
    assert res["reasons"] == [] and res["failed_suites"] == [] and res["blocker_findings"] == []
    assert res["bundle_coverage_pct"] == 93.4 and res["min_module_coverage_pct"] == 91.2

    ev = res["evidence"]
    assert ev["authority"] == "independent_container" and ev["head_sha"] == HEAD_SHA
    assert ev["algorithm"] == "hmac-sha256" and len(ev["signature"]) == 64
    assert SIGNING_KEY not in json.dumps(res)

    assert res["pr_commented"] is True and len(pr_comments) == 1
    assert pr_comments[0][0] == REPO_SLUG and pr_comments[0][1] == 70
    assert HEAD_SHA[:12] in pr_comments[0][2] and "GREEN" in pr_comments[0][2]
    assert res["kaneo_commented"] is True and len(kaneo_comments) == 1 and kaneo_comments[0][0] == "task-plt-70"

    assert "independent_verification" in MG.ORDER
    gates = MG.merge_gates(**_good_other_gates(), verification=res, head_sha=HEAD_SHA)
    assert gates["independent_verification"] is True
    assert MG.blocking(gates) == []


# 2. Bypass rejection: missing, unsigned, wrong-key forged, or post-signing tampered evidence -> RED
def test_locked_missing_unsigned_forged_or_tampered_evidence_keeps_gate_red_and_blocks_merge(tmp_path):
    VG = _vg()
    cfg = _cfg(tmp_path)
    green_run = VG.run_independent_verification(
        cfg,
        repo=REPO_SLUG,
        pr_number=70,
        head_sha=HEAD_SHA,
        ci_status=GREEN_CI,
        container_runner=lambda _s: _clean_container_report(HEAD_SHA),
        clock=_Clock(),
    )
    valid_ev = green_run["evidence"]

    # (a) Missing evidence
    r_none = VG.verify_evidence(None, expected_head_sha=HEAD_SHA, signing_key=SIGNING_KEY, ci_status=GREEN_CI)
    assert r_none["ok"] is False and r_none["status"] == "RED" and "missing_evidence" in r_none["reasons"]

    # (b) Unsigned evidence
    unsigned_ev = {k: v for k, v in valid_ev.items() if k != "signature"}
    r_unsigned = VG.verify_evidence(unsigned_ev, expected_head_sha=HEAD_SHA, signing_key=SIGNING_KEY, ci_status=GREEN_CI)
    assert r_unsigned["ok"] is False and r_unsigned["signature_valid"] is False
    assert "invalid_signature" in r_unsigned["reasons"]

    # (c) Forged signature using attacker key
    forged_ev = VG.sign_evidence({k: v for k, v in valid_ev.items() if k != "signature"}, "attacker-forged-key")
    r_forged = VG.verify_evidence(forged_ev, expected_head_sha=HEAD_SHA, signing_key=SIGNING_KEY, ci_status=GREEN_CI)
    assert r_forged["ok"] is False and r_forged["signature_valid"] is False
    assert "invalid_signature" in r_forged["reasons"]

    # (d) Post-signing payload tampering (red run mutated to look green after signing)
    red_ev = VG.sign_evidence(
        {
            **{k: v for k, v in valid_ev.items() if k != "signature"},
            "coverage": {"bundle_pct": 61.0, "modules": {"orchestrator/gates.py": 61.0}},
        },
        SIGNING_KEY,
    )
    tampered_ev = copy.deepcopy(red_ev)
    tampered_ev["coverage"]["bundle_pct"] = 99.0
    tampered_ev["coverage"]["modules"]["orchestrator/gates.py"] = 99.0
    r_tampered = VG.verify_evidence(tampered_ev, expected_head_sha=HEAD_SHA, signing_key=SIGNING_KEY, ci_status=GREEN_CI)
    assert r_tampered["ok"] is False and r_tampered["signature_valid"] is False
    assert "invalid_signature" in r_tampered["reasons"]

    # Merge gate must fail closed when verification is omitted or invalid
    g_missing = MG.merge_gates(**_good_other_gates())
    assert g_missing["independent_verification"] is False
    assert "independent_verification" in MG.blocking(g_missing)

    g_tampered = MG.merge_gates(**_good_other_gates(), verification=r_tampered, head_sha=HEAD_SHA)
    assert g_tampered["independent_verification"] is False
    assert "independent_verification" in MG.blocking(g_tampered)


# 3. Bypass rejection: stale SHA evidence and advisory pre-push hook evidence -> RED
def test_locked_stale_sha_and_advisory_prepush_evidence_bypass_are_rejected(tmp_path):
    VG = _vg()
    cfg = _cfg(tmp_path)
    old_run = VG.run_independent_verification(
        cfg,
        repo=REPO_SLUG,
        pr_number=70,
        head_sha=OLD_SHA,
        ci_status=GREEN_CI,
        container_runner=lambda _s: _clean_container_report(OLD_SHA),
        clock=_Clock(),
    )
    assert old_run["ok"] is True

    # Stale evidence evaluated against newer PR head SHA
    r_stale = VG.verify_evidence(
        old_run["evidence"],
        expected_head_sha=HEAD_SHA,
        signing_key=SIGNING_KEY,
        ci_status=GREEN_CI,
    )
    assert r_stale["ok"] is False and r_stale["status"] == "RED"
    assert "stale_sha" in r_stale["reasons"]
    g_stale = MG.merge_gates(**_good_other_gates(), verification=old_run, head_sha=HEAD_SHA)
    assert g_stale["independent_verification"] is False and "independent_verification" in MG.blocking(g_stale)

    # Advisory pre-push hook evidence (Card C artefact) even on exact HEAD_SHA and signed -> rejected!
    advisory_payload = {
        **{k: v for k, v in old_run["evidence"].items() if k != "signature"},
        "head_sha": HEAD_SHA,
        "checked_out_sha": HEAD_SHA,
        "authority": "prepush_hook",
        "advisory": True,
    }
    advisory_signed = VG.sign_evidence(advisory_payload, SIGNING_KEY)
    r_adv = VG.verify_evidence(
        advisory_signed,
        expected_head_sha=HEAD_SHA,
        signing_key=SIGNING_KEY,
        ci_status=GREEN_CI,
    )
    assert r_adv["ok"] is False and r_adv["status"] == "RED"
    assert "advisory_evidence_rejected" in r_adv["reasons"]


# 4. Red condition: any failing suite (full, regression, or bdd) -> RED
def test_locked_any_red_suite_full_regression_or_bdd_keeps_gate_red(tmp_path):
    VG = _vg()
    cfg = _cfg(tmp_path)
    for suite_name in ("full", "regression", "bdd"):
        res = VG.run_independent_verification(
            cfg,
            repo=REPO_SLUG,
            pr_number=70,
            head_sha=HEAD_SHA,
            ci_status=GREEN_CI,
            container_runner=lambda _s, sn=suite_name: _clean_container_report(
                HEAD_SHA,
                suites={sn: {"exit_code": 1, "passed": 15, "failed": 2, "output": f"{sn} 2 failed"}},
            ),
            clock=_Clock(),
        )
        assert res["ok"] is False and res["status"] == "RED", f"suite {suite_name} failure did not block"
        assert suite_name in res["failed_suites"]
        assert "suite_failed" in res["reasons"]
        assert any("[BLOCKER][RULE-GATE-03]" in f for f in res["findings"])
        g = MG.merge_gates(**_good_other_gates(), verification=res, head_sha=HEAD_SHA)
        assert g["independent_verification"] is False


# 5. Red condition: GitHub CI missing, empty, or red/disagreeing with container -> RED
def test_locked_github_ci_missing_empty_or_red_disagreement_keeps_gate_red(tmp_path):
    VG = _vg()
    cfg = _cfg(tmp_path)
    bad_ci_cases = [
        None,
        {"ok": True, "checks": []},
        {"ok": False, "checks": [{"name": "docs-and-hygiene", "conclusion": "FAILURE"}]},
    ]
    for ci_case in bad_ci_cases:
        res = VG.run_independent_verification(
            cfg,
            repo=REPO_SLUG,
            pr_number=70,
            head_sha=HEAD_SHA,
            ci_status=ci_case,
            container_runner=lambda _s: _clean_container_report(HEAD_SHA),
            clock=_Clock(),
        )
        assert res["ok"] is False and res["status"] == "RED"
        assert res["ci_agreed"] is False
        assert "ci_disagreement" in res["reasons"]
        g = MG.merge_gates(**_good_other_gates(), verification=res, head_sha=HEAD_SHA)
        assert g["independent_verification"] is False


# 6. Red condition: coverage < 85% bundle-wide OR < 85% on any single module -> RED
def test_locked_coverage_below_85_bundle_or_any_single_module_keeps_gate_red(tmp_path):
    VG = _vg()
    cfg = _cfg(tmp_path)

    # Case A: bundle coverage below 85%
    res_bundle = VG.run_independent_verification(
        cfg,
        repo=REPO_SLUG,
        pr_number=70,
        head_sha=HEAD_SHA,
        ci_status=GREEN_CI,
        container_runner=lambda _s: _clean_container_report(
            HEAD_SHA,
            coverage={"bundle_pct": 84.8, "modules": {"orchestrator/a.py": 84.8, "orchestrator/b.py": 84.8}},
        ),
        clock=_Clock(),
    )
    assert res_bundle["ok"] is False and res_bundle["status"] == "RED"
    assert "bundle_coverage_below_85" in res_bundle["reasons"]
    assert any("[BLOCKER][RULE-GATE-01]" in f for f in res_bundle["findings"])

    # Case B: bundle coverage high (92.0%), but one module is 84.9% (< 85.0%)
    res_mod = VG.run_independent_verification(
        cfg,
        repo=REPO_SLUG,
        pr_number=70,
        head_sha=HEAD_SHA,
        ci_status=GREEN_CI,
        container_runner=lambda _s: _clean_container_report(
            HEAD_SHA,
            coverage={
                "bundle_pct": 92.0,
                "modules": {
                    "orchestrator/core.py": 96.5,
                    "orchestrator/weak_mod.py": 84.9,
                },
            },
        ),
        clock=_Clock(),
    )
    assert res_mod["ok"] is False and res_mod["status"] == "RED"
    assert "module_coverage_below_85" in res_mod["reasons"]
    assert "orchestrator/weak_mod.py" in res_mod["low_coverage_modules"]
    assert any("[BLOCKER][RULE-GATE-01]" in f for f in res_mod["findings"])
    g = MG.merge_gates(**_good_other_gates(), verification=res_mod, head_sha=HEAD_SHA)
    assert g["independent_verification"] is False


# 7. Red condition: open BLOCKER finding blocks, whereas STANDARD finding alone stays advisory
def test_locked_open_blocker_finding_blocks_while_standard_finding_stays_advisory(tmp_path):
    VG = _vg()
    cfg = _cfg(tmp_path)

    res_blocker = VG.run_independent_verification(
        cfg,
        repo=REPO_SLUG,
        pr_number=70,
        head_sha=HEAD_SHA,
        ci_status=GREEN_CI,
        container_runner=lambda _s: _clean_container_report(
            HEAD_SHA,
            findings=["[BLOCKER][RULE-SEC-01] src/orchestrator/sample.py:19 hardcoded credential"],
        ),
        clock=_Clock(),
    )
    assert res_blocker["ok"] is False and res_blocker["status"] == "RED"
    assert "open_blocker_finding" in res_blocker["reasons"]
    assert len(res_blocker["blocker_findings"]) == 1
    assert MG.merge_gates(**_good_other_gates(), verification=res_blocker, head_sha=HEAD_SHA)[
        "independent_verification"
    ] is False

    res_standard = VG.run_independent_verification(
        cfg,
        repo=REPO_SLUG,
        pr_number=70,
        head_sha=HEAD_SHA,
        ci_status=GREEN_CI,
        container_runner=lambda _s: _clean_container_report(
            HEAD_SHA,
            findings=["[STANDARD][RULE-GOV-02] src/orchestrator/sample.py:4 style note"],
        ),
        clock=_Clock(),
    )
    assert res_standard["ok"] is True and res_standard["status"] == "GREEN"
    assert res_standard["blocker_findings"] == []


# 8. Isolation breach: reused chief workspace or mounted host secrets inside container -> RED
def test_locked_workspace_reuse_or_mounted_host_secrets_fail_closed(tmp_path):
    VG = _vg()
    cfg = _cfg(tmp_path)

    for breach in ({"reused_workspace": True}, {"mounted_secrets": ["host-gh-token"]}):
        res = VG.run_independent_verification(
            cfg,
            repo=REPO_SLUG,
            pr_number=70,
            head_sha=HEAD_SHA,
            ci_status=GREEN_CI,
            container_runner=lambda _s, b=breach: _clean_container_report(HEAD_SHA, **b),
            clock=_Clock(),
        )
        assert res["ok"] is False and res["status"] == "RED"
        assert "isolation_violation" in res["reasons"]
        assert any("[BLOCKER]" in f for f in res["findings"])


# 9. Kaneo reporting rate limit <= 1 req/s and HTTP 429 Retry-After compliance
def test_locked_kaneo_reporting_throttles_to_one_rps_and_honors_retry_after(tmp_path):
    VG = _vg()
    if hasattr(VG, "reset_kaneo_rate_limiter"):
        VG.reset_kaneo_rate_limiter()
    cfg = _cfg(tmp_path)
    clock = _Clock(start=50_000.0)
    kaneo_timestamps: list[float] = []
    attempts = {"n": 0}

    def flaky_kaneo(card_id: str, body: str) -> dict:
        attempts["n"] += 1
        kaneo_timestamps.append(clock.monotonic())
        if attempts["n"] == 1:
            hdrs = email.message.Message()
            hdrs["Retry-After"] = "5"
            raise urllib.error.HTTPError("http://kaneo.invalid/api/comment/1", 429, "Too Many Requests", hdrs, io.BytesIO(b"{}"))
        return {"result": "commented", "card_id": card_id}

    r1 = VG.run_independent_verification(
        cfg,
        repo=REPO_SLUG,
        pr_number=70,
        head_sha=HEAD_SHA,
        card_id="task-plt-70a",
        ci_status=GREEN_CI,
        container_runner=lambda _s: _clean_container_report(HEAD_SHA),
        kaneo_poster=flaky_kaneo,
        clock=clock,
    )
    r2 = VG.run_independent_verification(
        cfg,
        repo=REPO_SLUG,
        pr_number=71,
        head_sha=HEAD_SHA,
        card_id="task-plt-70b",
        ci_status=GREEN_CI,
        container_runner=lambda _s: _clean_container_report(HEAD_SHA),
        kaneo_poster=flaky_kaneo,
        clock=clock,
    )

    assert r1["kaneo_commented"] is True and r2["kaneo_commented"] is True
    assert len(kaneo_timestamps) == 3
    # First retry after 429 with Retry-After: 5 must wait >= 5.0 s
    assert kaneo_timestamps[1] - kaneo_timestamps[0] >= 5.0, f"Retry-After 5 ignored: {kaneo_timestamps}"
    # Subsequent Kaneo call must be throttled to <= 1 req/s (>= 1.0 s gap)
    assert kaneo_timestamps[2] - kaneo_timestamps[1] >= 1.0, f"Kaneo rate > 1 req/s: {kaneo_timestamps}"
