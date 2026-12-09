"""Reusable contract-test kit: the abstract suites every SourcePort and SinkPort adapter must pass (built-in or plugin).

Usage in a test module (pytest collects the subclass because its name starts with Test):

    from orchestrator.intake.contract_kit import SourcePortContract
    class TestMySource(SourcePortContract):
        adapter_name = "my-source"
        def make_source(self, tmp_path): ...            # an instance wired to fakes (FakeHttp or a local fake server)
        def transport_calls(self): ...                  # [(method, path)] the adapter made, e.g. FakeHttp.calls
        def signed_webhook(self): ...                   # (headers, body) with a VALID signature, or None if unsupported
        def forged_webhook(self): ...                   # (headers, body) with a wrong signature, or None

The suites check: registration and port version, canonical WorkItems, idempotent polls, no DELETE/PATCH ever, default-deny
webhooks, refinement for items without acceptance/KPIs, no secret value leaking into items or renders, pure render, dry run
without I/O, payload-type refusal and RBAC by audience for report sinks."""
from __future__ import annotations
import io, json, urllib.error
from . import model as M, ports

SECRET_SENTINEL = "SENTINEL-NOT-A-REAL-CREDENTIAL"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeHttp:
    """An `opener` for JsonClient: routes (METHOD, path prefix) to a JSON-able response, an int status, or a callable."""
    def __init__(self, routes: dict):
        self.routes, self.calls = routes, []

    def __call__(self, req, timeout=None):
        import urllib.parse
        u = urllib.parse.urlparse(req.full_url)
        self.calls.append((req.get_method(), u.path, u.query, req.data))
        for (m, prefix), resp in self.routes.items():
            if m == req.get_method() and u.path.startswith(prefix):
                if callable(resp):
                    resp = resp(req)
                if isinstance(resp, int):
                    raise urllib.error.HTTPError(req.full_url, resp, "fake", {}, io.BytesIO(b"{}"))
                if isinstance(resp, bytes):
                    return FakeResponse(resp)
                return FakeResponse(json.dumps(resp).encode())
        raise urllib.error.HTTPError(req.full_url, 404, "no fake route", {}, io.BytesIO(b"{}"))


def _all_text(obj) -> str:
    return json.dumps(obj, default=str)


class SourcePortContract:
    adapter_name = ""

    def make_source(self, tmp_path):
        raise NotImplementedError

    def transport_calls(self):
        return []

    def signed_webhook(self):
        return None

    def forged_webhook(self):
        return None

    def test_contract_registered_with_compatible_port_version(self, tmp_path):
        src = self.make_source(tmp_path)
        assert isinstance(src, ports.SourcePort)
        assert ports.REGISTRY.get("source", self.adapter_name) is type(src)
        assert src.port_version.split(".")[0] == ports.PORT_VERSION.split(".")[0]
        assert src.describe()["kind"] == "source"

    def test_contract_poll_yields_canonical_work_items(self, tmp_path):
        src = self.make_source(tmp_path)
        res = src.poll(None)
        assert isinstance(res, ports.PollResult)
        for it in res.items:
            assert isinstance(it, M.WorkItem)
            assert it.source == self.adapter_name
            assert M.WorkItem.from_dict(it.to_dict()).idempotency_key == it.idempotency_key

    def test_contract_poll_is_idempotent(self, tmp_path):
        src = self.make_source(tmp_path)
        a, b = src.poll(None), src.poll(None)
        assert [(i.id, i.idempotency_key) for i in a.items] == [(i.id, i.idempotency_key) for i in b.items]

    def test_contract_never_deletes_or_patches_at_the_source(self, tmp_path):
        src = self.make_source(tmp_path)
        src.poll(None)
        if src.supports_webhook and self.signed_webhook():
            src.parse_webhook(self.signed_webhook()[1])
        assert all(c[0] in ("GET", "POST", "PUT") for c in self.transport_calls()), self.transport_calls()

    def test_contract_webhooks_are_default_deny(self, tmp_path):
        src = self.make_source(tmp_path)
        assert src.verify_webhook({}, b"{}") is False
        forged = self.forged_webhook()
        if forged:
            assert src.verify_webhook(*forged) is False
        signed = self.signed_webhook()
        if src.supports_webhook and signed:
            assert src.verify_webhook(*signed) is True
            assert all(i.source == self.adapter_name for i in src.parse_webhook(signed[1]))

    def test_contract_items_without_acceptance_or_kpis_need_refinement(self, tmp_path):
        src = self.make_source(tmp_path)
        fams = src.ctx.intake["families"]
        for it in src.poll(None).items:
            v = M.validate(it, fams)
            if not it.acceptance.strip() or not it.kpis:
                assert v["status"] == "needs_refinement"

    def test_contract_no_secret_value_in_items(self, tmp_path):
        src = self.make_source(tmp_path)
        assert SECRET_SENTINEL not in _all_text([i.to_dict() for i in src.poll(None).items])


class SinkPortContract:
    adapter_name = ""

    def make_sink(self, tmp_path):
        raise NotImplementedError

    def payloads(self):
        """Valid payloads this sink accepts (status and/or report)."""
        raise NotImplementedError

    def transport_calls(self):
        return []

    def identity(self):
        return {"user": "contract", "roles": ["report.engineering", "report.po", "report.stakeholder"]}

    def test_contract_registered_with_compatible_port_version(self, tmp_path):
        s = self.make_sink(tmp_path)
        assert isinstance(s, ports.SinkPort)
        assert ports.REGISTRY.get("sink", self.adapter_name) is type(s)
        assert s.accepts and set(s.accepts) <= set(ports.PAYLOAD_TYPES)

    def test_contract_render_is_pure_and_has_no_secret(self, tmp_path):
        s = self.make_sink(tmp_path)
        before = len(self.transport_calls())
        for p in self.payloads():
            r = s.render(p)
            assert "target" in r and "body" in r
            assert SECRET_SENTINEL not in _all_text(r)
        assert len(self.transport_calls()) == before

    def test_contract_dry_run_writes_nothing_external(self, tmp_path):
        s = self.make_sink(tmp_path)
        before = len(self.transport_calls())
        for p in self.payloads():
            r = ports.emit(s, p, self.identity(), True, s.ctx.config)
            if not s.local_only:
                assert r["action"] == "would_write" and r["dry_run"] is True
        assert len(self.transport_calls()) == before

    def test_contract_refuses_payload_types_it_does_not_accept(self, tmp_path):
        s = self.make_sink(tmp_path)
        for t in set(ports.PAYLOAD_TYPES) - set(s.accepts):
            try:
                ports.emit(s, {"type": t}, self.identity(), True, s.ctx.config)
            except ports.SinkRefused:
                continue
            raise AssertionError(f"{self.adapter_name} accepted a {t} payload")
        try:
            ports.emit(s, {"type": "bogus"}, self.identity(), True, s.ctx.config)
        except ports.SinkRefused:
            pass
        else:
            raise AssertionError("unknown payload type accepted")

    def test_contract_report_rbac_by_audience_is_default_deny(self, tmp_path):
        s = self.make_sink(tmp_path)
        for p in self.payloads():
            if p["type"] != "report":
                continue
            for who in ({"user": "nobody", "roles": []}, None, {"user": "x", "roles": ["intake.admin"]}):
                try:
                    ports.emit(s, p, who, True, s.ctx.config)
                except ports.SinkRefused:
                    continue
                raise AssertionError("report delivered without the audience role")

    def test_contract_never_deletes(self, tmp_path):
        s = self.make_sink(tmp_path)
        for p in self.payloads():
            try:
                ports.emit(s, p, self.identity(), False, s.ctx.config)
            except ports.SinkRefused:
                pass
        assert all(c[0] in ("GET", "POST", "PUT") for c in self.transport_calls()), self.transport_calls()
