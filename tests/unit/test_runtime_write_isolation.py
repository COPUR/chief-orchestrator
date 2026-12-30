"""BA generation and Gate A must not use the live orchestrator runtime as a writable workspace."""
import hashlib
import json
import pathlib
import shutil
import subprocess

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_plt_ba_generation_writes_outside_orchestrator_runtime(tmp_path, monkeypatch):
    from orchestrator import chief_feed as CF
    from orchestrator import config as CFG

    runtime = tmp_path / "runtime"
    (runtime / "tests/acceptance/features/plt").mkdir(parents=True)
    refs = runtime / "ba-refs.yaml"
    shutil.copy(ROOT / "config/ba-choreography-refs.yaml", refs)
    data = yaml.safe_load(refs.read_text())
    ids = []
    for inc in data["families"]["PLT"]["increments"]:
        ids.extend([inc["use_case_id"], inc["feature_set_id"], inc["feature_id"]])
    (runtime / "spec.md").write_text("\n".join(ids), encoding="utf-8")
    workspace = tmp_path / "agent-work"
    monkeypatch.setattr(CFG, "ROOT", runtime)
    monkeypatch.setenv("CHIEF_FEED_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setattr(CF, "_read_open_debts", lambda *a, **k: [])

    orders = tmp_path / "orders"
    counter = [0]

    def creator(family, project, title, description):
        counter[0] += 1
        return {"card_key": f"PLT-{800 + counter[0]}", "task_id": f"t-{counter[0]}"}

    results = []
    for _ in range(2):
        res = CF.generate_ba_mvp_iteration(
            family="PLT", ba_refs_path=refs, intake_dir=orders,
            approvals_path=tmp_path / "approvals.json", kaneo_creator=creator,
            require_kaneo=True, family_repo_root=runtime, require_family_checkout=True,
        )
        assert res["status"] == "submitted_to_gate_a", res
        results.append(res)
        # Mark the generated order approved so the next increment can be generated.
        sha = hashlib.sha256(pathlib.Path(res["order_path"]).read_bytes()).hexdigest()
        ap = tmp_path / "approvals.json"
        approvals = json.loads(ap.read_text()) if ap.exists() else {}
        approvals[res["card_key"]] = {"order_sha256": sha}
        ap.write_text(json.dumps(approvals))

    for res in results:
        feature = pathlib.Path(res["feature_path"])
        assert feature.is_file()
        assert runtime.resolve() not in feature.resolve().parents
        assert workspace.resolve() in feature.resolve().parents
    assert results[0]["feature_path"] != results[1]["feature_path"]
    assert list((runtime / "tests/acceptance/features/plt").iterdir()) == []


def test_gate_a_provider_runs_in_separate_workspace_and_names_family_checkout(tmp_path, monkeypatch):
    from orchestrator import config as CFG
    from orchestrator import gate_a_adapters as GA
    from orchestrator.gate_a_automation import CardDraft, RoleModelConfig

    workspace = tmp_path / "agent-work"
    family = workspace / "DEN/daily-ev-news-agent"
    family.mkdir(parents=True)
    monkeypatch.setenv("CHIEF_FEED_WORKSPACE_ROOT", str(workspace))
    calls = []

    def fake_run(cmd, **kw):
        calls.append({"cwd": kw.get("cwd"), "prompt": kw.get("input")})
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"gaps": [], "fixed": True}), "")

    monkeypatch.setattr(GA.subprocess, "run", fake_run)
    adapter = GA.SubprocessProviderAdapter(command_template=["fake-provider"])
    role = RoleModelConfig(provider="agy", model="Gemini Neon (High)", effort="high")
    draft = CardDraft(
        card_key="DEN-130", family="DEN", target_repo="COPUR/daily-ev-news-agent",
        order_sha256="a" * 64, feature_path="nodejs/tests/features/den/x.feature",
        aidlc_required=False, aidlc_evidence_present=False,
    )
    adapter.run_checklist(role, draft)
    adapter.remediate_gap(role, draft, "missing_gherkin_feature")
    assert len(calls) == 2
    for call in calls:
        assert call["cwd"] is not None
        assert pathlib.Path(call["cwd"]).resolve() != CFG.ROOT.resolve()
        assert pathlib.Path(call["cwd"]).resolve() != pathlib.Path.cwd().resolve()
        assert str(family) in call["prompt"]

