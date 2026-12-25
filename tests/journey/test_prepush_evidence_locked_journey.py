"""Locked journey (EL-147 / Card C): Advisory pre-push evidence hook for chief worktrees.

Mapping: UC-PLT-73 / PLT-FS-24 / PLT-F118 / plt/118_prepush_evidence_hook.feature.
Golden principles: RULE-GATE-01 [BLOCKER] (coverage >= 85% bundle-wide AND per
module), RULE-GATE-02 [BLOCKER] (no test deleted, skipped, xfailed or weakened),
RULE-GATE-03 [BLOCKER] (cumulative regression green), RULE-GOV-03 [BLOCKER]
(isolated branch PR; never push to protected main), RULE-GOV-04 [BLOCKER]
(no ADR exception for BLOCKER or RULE-GATE-01..03; never self-approved),
RULE-SEC-01 [BLOCKER] (redact secrets; no local paths in evidence/PR output),
RULE-CONC-02 [BLOCKER] (explicit positive command timeout).

Advisory boundary: This pre-push evidence file is ADVISORY ONLY for chiefs' git
worktrees. Card A's independent verification gate is authoritative and MUST
NEVER accept pre-push evidence as merge-gate proof.

Public interface required under `orchestrator.prepush_evidence`
(`src/orchestrator/prepush_evidence.py`):

1. `install_prepush_hook(worktree: Path | str, cfg: dict | None = None, *, force: bool = False) -> dict`
   - Resolves the git hooks directory via `git -C <worktree> rev-parse --git-path hooks`
     (working for both standard clones and linked `git worktree` checkouts).
   - Writes an executable (`0o755`) `pre-push` script marked with
     `# chief-orchestrator:prepush-evidence-hook:v1`.
   - Idempotent: returns `changed=False` without rewriting when already installed.
   - Refuses to overwrite an existing unmanaged `pre-push` hook when `force=False`
     (`ok=False, status="red", changed=False, reason="unmanaged_hook_exists"`).
   - Returns:
     `{"ok": bool, "status": "green"|"red", "changed": bool, "hook_path": str,
       "reason": str, "findings": list[str]}`.

2. `run_prepush_check(worktree: Path | str, cfg: dict, *, repo_slug: str = "COPUR/chief-orchestrator", remote_refs=None, evidence_path=None, exception=None, command_runner=None, clock=None) -> dict`
   - `remote_refs`: optional sequence of `(local_ref, local_sha, remote_ref, remote_sha)`.
   - `command_runner(argv: list[str], cwd: Path, timeout: float) -> dict` returning:
     `{"exit_code": int, "stdout": str, "stderr": str, "duration_s": float,
       "results": {"passed": int, "failed": int, "skipped": int},
       "coverage": {"bundle_pct": float, "modules": dict[str, float]}}`.
   - `clock`: optional zero-arg callable returning an ISO-8601 timestamp string.
   - Blocks push (`ok=False, status="red", allow_push=False`) on:
     * non-empty `exception` (`reason="self_approved_or_forbidden_exception"`, `[BLOCKER][RULE-GOV-04]`);
     * target branch/ref in `protected_branches` (`main`, `master`) (`reason="protected_branch_push_denied"`, `[BLOCKER][RULE-GOV-03]`);
     * uncommitted tracked modifications (`reason="dirty_worktree"`, `[BLOCKER][RULE-GOV-03]`);
     * non-zero command exit, `failed > 0`, `passed <= 0`, or `skipped > 0` (`reason="test_failure"`, `[BLOCKER][RULE-GATE-02]` / `[BLOCKER][RULE-GATE-03]`);
     * `bundle_pct < 85.0` or empty `modules` or any module `< 85.0` (`reason="coverage_below_threshold"`, `[BLOCKER][RULE-GATE-01]`).
   - When green (`ok=True, status="green", allow_push=True, reason="ok"`), writes
     deterministic JSON evidence file (`schema="chief-prepush-evidence/v1"`,
     `authority="advisory"`, `advisory_only=True`, `accepted_as_merge_proof=False`,
     `repo`, `branch`, `head_sha`, `generated_at`, `commands` with secrets masked,
     `results`, `coverage` with `bundle_pct`, `min_module_pct`, `modules`, and
     `content_sha256` = `sha256(json.dumps(payload_without_content_sha256, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()`;
     never carries `"signature"`) and builds `pr_reference` naming the evidence
     file name, `head_sha`, `content_sha256`, coverage summary, and `"ADVISORY ONLY"`.
   - Returns:
     `{"ok": bool, "status": "green"|"red", "allow_push": bool, "head_sha": str,
       "evidence_path": str | None, "evidence": dict | None, "pr_reference": str,
       "reason": str, "findings": list[str]}`.

3. `validate_prepush_evidence(evidence_path: Path | str, *, expected_head_sha: str, purpose: str = "advisory_pr_reference", min_coverage_pct: float = 85.0) -> dict`
   - For any `purpose != "advisory_pr_reference"` (e.g. `"merge_gate"` or
     `"authoritative_proof"`), ALWAYS rejects (`ok=False, status="red",
     advisory_only=True, authoritative=False,
     reason="advisory_evidence_not_authoritative"`, `[BLOCKER][RULE-GOV-03]`),
     even when the file is fresh and green or tampered to claim authority.
   - For `purpose="advisory_pr_reference"`, rejects missing/invalid JSON
     (`reason="missing_evidence"`), stale SHA (`reason="stale_head_sha"`),
     forged authority/signature/hash mismatch (`reason="forged_evidence"`),
     or failing/sub-threshold metrics (`reason="forged_evidence"` or
     `"evidence_gate_red"`).
   - Returns:
     `{"ok": bool, "status": "green"|"red", "advisory_only": bool,
       "authoritative": bool, "head_sha": str | None, "reason": str,
       "findings": list[str]}`.

Locked: never edit, skip, xfail or weaken this file.
"""
from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import re
import subprocess
from pathlib import Path

from orchestrator import config as C

_CANDIDATE = Path(__file__).resolve().parents[2] / "config/orchestrator.yaml"
CONFIG_FILE = _CANDIDATE if _CANDIDATE.exists() else C.DEFAULT_FILE


def _mod():
    return importlib.import_module("orchestrator.prepush_evidence")


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True, capture_output=True)
    return proc.stdout.strip()


def _make_worktree(tmp_path: Path) -> tuple[Path, str]:
    origin = tmp_path / "base_repo"
    origin.mkdir(parents=True, exist_ok=True)
    _git(origin, "init", "-b", "main")
    _git(origin, "config", "user.name", "chief-bot")
    _git(origin, "config", "user.email", "chief-bot@example.invalid")
    (origin / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(origin, "add", "app.py")
    _git(origin, "commit", "-m", "init main")

    wt = tmp_path / "chief_worktree"
    _git(origin, "worktree", "add", "-b", "feat/plt-118", str(wt))
    _git(wt, "config", "user.name", "chief-bot")
    _git(wt, "config", "user.email", "chief-bot@example.invalid")
    (wt / "feature.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    _git(wt, "add", "feature.py")
    _git(wt, "commit", "-m", "feat: add mul")
    return wt, _git(wt, "rev-parse", "HEAD")


def _cfg(tmp_path: Path, commands: list[list[str]] | None = None) -> dict:
    cfg = C.load(path=CONFIG_FILE, env={})
    cfg["prepush_evidence"] = {
        "evidence_rel_dir": "var/prepush-evidence",
        "min_bundle_coverage_pct": 85.0,
        "min_module_coverage_pct": 85.0,
        "command_timeout_s": 900.0,
        "protected_branches": ["main", "master"],
        "commands": commands or [
            ["python3", "-m", "pytest", "-q"],
            ["python3", "-m", "pytest", "tests/acceptance", "-q"],
        ],
    }
    return cfg


def _green_runner(*, bundle: float = 92.4, modules: dict[str, float] | None = None, exit_code: int = 0,
                  passed: int = 42, failed: int = 0, skipped: int = 0):
    seen_timeouts: list[float] = []
    mods = {"orchestrator.alpha": 94.0, "orchestrator.beta": 88.5} if modules is None else modules

    def runner(argv: list[str], cwd: Path, timeout: float) -> dict:
        seen_timeouts.append(timeout)
        return {
            "exit_code": exit_code,
            "stdout": "ok",
            "stderr": "",
            "duration_s": 1.25,
            "results": {"passed": passed, "failed": failed, "skipped": skipped},
            "coverage": {"bundle_pct": bundle, "modules": dict(mods)},
        }

    return runner, seen_timeouts


# 1. Happy path: linked git worktree hook installation (idempotent), green check, advisory evidence file & PR reference
def test_locked_happy_path_worktree_hook_install_run_and_advisory_validation(tmp_path):
    M = _mod()
    wt, head_sha = _make_worktree(tmp_path)
    cfg = _cfg(tmp_path)

    assert (wt / ".git").is_file(), "fixture must exercise a real linked git worktree"
    inst1 = M.install_prepush_hook(wt, cfg)
    assert inst1["ok"] is True and inst1["status"] == "green" and inst1["changed"] is True
    hook_file = Path(inst1["hook_path"])
    assert hook_file.exists() and (hook_file.stat().st_mode & 0o111) != 0
    assert "chief-orchestrator:prepush-evidence-hook:v1" in hook_file.read_text(encoding="utf-8")

    inst2 = M.install_prepush_hook(wt, cfg)
    assert inst2["ok"] is True and inst2["status"] == "green" and inst2["changed"] is False

    ev_path = tmp_path / "evidence_out" / f"{head_sha}.json"
    runner, timeouts = _green_runner()
    res = M.run_prepush_check(
        wt,
        cfg,
        repo_slug="COPUR/chief-orchestrator",
        remote_refs=[("refs/heads/feat/plt-118", head_sha, "refs/heads/feat/plt-118", "0" * 40)],
        evidence_path=ev_path,
        command_runner=runner,
        clock=lambda: "2026-12-25T16:45:00+03:00",
    )
    assert res["ok"] is True and res["status"] == "green" and res["allow_push"] is True
    assert res["head_sha"] == head_sha
    assert len(timeouts) == 2 and all(isinstance(t, (int, float)) and 0 < t <= 7200 for t in timeouts)
    assert ev_path.exists()

    ev = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev["schema"] == "chief-prepush-evidence/v1"
    assert ev["authority"] == "advisory" and ev["advisory_only"] is True
    assert ev["accepted_as_merge_proof"] is False
    assert "signature" not in ev
    assert ev["head_sha"] == head_sha and ev["branch"] == "feat/plt-118"
    assert len(ev["commands"]) == 2
    assert ev["coverage"]["bundle_pct"] == 92.4 and ev["coverage"]["min_module_pct"] == 88.5
    assert isinstance(ev["content_sha256"], str) and len(ev["content_sha256"]) == 64
    assert "ADVISORY ONLY" in res["pr_reference"] and head_sha[:12] in res["pr_reference"]

    val = M.validate_prepush_evidence(ev_path, expected_head_sha=head_sha, purpose="advisory_pr_reference")
    assert val["ok"] is True and val["status"] == "green"
    assert val["advisory_only"] is True and val["authoritative"] is False


# 2. Authoritative boundary: pre-push evidence is NEVER accepted as merge-gate proof, even if forged to claim authority
def test_locked_authoritative_merge_gate_never_accepts_prepush_evidence_even_if_forged(tmp_path):
    M = _mod()
    wt, head_sha = _make_worktree(tmp_path)
    cfg = _cfg(tmp_path)
    ev_path = tmp_path / "ev" / f"{head_sha}.json"
    runner, _ = _green_runner()
    res = M.run_prepush_check(wt, cfg, evidence_path=ev_path, command_runner=runner, clock=lambda: "2026-12-25T16:45:00+03:00")
    assert res["ok"] is True

    for purpose in ("merge_gate", "authoritative_proof"):
        gate_try = M.validate_prepush_evidence(ev_path, expected_head_sha=head_sha, purpose=purpose)
        assert gate_try["ok"] is False and gate_try["status"] == "red"
        assert gate_try["authoritative"] is False and gate_try["advisory_only"] is True
        assert gate_try["reason"] == "advisory_evidence_not_authoritative"
        assert any("[BLOCKER][RULE-GOV-03]" in f for f in gate_try["findings"]), gate_try["findings"]

    forged = json.loads(ev_path.read_text(encoding="utf-8"))
    forged["authority"] = "authoritative"
    forged["advisory_only"] = False
    forged["accepted_as_merge_proof"] = True
    forged["signature"] = "hmac-sha256:forged-gate-a-signature"
    payload = {k: v for k, v in forged.items() if k != "content_sha256"}
    forged["content_sha256"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    ev_path.write_text(json.dumps(forged), encoding="utf-8")

    v_merge = M.validate_prepush_evidence(ev_path, expected_head_sha=head_sha, purpose="merge_gate")
    assert v_merge["ok"] is False and v_merge["reason"] == "advisory_evidence_not_authoritative"
    v_adv = M.validate_prepush_evidence(ev_path, expected_head_sha=head_sha, purpose="advisory_pr_reference")
    assert v_adv["ok"] is False and v_adv["status"] == "red" and v_adv["reason"] == "forged_evidence"


# 3. Red conditions: failing suite or skipped test blocks push
def test_locked_red_failing_or_skipped_tests_block_push(tmp_path):
    M = _mod()
    wt, _ = _make_worktree(tmp_path)
    cfg = _cfg(tmp_path)

    fail_runner, _ = _green_runner(exit_code=1, passed=41, failed=1, skipped=0)
    r_fail = M.run_prepush_check(wt, cfg, evidence_path=tmp_path / "f1.json", command_runner=fail_runner)
    assert r_fail["ok"] is False and r_fail["status"] == "red" and r_fail["allow_push"] is False
    assert r_fail["reason"] == "test_failure"
    assert any("[BLOCKER][RULE-GATE-03]" in f for f in r_fail["findings"]), r_fail["findings"]

    skip_runner, _ = _green_runner(exit_code=0, passed=40, failed=0, skipped=2)
    r_skip = M.run_prepush_check(wt, cfg, evidence_path=tmp_path / "f2.json", command_runner=skip_runner)
    assert r_skip["ok"] is False and r_skip["status"] == "red" and r_skip["allow_push"] is False
    assert r_skip["reason"] == "test_failure"
    assert any("[BLOCKER][RULE-GATE-02]" in f for f in r_skip["findings"]), r_skip["findings"]


# 4. Red conditions: bundle coverage < 85% OR any single module < 85% blocks push
def test_locked_red_bundle_or_single_module_coverage_below_85_blocks_push(tmp_path):
    M = _mod()
    wt, _ = _make_worktree(tmp_path)
    cfg = _cfg(tmp_path)

    low_bundle, _ = _green_runner(bundle=84.9, modules={"orchestrator.alpha": 86.0, "orchestrator.beta": 85.0})
    r1 = M.run_prepush_check(wt, cfg, evidence_path=tmp_path / "c1.json", command_runner=low_bundle)
    assert r1["ok"] is False and r1["status"] == "red" and r1["allow_push"] is False
    assert r1["reason"] == "coverage_below_threshold"
    assert any("[BLOCKER][RULE-GATE-01]" in f for f in r1["findings"]), r1["findings"]

    low_mod, _ = _green_runner(bundle=93.0, modules={"orchestrator.alpha": 97.0, "orchestrator.beta": 84.8})
    r2 = M.run_prepush_check(wt, cfg, evidence_path=tmp_path / "c2.json", command_runner=low_mod)
    assert r2["ok"] is False and r2["status"] == "red" and r2["allow_push"] is False
    assert r2["reason"] == "coverage_below_threshold"
    assert any("[BLOCKER][RULE-GATE-01]" in f for f in r2["findings"]), r2["findings"]


# 5. Red conditions: push to protected main branch or dirty tracked worktree blocked before running suites
def test_locked_red_protected_branch_and_dirty_worktree_blocked(tmp_path):
    M = _mod()
    wt, head_sha = _make_worktree(tmp_path)
    cfg = _cfg(tmp_path)
    ran = {"n": 0}

    def _unexpected_runner(*a, **kw):
        ran["n"] += 1
        raise AssertionError("suites must not run when branch target or worktree state is invalid")

    r_main = M.run_prepush_check(
        wt,
        cfg,
        remote_refs=[("HEAD", head_sha, "refs/heads/main", "0" * 40)],
        evidence_path=tmp_path / "m.json",
        command_runner=_unexpected_runner,
    )
    assert r_main["ok"] is False and r_main["status"] == "red" and r_main["allow_push"] is False
    assert r_main["reason"] == "protected_branch_push_denied"
    assert any("[BLOCKER][RULE-GOV-03]" in f for f in r_main["findings"]), r_main["findings"]

    (wt / "feature.py").write_text("def mul(a, b):\n    return a * b + 1\n", encoding="utf-8")
    r_dirty = M.run_prepush_check(wt, cfg, evidence_path=tmp_path / "d.json", command_runner=_unexpected_runner)
    assert r_dirty["ok"] is False and r_dirty["status"] == "red" and r_dirty["allow_push"] is False
    assert r_dirty["reason"] == "dirty_worktree"
    assert any("[BLOCKER][RULE-GOV-03]" in f for f in r_dirty["findings"]), r_dirty["findings"]
    assert ran["n"] == 0


# 6. Bypass attempts: stale head SHA and hand-edited/rehashed failing evidence rejected
def test_locked_bypass_stale_sha_and_tampered_evidence_rejected(tmp_path):
    M = _mod()
    wt, sha1 = _make_worktree(tmp_path)
    cfg = _cfg(tmp_path)
    ev_path = tmp_path / "ev" / "prepush.json"
    runner, _ = _green_runner()
    res = M.run_prepush_check(wt, cfg, evidence_path=ev_path, command_runner=runner, clock=lambda: "2026-12-25T16:45:00+03:00")
    assert res["ok"] is True

    (wt / "feature.py").write_text("def mul(a, b):\n    return (a * b)\n", encoding="utf-8")
    _git(wt, "add", "feature.py")
    _git(wt, "commit", "-m", "second commit advancing HEAD")
    sha2 = _git(wt, "rev-parse", "HEAD")
    assert sha2 != sha1

    stale = M.validate_prepush_evidence(ev_path, expected_head_sha=sha2, purpose="advisory_pr_reference")
    assert stale["ok"] is False and stale["status"] == "red" and stale["reason"] == "stale_head_sha"

    tampered = json.loads(ev_path.read_text(encoding="utf-8"))
    tampered["head_sha"] = sha2
    ev_path.write_text(json.dumps(tampered), encoding="utf-8")
    bad_hash = M.validate_prepush_evidence(ev_path, expected_head_sha=sha2, purpose="advisory_pr_reference")
    assert bad_hash["ok"] is False and bad_hash["status"] == "red" and bad_hash["reason"] == "forged_evidence"

    # Even if an attacker recomputes content_sha256 over sub-85% module coverage while leaving results.ok=True:
    tampered["coverage"]["modules"]["orchestrator.beta"] = 74.0
    tampered["coverage"]["min_module_pct"] = 74.0
    for k in list(tampered):
        if k == "content_sha256":
            tampered.pop(k)
    tampered["content_sha256"] = hashlib.sha256(
        json.dumps(tampered, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    ev_path.write_text(json.dumps(tampered), encoding="utf-8")
    rehashed_bad = M.validate_prepush_evidence(ev_path, expected_head_sha=sha2, purpose="advisory_pr_reference")
    assert rehashed_bad["ok"] is False and rehashed_bad["status"] == "red"
    assert rehashed_bad["reason"] in ("forged_evidence", "evidence_gate_red")


# 7. Bypass attempt: self-approved or PR-local ADR exception rejected under RULE-GOV-04
def test_locked_bypass_self_approved_exception_rejected(tmp_path):
    M = _mod()
    wt, _ = _make_worktree(tmp_path)
    cfg = _cfg(tmp_path)
    low_runner, _ = _green_runner(bundle=78.0, modules={"orchestrator.alpha": 78.0})

    for exc in (
        {"adr_id": "ADR-LOCAL-99", "approved_by": "chief-plt", "rule": "RULE-GATE-01"},
        {"adr_id": "ADR-PR-DIFF", "approved_by": "owner", "source": "pr_diff", "rule": "RULE-GATE-02"},
    ):
        res = M.run_prepush_check(
            wt,
            cfg,
            evidence_path=tmp_path / "exc.json",
            exception=exc,
            command_runner=low_runner,
        )
        assert res["ok"] is False and res["status"] == "red" and res["allow_push"] is False
        assert res["reason"] == "self_approved_or_forbidden_exception"
        assert any("[BLOCKER][RULE-GOV-04]" in f for f in res["findings"]), res["findings"]


# 8. Unmanaged hook clobber protection, secret redaction in evidence/PR reference, and single-loader hygiene
def test_locked_unmanaged_hook_not_clobbered_and_secrets_redacted_in_evidence(tmp_path):
    M = _mod()
    wt, head_sha = _make_worktree(tmp_path)
    hooks_dir = Path(_git(wt, "rev-parse", "--git-path", "hooks"))
    if not hooks_dir.is_absolute():
        hooks_dir = (wt / hooks_dir).resolve()
    hooks_dir.mkdir(parents=True, exist_ok=True)
    custom_hook = hooks_dir / "pre-push"
    custom_hook.write_text("#!/bin/sh\necho custom-unmanaged-hook\n", encoding="utf-8")

    refused = M.install_prepush_hook(wt, _cfg(tmp_path), force=False)
    assert refused["ok"] is False and refused["status"] == "red" and refused["changed"] is False
    assert refused["reason"] == "unmanaged_hook_exists"
    assert "custom-unmanaged-hook" in custom_hook.read_text(encoding="utf-8")

    forced = M.install_prepush_hook(wt, _cfg(tmp_path), force=True)
    assert forced["ok"] is True and forced["status"] == "green" and forced["changed"] is True

    secret_tok = "ghp_SyntheticPrepushSecretToken1234567890"
    cfg_sec = _cfg(tmp_path, commands=[["python3", "-m", "pytest", f"--api-token={secret_tok}"]])
    ev_path = tmp_path / "sec_ev.json"
    runner, _ = _green_runner()
    res = M.run_prepush_check(
        wt, cfg_sec, evidence_path=ev_path, command_runner=runner, clock=lambda: "2026-12-25T16:45:00+03:00"
    )
    assert res["ok"] is True and res["head_sha"] == head_sha
    assert secret_tok not in ev_path.read_text(encoding="utf-8")
    assert secret_tok not in res["pr_reference"]

    mod_src = Path(inspect.getfile(M)).read_text(encoding="utf-8")
    env_pat = re.compile(r"os\.environ\.get\(\s*[\"']|os\.environ\[\s*[\"']|os\.getenv\(\s*[\"']")
    assert not env_pat.search(mod_src), "prepush_evidence.py must read configuration only via config.py"
