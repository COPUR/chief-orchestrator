"""Unit tests for PLT-130 ([FS-ISAC #5]): live AI provider and model inventory per agent and chief."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import kaneo_assign as KA
from orchestrator.chiefs import registry as R


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def make_reg(tmp_path, ttl=60, clock=None):
    return R.ChiefRegistry(tmp_path / "chiefs", ttl_s=ttl, clock=clock or Clock())


def reg_entity(r, cid="den-chief", family="DEN", **kw):
    args = dict(
        family=family,
        task_queue=f"chief-{family.lower()}",
        capabilities=["tdd", "bdd"],
        kaneo_user="FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
        identity_ref=f"keychain:chief.{family.lower()}.orch-token",
        by=f"chief:{cid}",
    )
    args.update(kw)
    return r.register(cid, **args)


def test_register_stores_normalized_deduplicated_ai_models_and_entity_type(tmp_path):
    r = make_reg(tmp_path)
    models = [
        {"provider": "anthropic", "model": "claude-opus-4-1", "version": "20250805"},
        {"provider": "anthropic", "model": "claude-opus-4-1", "version": "20250805"},
        {"provider": "google", "model": "gemini-2.5-pro", "version": "001"},
    ]
    rec = reg_entity(r, "den-agent-1", entity_type="agent", ai_models=models)
    assert rec["entity_type"] == "agent"
    assert rec["ai_models"] == [
        {"provider": "anthropic", "model": "claude-opus-4-1", "version": "20250805"},
        {"provider": "google", "model": "gemini-2.5-pro", "version": "001"},
    ]


def test_reregister_without_ai_models_preserves_existing_models(tmp_path):
    r = make_reg(tmp_path)
    models = [{"provider": "google", "model": "gemini-2.5-flash", "version": "latest-pinned-2026-12"}]
    reg_entity(r, "den-chief", ai_models=models)
    rec = reg_entity(r, "den-chief", capabilities=["tdd"])
    assert rec["ai_models"] == models


def test_heartbeat_updates_ai_models_live_and_records_audit_without_manual_edit(tmp_path):
    clk = Clock()
    r = make_reg(tmp_path, clock=clk)
    reg_entity(
        r,
        "den-chief",
        entity_type="chief",
        ai_models=[{"provider": "google", "model": "gemini-2.5-flash", "version": "2026-06"}],
    )
    clk.t += 5
    # Heartbeat without ai_models leaves models intact and does not emit ai_models_updated
    kept = r.heartbeat("den-chief", by="chief:den-chief")
    assert kept["ai_models"] == [{"provider": "google", "model": "gemini-2.5-flash", "version": "2026-06"}]

    clk.t += 5
    updated_models = [{"provider": "anthropic", "model": "claude-sonnet-4-5", "version": "20261001"}]
    upd = r.heartbeat("den-chief", by="chief:den-chief", ai_models=updated_models)
    assert upd["ai_models"] == updated_models

    events = [json.loads(line) for line in r.audit_path.read_text().splitlines() if line.strip()]
    assert [e["event"] for e in events] == ["register", "heartbeat", "heartbeat"]
    assert "ai_models_updated" not in events[1]
    assert events[2]["ai_models_updated"] is True
    assert events[2]["ai_models_count"] == 1
    assert KA.verify_audit_chain(r.audit_path) is True

    inv = r.ai_inventory()
    assert inv["total_registered"] == 1
    assert inv["with_ai_models"] == 1
    assert inv["agents_with_ai_provider_and_model_listed_pct"] == 100.0
    assert inv["entries"][0]["ai_models"] == updated_models


def test_ai_inventory_aggregates_agents_chiefs_filters_and_deregistered(tmp_path):
    clk = Clock()
    r = make_reg(tmp_path, clock=clk)
    reg_entity(
        r,
        "den-chief",
        family="DEN",
        entity_type="chief",
        ai_models=[{"provider": "google", "model": "gemini-2.5-pro", "version": "001"}],
    )
    reg_entity(
        r,
        "den-researcher",
        family="DEN",
        entity_type="agent",
        ai_models=[
            {"provider": "google", "model": "gemini-2.5-pro", "version": "001"},
            {"provider": "openai", "model": "gpt-5.1", "version": "2026-11"},
        ],
    )
    reg_entity(
        r,
        "con-chief",
        family="CON",
        entity_type="chief",
        ai_models=[{"provider": "anthropic", "model": "claude-opus-4-1", "version": "20250805"}],
    )
    r.deregister("con-chief", by="chief:con-chief")

    live_inv = r.ai_inventory()
    assert live_inv["total_registered"] == 2
    assert live_inv["with_ai_models"] == 2
    assert live_inv["agents_with_ai_provider_and_model_listed_pct"] == 100.0
    assert live_inv["providers_summary"] == {"google": 2, "openai": 1}
    assert live_inv["generated_at"]
    by_id = {e["chief_id"]: e for e in live_inv["entries"]}
    assert by_id["den-chief"]["providers"] == ["google"]
    assert by_id["den-researcher"]["providers"] == ["google", "openai"]
    assert by_id["den-researcher"]["entity_type"] == "agent"

    all_inv = r.ai_inventory(include_deregistered=True)
    assert all_inv["total_registered"] == 3
    assert all_inv["providers_summary"] == {"anthropic": 1, "google": 2, "openai": 1}
    assert r.ai_inventory(family="CON", include_deregistered=False)["total_registered"] == 0
    assert r.ai_inventory(family="CON", include_deregistered=True)["total_registered"] == 1


def test_ai_inventory_handles_legacy_records_without_ai_models_or_entity_type(tmp_path):
    r = make_reg(tmp_path)
    r.root.mkdir(parents=True, exist_ok=True)
    r.doc_path.write_text(
        json.dumps(
            {
                "chiefs": {
                    "legacy-chief": {
                        "chief_id": "legacy-chief",
                        "family": "DEN",
                        "task_queue": "chief-den",
                        "capabilities": ["tdd"],
                        "kaneo_user": "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
                        "identity_ref": "keychain:chief.den.orch-token",
                        "status": "live",
                        "registered_at": "1970-01-01T00:16:40+00:00",
                        "last_heartbeat": 1000.0,
                        "registrations": 1,
                    }
                },
                "outbox": {},
                "history": {},
            }
        )
    )
    rec = r.get("legacy-chief")
    assert rec["entity_type"] == "chief"
    assert rec["ai_models"] == []

    inv = r.ai_inventory()
    assert inv["total_registered"] == 1
    assert inv["with_ai_models"] == 0
    assert inv["agents_with_ai_provider_and_model_listed_pct"] == 0.0
    assert inv["entries"][0]["providers"] == []


@pytest.mark.parametrize(
    "bad_models",
    [
        "anthropic/claude",
        [{"provider": "anthropic", "model": "claude-opus-4-1"}],  # missing version
        [{"provider": "Anthropic!", "model": "claude-opus-4-1", "version": "1.0"}],
        [{"provider": "anthropic", "model": "bad model", "version": "1.0"}],
        [{"provider": "anthropic", "model": "claude-opus-4-1", "version": "bad version"}],
        [{"provider": "anthropic", "model": "claude-opus-4-1", "version": "1.0", "api_key": "secret-val"}],
        [{"provider": "anthropic", "model": f"m{i}", "version": "1.0"} for i in range(33)],
    ],
)
def test_register_and_heartbeat_reject_malformed_ai_models(tmp_path, bad_models):
    r = make_reg(tmp_path)
    with pytest.raises(R.RegistryError):
        reg_entity(r, "den-chief", ai_models=bad_models)
    reg_entity(r, "den-chief", ai_models=[{"provider": "google", "model": "gemini-2.5-pro", "version": "001"}])
    with pytest.raises(R.RegistryError):
        r.heartbeat("den-chief", by="chief:den-chief", ai_models=bad_models)


@pytest.mark.parametrize("bad_entity_type", ["bot", "CHIEF", 123, ""])
def test_register_rejects_invalid_entity_type(tmp_path, bad_entity_type):
    r = make_reg(tmp_path)
    with pytest.raises(R.RegistryError):
        reg_entity(r, "den-chief", entity_type=bad_entity_type)


def test_ai_inventory_pagination_and_bounds(tmp_path):
    r = R.ChiefRegistry(tmp_path / "chiefs", ttl_s=60, clock=Clock(), default_limit=5, max_limit=10)
    for i in range(12):
        reg_entity(
            r,
            f"den-agent-{i:02d}",
            entity_type="agent",
            ai_models=[{"provider": "google", "model": "gemini-2.5-flash", "version": "001"}],
        )

    p1 = r.ai_inventory()
    assert p1["limit"] == 5 and p1["offset"] == 0 and p1["returned"] == 5
    assert p1["total_registered"] == 12 and p1["agents_with_ai_provider_and_model_listed_pct"] == 100.0
    assert p1["has_more"] is True and p1["next_offset"] == 5

    p2 = r.ai_inventory(limit=5, offset=5)
    assert p2["returned"] == 5 and p2["has_more"] is True and p2["next_offset"] == 10

    p3 = r.ai_inventory(limit=5, offset=10)
    assert p3["returned"] == 2 and p3["has_more"] is False and p3["next_offset"] is None

    assert [e["chief_id"] for e in r.list(limit=3, offset=1)] == ["den-agent-01", "den-agent-02", "den-agent-03"]

    for bad_kw in ({"limit": 0}, {"limit": 11}, {"limit": True}, {"offset": -1}, {"offset": False}):
        with pytest.raises(R.RegistryError):
            r.ai_inventory(**bad_kw)


def test_ai_inventory_kill_switch_and_metrics(tmp_path):
    events = []
    r_off = R.ChiefRegistry(tmp_path / "chiefs", ttl_s=60, clock=Clock(), ai_inventory_enabled=False, on_metric=events.append)
    inv = r_off.ai_inventory()
    assert inv["enabled"] is False and inv["entries"] == [] and inv["returned"] == 0 and inv["has_more"] is False

    with pytest.raises(R.RegistryError):
        r_off.ai_inventory(limit=0)
    snap = r_off.metrics_snapshot()
    assert snap["calls"] == 2 and snap["errors"] == 1 and snap["io_reads"] == 0
    assert events[-1]["op"] == "ai_inventory" and events[-1]["error"] is True


def test_chiefs_ai_inventory_config_is_loaded_and_validated(tmp_path):
    import yaml
    from orchestrator import config as C

    root = pathlib.Path(__file__).resolve().parents[2]
    base = yaml.safe_load((root / "config/orchestrator.yaml").read_text())
    cfg = C.load(path=root / "config/orchestrator.yaml", env={})
    ai = cfg["chiefs"]["ai_inventory"]
    assert ai == {
        "enabled": True,
        "default_limit": 100,
        "max_limit": 500,
        "io_budget": {"max_reads": 1, "max_audit_writes": 1, "max_latency_ms": 250},
    }

    for bad in (
        {"enabled": "yes"},
        {"default_limit": 0},
        {"default_limit": 600, "max_limit": 500},
        {"max_limit": 1001},
        {"io_budget": {"max_reads": 0}},
        {"io_budget": {"max_audit_writes": 0}},
        {"io_budget": {"max_latency_ms": 0}},
    ):
        doc = json.loads(json.dumps(base))
        doc.setdefault("chiefs", {})["ai_inventory"] = bad
        p = tmp_path / "bad.yaml"
        p.write_text(yaml.safe_dump(doc))
        with pytest.raises(C.ConfigError):
            C.load(path=p, env={})
