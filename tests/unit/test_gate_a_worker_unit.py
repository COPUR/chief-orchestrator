"""Unit tests for orchestrator.gate_a_adapters, gate_a_automation, and gate_a_worker (PLT-187)."""

from __future__ import annotations

import asyncio
import io
import json
import urllib.error
import pytest

from orchestrator import gate_a_adapters as GAD, gate_a_automation as GA, gate_a_worker as GW


def test_build_role_adapter():
    r = GAD.build_role_adapter("drafter", {"roles": {"drafter": {"provider": "p1", "model": "m1", "effort": "low"}}})
    assert r == {"role": "drafter", "provider": "p1", "model": "m1", "effort": "low"}


def test_resolve_kaneo_task_id_found_and_errors():
    class _Resp:
        def __init__(self, doc):
            self._b = json.dumps(doc).encode()
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return self._b

    tid = GA._resolve_kaneo_task_id(
        "http://kaneo.invalid",
        "k",
        "PLT-7",
        opener=lambda req, timeout=15: _Resp({"data": {"columns": [{"tasks": [{"id": "tid-7", "number": 7}]}]}}),
    )
    assert tid == "tid-7"

    with pytest.raises(GA.KaneoCardNotFoundError):
        GA._resolve_kaneo_task_id(
            "http://kaneo.invalid", "k", "PLT-7",
            opener=lambda req, timeout=15: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b""))),
        )

    with pytest.raises(GA.KaneoAuthError):
        GA._resolve_kaneo_task_id(
            "http://kaneo.invalid", "k", "PLT-7",
            opener=lambda req, timeout=15: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 401, "unauth", {}, io.BytesIO(b""))),
        )


def test_worker_hooks_and_run_main(monkeypatch):
    GW.install_redacting_hooks()

    class _FakeClient:
        @classmethod
        async def connect(cls, *a, **k):
            return cls()

    async def _fast_watch(*a, stop_event=None, **k):
        if stop_event:
            stop_event.set()

    monkeypatch.setattr(GW, "Client", _FakeClient)
    monkeypatch.setattr(GW, "watch_intake", _fast_watch)
    assert asyncio.run(GW._run_main()) == 0
