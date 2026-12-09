"""Ports and the plugin registry: versioned interfaces, built-ins, entry points and config-listed plugin modules, per-adapter
enablement from the config loader, no core change to add an adapter, and the one emit gate (payload type, RBAC by audience,
dry run)."""
import pathlib, sys, types
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator import config as C
from orchestrator.intake import ports as P


class GoodSource(P.SourcePort):
    name = "good"

    def poll(self, cursor):
        return P.PollResult([], cursor)


class GoodSink(P.SinkPort):
    name = "goodsink"
    accepts = ("report",)

    def render(self, payload):
        return {"target": "t", "body": "b"}

    def deliver(self, payload, rendered):
        return {"action": "written"}


def test_register_get_names_and_refusals():
    r = P.Registry()
    r.register("source", "good", GoodSource); r.register("source", "good", GoodSource)   # idempotent for the same class
    assert r.get("source", "good") is GoodSource and r.names("source") == ["good"]
    with pytest.raises(P.PortError, match="already registered"):
        r.register("source", "good", type("Other", (GoodSource,), {}))
    with pytest.raises(P.PortError, match="does not implement"):
        r.register("source", "x", GoodSink)
    with pytest.raises(P.PortError, match="kind"):
        r.register("pipe", "x", GoodSource)
    with pytest.raises(P.PortError, match="bad adapter name"):
        r.register("source", "Bad Name", GoodSource)
    with pytest.raises(P.PortError, match="incompatible"):
        r.register("source", "v2", type("V2", (GoodSource,), {"port_version": "2.0"}))
    with pytest.raises(P.PortError, match="subset"):
        r.register("sink", "s", type("S", (GoodSink,), {"accepts": ("email",)}))
    with pytest.raises(P.PortError, match="subset"):
        r.register("sink", "s", type("S", (GoodSink,), {"accepts": ()}))
    with pytest.raises(P.PortError, match="no source adapter"):
        r.get("source", "missing")


def test_entry_points_and_plugin_modules_are_discovered(tmp_path, monkeypatch):
    r = P.Registry()
    ep = types.SimpleNamespace(name="good", load=lambda: GoodSource)
    sk = types.SimpleNamespace(name="goodsink", load=lambda: GoodSink)
    eps = lambda group: {"chief_orchestrator.sources": [ep], "chief_orchestrator.sinks": [sk]}[group]
    mod = tmp_path / "my_plugin_mod.py"
    mod.write_text("from orchestrator.intake.ports import register_source, SourcePort, PollResult\n"
                   "@register_source('plugged')\nclass Plugged(SourcePort):\n    name = 'plugged'\n    def poll(self, c):\n        return PollResult([], c)\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    loaded = r.discover(entry_points=eps, modules=["my_plugin_mod"])
    assert loaded == ["my_plugin_mod", "chief_orchestrator.sources:good", "chief_orchestrator.sinks:goodsink"]
    assert r.get("sink", "goodsink") is GoodSink and P.REGISTRY.get("source", "plugged").name == "plugged"
    assert P.Registry().discover() == []          # real entry points: none installed for these groups


def test_build_instantiates_only_enabled_adapters_from_config(tmp_path):
    c = F.make_cfg(tmp_path)
    ad = P.build(F.make_ctx(tmp_path, c), entry_points=lambda group: [])
    assert sorted(ad["sources"]) == ["chat", "mcp"]
    assert sorted(ad["sinks"]) == ["chat-status", "kaneo-status", "mcp-status", "report-file", "report-json"]
    assert ad["sinks"]["report-file"].options["audiences"] and "enabled" not in ad["sinks"]["report-file"].options


def test_adding_an_adapter_needs_only_registration_and_config(tmp_path):
    P.REGISTRY.register("sink", "goodsink", GoodSink)
    c = F.make_cfg(tmp_path, {"intake": {"sinks": {"my-sink": {"enabled": True, "adapter": "goodsink", "kind": "report", "audiences": ["po_weekly"]}}}})
    ad = P.build(F.make_ctx(tmp_path, c), entry_points=lambda group: [])
    s = ad["sinks"]["my-sink"]
    assert isinstance(s, GoodSink) and s.describe() == {"name": "goodsink", "instance": "my-sink", "port_version": "1.0", "kind": "sink"}
    r = P.emit(s, {"type": "report", "audience": "po_weekly", "report": {}}, {"user": "po", "roles": ["report.po"]}, True, c)
    assert r["action"] == "would_write" and r["dry_run"] is True
    r = P.emit(s, {"type": "report", "audience": "po_weekly", "report": {}}, {"user": "a", "roles": ["report.admin"]}, False, c)
    assert r["action"] == "written" and r["dry_run"] is False


def test_build_fails_loudly_for_unknown_adapter_or_bad_options(tmp_path):
    c = F.make_cfg(tmp_path, {"intake": {"sinks": {"x": {"enabled": True, "adapter": "nope", "kind": "status"}}}})
    with pytest.raises(P.PortError):
        P.build(F.make_ctx(tmp_path, c), entry_points=lambda group: [])
    c = F.make_cfg(tmp_path, {"intake": {"sinks": {"report-email-draft": {"enabled": True, "to": []}}}})
    with pytest.raises(C.ConfigError, match="recipient"):
        P.build(F.make_ctx(tmp_path, c), entry_points=lambda group: [])

    class Boom(GoodSink):
        name = "boomsink"

        def validate_options(self, o):
            raise RuntimeError("token=abcdefghijklmnopqrst broke")
    P.REGISTRY.register("sink", "boomsink", Boom)
    c = F.make_cfg(tmp_path, {"intake": {"sinks": {"b": {"enabled": True, "adapter": "boomsink", "kind": "report", "audiences": ["po_weekly"]}}}})
    with pytest.raises(C.ConfigError) as e:
        P.build(F.make_ctx(tmp_path, c), entry_points=lambda group: [])
    assert "abcdefghijklmnop" not in str(e.value)


def test_emit_gate_rbac_by_audience_default_deny(tmp_path):
    c = F.make_cfg(tmp_path)
    s = GoodSink(F.make_ctx(tmp_path, c), {"audiences": ["po_weekly"]}, "s")
    pay = {"type": "report", "audience": "po_weekly", "report": {}}
    for who in (None, {"roles": []}, {"roles": ["report.stakeholder"]}, {"roles": ["intake.admin"]}):
        with pytest.raises(P.SinkRefused):
            P.emit(s, pay, who, True, c)
    with pytest.raises(P.SinkRefused):           # audience not listed on the sink
        P.emit(s, {**pay, "audience": "stakeholder_weekly"}, {"roles": ["report.stakeholder"]}, True, c)
    with pytest.raises(P.SinkRefused):
        P.emit(s, {"type": "status"}, {"roles": ["report.po"]}, True, c)
    assert P.audience_allowed({"roles": ["report.po"]}, "po_weekly", {"audiences": ["po_weekly"]}, c)
    assert not P.audience_allowed({"roles": ["report.po"]}, "nope", {"audiences": ["po_weekly"]}, c)


def test_base_source_defaults_deny_webhooks():
    s = GoodSource(types.SimpleNamespace(), {}, "")
    assert s.instance == "good" and s.verify_webhook({"x": "y"}, b"{}") is False and s.parse_webhook(b"{}") == []
