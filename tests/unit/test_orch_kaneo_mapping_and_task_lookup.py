from pathlib import Path

import yaml

from orchestrator import vm_dispatch as VD


def test_repo_config_maps_orch_to_its_kaneo_project():
    cfg = yaml.safe_load((Path(__file__).resolve().parents[2] / "config" / "orchestrator.yaml").read_text())
    owners = cfg["kaneo"]["expected_owners"]
    assert any(str(m.get("project")).upper() == "ORCH" for m in owners.values())


def test_record_kaneo_resolves_missing_task_id_by_card_key(monkeypatch):
    from orchestrator import gate_a_worker as gaw

    seen = {}

    def fake_resolve(base_url, api_key, card_key, cfg_path_or_card="", **kw):
        seen["card"] = card_key
        return "lp21notifycard0000000001"

    monkeypatch.setattr(gaw, "_resolve_kaneo_task_id", fake_resolve)

    posted = {}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def comment(self, task_id, text, card=""):
            posted["task_id"] = task_id
            return {"result": "commented"}

    monkeypatch.setattr(VD.kaneo_assign, "KaneoClient", FakeClient)
    ok, status = VD._record_kaneo({}, {}, "secret", "LP-21", "", "done", None, kaneo_transport=lambda *a, **k: (200, {}))
    assert seen["card"] == "LP-21"
    assert posted["task_id"] == "lp21notifycard0000000001"
    assert ok and status == "commented"
