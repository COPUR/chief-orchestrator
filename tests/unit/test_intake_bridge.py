"""TDD unit + Temporal E2E tests for UC-PLT-03 / PLT-FS-03 / PLT-F03 (Amendment 01 findings 1-5)."""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import pathlib
import subprocess
import sys
import urllib.error

import pytest
import yaml

from orchestrator import config as C
from orchestrator.intake import bridge as B
from orchestrator.workflows import ChiefWorkflow

ROOT = pathlib.Path(__file__).resolve().parents[2]

MAPPED_DESC = """# Card
## Use-case mapping
- **UseCaseId:** `UC-PLT-03`
- **FeatureSetId:** `PLT-FS-03`
- **FeatureId:** `PLT-F03`
- **Gherkin:** `plt/03_gemini_task_intake.feature`
- **WorkflowIdPattern:** `/plt/gemini-task-intake/intake-validation-pipeline/mvp-1/draft-validate-handoff/v01/<activity>`
"""


def _make_readonly_approvals(path: pathlib.Path, data: dict) -> pathlib.Path:
    if path.exists():
        path.chmod(0o644)
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o444)
    return path


def test_unmapped_card_fails_closed_and_is_never_dispatched():
    res = B.parse_use_case_mapping("No mapping section here.")
    assert res["ok"] is False
    assert "mapping gap" in res["reason"]
    with pytest.raises(B.MappingGapError):
        B.require_use_case_mapping("No mapping section here.")


def test_mapped_card_parses_all_five_links():
    res = B.parse_use_case_mapping(MAPPED_DESC)
    assert res["ok"] is True
    assert res["mapping"]["UseCaseId"] == "UC-PLT-03"
    assert res["mapping"]["FeatureSetId"] == "PLT-FS-03"
    assert res["mapping"]["FeatureId"] == "PLT-F03"
    assert res["mapping"]["Gherkin"] == "plt/03_gemini_task_intake.feature"
    assert res["mapping"]["WorkflowIdPattern"].startswith("/plt/")


def test_finding3_el_approval_readonly_and_writable_refused_and_zero_self_approval(tmp_path):
    assert B.DEFAULT_APPROVALS_FILE == "/etc/agent-host-agents/order-approvals.json"
    for name in dir(B):
        assert not name.lower().startswith("approve")
        assert "record_el_approval" not in name.lower()

    order = tmp_path / "order.md"
    order.write_text("# Draft order\n", encoding="utf-8")
    approvals = tmp_path / "el-approvals.json"

    # Missing -> waiting_el_approval
    chk0 = B.verify_el_approval(approvals, card_key="PLT-10", order_path=order)
    assert chk0["approved"] is False and chk0["status"] == "waiting_el_approval"

    # Writable by worker user -> refused fail-closed!
    sha = hashlib.sha256(order.read_bytes()).hexdigest()
    approvals.write_text(json.dumps({"PLT-10": {"order_sha256": sha, "approved_by": "EL"}}), encoding="utf-8")
    approvals.chmod(0o644)
    chk_w = B.verify_el_approval(approvals, card_key="PLT-10", order_path=order)
    assert chk_w["approved"] is False and chk_w["status"] == "approvals_file_writable_refused"

    # Read-only (0444) + matching sha -> approved
    approvals.chmod(0o444)
    chk1 = B.verify_el_approval(approvals, card_key="PLT-10", order_path=order)
    assert chk1["approved"] is True and chk1["order_sha256"] == sha

    # Edit order after approval -> hash mismatch blocks dispatch
    order.write_text("# Draft order EDITED\n", encoding="utf-8")
    chk2 = B.verify_el_approval(approvals, card_key="PLT-10", order_path=order)
    assert chk2["approved"] is False and chk2["status"] == "approval_sha_mismatch"


def test_finding4_families_from_config_uses_repos_not_hardcoded():
    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    fams = B.families_from_config(cfg)
    assert "DEN" not in fams
    expected_repos = {r["slug"].upper(): r["repo"] for r in cfg["repos"]}
    for fam, spec in fams.items():
        assert spec["repo"] == expected_repos[fam]


def test_finding2_drafting_caps_and_idempotency_and_429_backoff(tmp_path):
    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    cfg["worker"]["queue"] = "chief-plt"
    cfg["intake"]["colocate_on"] = "chief-plt"
    orders_dir = tmp_path / "orders"
    dedupe_file = tmp_path / "dedupe.json"
    approvals = tmp_path / "approvals.json"

    drafts_called = []

    def fake_agy(prompt, order_path, timeout_s):
        assert timeout_s == 900
        assert ".card.md" in prompt
        drafts_called.append(order_path.name)
        order_path.parent.mkdir(parents=True, exist_ok=True)
        order_path.write_text("# Drafted PLT-1 UC-PLT-03 PLT-FS-03 PLT-F03\n", encoding="utf-8")
        return str(order_path)

    # 2 mapped cards in PLT -> cap 1 new draft per family per poll
    cards_by_proj = {
        "PLT": [
            {"id": "t1", "number": 1, "description": MAPPED_DESC},
            {"id": "t2", "number": 2, "description": MAPPED_DESC + "\nextra"},
        ]
    }
    res = B.poll_once(
        cfg,
        kaneo_list_fn=lambda proj: cards_by_proj.get(proj, []),
        agy_runner=fake_agy,
        active_agy_fn=lambda: 0,
        signaller=lambda *a: None,
        approvals_file=approvals,
        dedupe_file=dedupe_file,
        orders_dir=orders_dir,
    )
    assert res["polled"] is True
    assert len(drafts_called) == 1
    assert any(r["action"] == "capped_draft_limit" for r in res["results"])

    # Non-designated worker queue does not poll
    cfg["worker"]["queue"] = "chief-con"
    res_skip = B.poll_once(cfg, kaneo_list_fn=lambda p: [], signaller=lambda *a: None)
    assert res_skip["polled"] is False

    # HTTP 429 backoff test
    secret_file = tmp_path / "k.env"
    secret_file.write_text("KANEO_API_KEY=tok-429\n")
    cfg["vm_dispatch"]["kaneo_secret_file"] = str(secret_file)
    sleeps = []
    attempts = {"n": 0}

    class FakeResp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps({"columns": [{"slug": "to-do", "tasks": [{"id": "t9"}]}]}).encode()

    def fake_opener(req, timeout=15):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        return FakeResp()

    tasks = B.list_kaneo_todo_cards(cfg, "pid1", sleep_fn=sleeps.append, opener=fake_opener)
    assert len(tasks) == 1 and len(sleeps) == 1 and 0.0 <= sleeps[0] <= 1.0


def test_finding1_e2e_temporal_mapped_drafted_waiting_approved_enqueued(tmp_path, monkeypatch):
    """End-to-end Temporal test: mapped card -> drafted -> waiting -> EL approval -> ChiefWorkflow enqueue."""
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import workflows as W, worker as WKR

    monkeypatch.setattr(W.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    async def run_e2e():
        cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
        cfg["worker"]["queue"] = "chief-plt"
        cfg["intake"]["colocate_on"] = "chief-plt"
        orders_dir = tmp_path / "orders"
        dedupe_file = tmp_path / "dedupe.json"
        approvals = tmp_path / "approvals.json"

        def fake_agy(prompt, order_path, timeout_s):
            order_path.parent.mkdir(parents=True, exist_ok=True)
            order_path.write_text("# E2E Draft Order PLT-99 UC-PLT-03 PLT-FS-03 PLT-F03\n", encoding="utf-8")
            return str(order_path)

        cards = {"PLT": [{"id": "task-e2e-1", "number": 99, "description": MAPPED_DESC}]}

        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            # Start ChiefWorkflow with wip=0 so enqueued card stays visible in board()["queued"]
            async with Worker(env.client, task_queue="chief-plt", workflows=[ChiefWorkflow], activity_executor=ex):
                handle = await env.client.start_workflow(
                    ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 0, "queue": []},
                    id="chief-PLT",
                    task_queue="chief-plt",
                )
                loop = asyncio.get_running_loop()
                signalled = []

                def signaller(wf_id, sig_name, payload, tq):
                    signalled.append((wf_id, sig_name, payload, tq))

                # Poll 1: drafted + waiting_el_approval (not enqueued)
                r1 = B.poll_once(
                    cfg,
                    kaneo_list_fn=lambda p: cards.get(p, []),
                    agy_runner=fake_agy,
                    active_agy_fn=lambda: 0,
                    signaller=signaller,
                    approvals_file=approvals,
                    dedupe_file=dedupe_file,
                    orders_dir=orders_dir,
                )
                assert r1["results"][0]["action"] == "waiting_el_approval"
                assert len(signalled) == 0

                # EL adds read-only approval bound to order_sha256
                order_files = [p for p in orders_dir.glob("plt-99-*.md") if not p.name.endswith(".card.md")]
                assert len(order_files) == 1
                sha = B.order_file_sha256(order_files[0])
                _make_readonly_approvals(approvals, {"PLT-99": {"order_sha256": sha, "approved_by": "EL"}})

                # Poll 2: approved -> enqueued
                r2 = B.poll_once(
                    cfg,
                    kaneo_list_fn=lambda p: cards.get(p, []),
                    agy_runner=fake_agy,
                    active_agy_fn=lambda: 0,
                    signaller=signaller,
                    approvals_file=approvals,
                    dedupe_file=dedupe_file,
                    orders_dir=orders_dir,
                )
                assert r2["results"][0]["action"] == "enqueued"
                assert len(signalled) == 1
                wf_id, sig_name, payload, _ = signalled[0]
                await env.client.get_workflow_handle(wf_id).signal(sig_name, payload)
                board = await handle.query(ChiefWorkflow.board)
                assert "PLT-99" in board["queued"]

                # Poll 3: duplicate -> never enqueued twice
                r3 = B.poll_once(
                    cfg,
                    kaneo_list_fn=lambda p: cards.get(p, []),
                    agy_runner=fake_agy,
                    active_agy_fn=lambda: 0,
                    signaller=signaller,
                    approvals_file=approvals,
                    dedupe_file=dedupe_file,
                    orders_dir=orders_dir,
                )
                assert r3["results"][0]["action"] == "duplicate_already_enqueued"
                assert len(signalled) == 1
            ex.shutdown(wait=False)

    asyncio.run(run_e2e())


def test_finding5_setup_chief_workers_preserves_repos_kaneo_temporal_vmdispatch_and_intake(tmp_path):
    script = ROOT / "deploy" / "vm" / "setup-chief-workers.sh"
    assert script.exists()
    text = script.read_text(encoding="utf-8")
    for forbidden in ("/Users/", "limactl", "keychain"):
        assert forbidden not in text

    out_yaml = tmp_path / "orchestrator.vm.yaml"
    r = subprocess.run(
        ["bash", str(script), "generate-config", str(ROOT / "config/orchestrator.yaml"), str(out_yaml), sys.executable],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    doc = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))
    assert doc["temporal"]["namespace"] == "agentops"
    assert doc["temporal"]["target"]
    assert len(doc["repos"]) >= 6
    assert doc["vm_dispatch"]["enabled"] is True
    assert doc["vm_dispatch"]["timeout_s"] == 930
    assert "PLT-BA" in doc["vm_dispatch"]["families"]
    assert "BDAT-BA" in doc["vm_dispatch"]["families"]
    assert doc["intake"]["colocate_on"] == "chief-plt"
    assert "DEN" not in doc["intake"]["families"]
    assert set(doc["intake"]["families"].keys()) == {"CON", "LEND", "PLT", "OPF", "MSF"}


def test_worker_intake_bridge_poller_only_runs_on_designated_queue(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from orchestrator import worker as WKR

    c = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    c["worker"]["queue"] = "chief-con"
    c["intake"]["colocate_on"] = "chief-plt"
    asyncio.run(WKR._intake_bridge_poller(MagicMock(), c))

    # Designated queue runs one poll tick and exits on CancelledError
    c["worker"]["queue"] = "chief-plt"
    polled = []
    monkeypatch.setattr(B, "poll_once", lambda cfg, signaller=None: polled.append(cfg["worker"]["queue"]))
    monkeypatch.setattr(WKR.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(WKR._intake_bridge_poller(MagicMock(), c))
    assert polled == ["chief-plt"]


def test_amend02_invalid_draft_discarded_and_valid_appends_rules_and_pagination_and_deferred(tmp_path):
    # Invalid draft (missing card_key/ids) is discarded
    mapping = B.require_use_case_mapping(MAPPED_DESC)
    spec = {"chief": "PLT", "repo": "COPUR/chief-orchestrator"}
    card = {"card_key": "PLT-50", "title": "My Card", "description": MAPPED_DESC}

    def bad_agy(prompt, order_path, timeout_s):
        order_path.parent.mkdir(parents=True, exist_ok=True)
        order_path.write_text("bad draft missing ids\n", encoding="utf-8")
        return str(order_path)

    r_bad = B.draft_order_for_card(card=card, family_spec=spec, mapping=mapping, orders_dir=tmp_path / "o1", failures_file=tmp_path / "f1.json", agy_runner=bad_agy, active_agy_fn=lambda: 0)
    assert r_bad["action"] == "invalid_draft_discarded"
    assert [p for p in (tmp_path / "o1").glob("plt-50-*.md") if not p.name.endswith(".card.md")] == []

    # Valid draft gets fixed rules line appended
    def good_agy(prompt, order_path, timeout_s):
        order_path.parent.mkdir(parents=True, exist_ok=True)
        order_path.write_text("# PLT-50 UC-PLT-03 PLT-FS-03 PLT-F03\n", encoding="utf-8")
        return str(order_path)

    r_ok = B.draft_order_for_card(card=card, family_spec=spec, mapping=mapping, orders_dir=tmp_path / "o2", failures_file=tmp_path / "f2.json", agy_runner=good_agy, active_agy_fn=lambda: 0)
    assert r_ok["action"] == "drafted"
    assert B.FIXED_RULES_LINE in pathlib.Path(r_ok["order_path"]).read_text(encoding="utf-8")

    # Pagination (page_limit=2: page 1 has 2 items, page 2 has 1 item) + descriptionDeferred hydration
    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    sf = tmp_path / "k.env"
    sf.write_text("KANEO_API_KEY=tok-pag\n")
    cfg["vm_dispatch"]["kaneo_secret_file"] = str(sf)

    class _Resp:
        def __init__(self, payload):
            self._p = payload
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps(self._p).encode()

    def pag_opener(req, timeout=15):
        u = req.full_url
        if "page=1" in u:
            return _Resp({"columns": [{"slug": "to-do", "tasks": [{"id": "t1", "descriptionDeferred": True}, {"id": "t2", "description": "ok"}]}]})
        if "page=2" in u:
            return _Resp({"columns": [{"slug": "to-do", "tasks": [{"id": "t3", "description": "p2"}]}]})
        if u.endswith("/api/task/t1"):
            return _Resp({"id": "t1", "description": "hydrated-desc"})
        raise AssertionError(f"unexpected url {u}")

    got = B.list_kaneo_todo_cards(cfg, "pid1", opener=pag_opener, page_limit=2)
    assert [t["id"] for t in got] == ["t1", "t2", "t3"]
    assert got[0]["description"] == "hydrated-desc"
    assert got[0]["descriptionDeferred"] is False


def test_amend03_generated_vm_config_loads_and_builds_chief_plt_workers_and_keeps_original_commands(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from orchestrator import worker as WKR
    from orchestrator.intake import worker as IW

    script = ROOT / "deploy" / "vm" / "setup-chief-workers.sh"
    text = script.read_text(encoding="utf-8")
    for required in ("remotes()", "status()", "chiefs()", "c = C.load()", "mv -f \"$CFG.new\" \"$CFG\""):
        assert required in text, f"missing {required!r} in setup-chief-workers.sh"

    out_yaml = tmp_path / "orchestrator.vm.yaml"
    r = subprocess.run(
        ["bash", str(script), "generate-config", str(ROOT / "config/orchestrator.yaml"), str(out_yaml), sys.executable],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr

    # Load generated config through the real single config loader!
    loaded = C.load(path=out_yaml, env={"CHIEF_QUEUE": "chief-plt"})
    assert loaded["intake"]["colocate_on"] == "chief-plt"
    assert loaded["intake"]["handoff"]["mode"] == "chief_enqueue"
    assert loaded["vm_dispatch"]["enabled"] is True
    assert loaded["vm_dispatch"]["timeout_s"] == 930

    # Build chief-plt workers (main + colocated intake worker)
    monkeypatch.setattr(WKR, "Worker", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(IW, "Worker", MagicMock(return_value=MagicMock()))
    ws = WKR.build_workers(MagicMock(), loaded)
    assert len(ws) == 2


def test_amend04_attempt_cap_failure_memory_exception_isolation_and_1300_char_prompt(tmp_path):
    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    cfg["worker"]["queue"] = "chief-plt"
    cfg["intake"]["colocate_on"] = "chief-plt"
    orders_dir = tmp_path / "orders"
    dedupe_file = tmp_path / "dedupe.json"
    failures_file = tmp_path / "failures.json"
    approvals = tmp_path / "approvals.json"

    prompts_seen = []

    def flaky_agy(prompt, order_path, timeout_s):
        prompts_seen.append(prompt)
        if "PLT-1" in prompt:
            raise TimeoutError("agy timed out on PLT-1")
        order_path.parent.mkdir(parents=True, exist_ok=True)
        order_path.write_text("# CON-1 UC-PLT-03 PLT-FS-03 PLT-F03\n", encoding="utf-8")
        return str(order_path)

    cards_by_proj = {
        "PLT": [
            {"id": "p1", "number": 1, "description": MAPPED_DESC},
            {"id": "p2", "number": 2, "description": MAPPED_DESC + "\nsecond"},
        ],
        "CON": [
            {"id": "c1", "number": 1, "description": MAPPED_DESC},
        ],
    }

    # Poll 1: PLT-1 throws TimeoutError (counts toward PLT cap of 1 -> PLT-2 capped!), CON-1 still succeeds!
    r1 = B.poll_once(
        cfg,
        kaneo_list_fn=lambda proj: cards_by_proj.get(proj, []),
        agy_runner=flaky_agy,
        active_agy_fn=lambda: 0,
        signaller=lambda *a: None,
        approvals_file=approvals,
        dedupe_file=dedupe_file,
        failures_file=failures_file,
        orders_dir=orders_dir,
    )
    by_card = {r["card_key"]: r["action"] for r in r1["results"]}
    assert by_card["PLT-1"] == "draft_failed"
    assert by_card["PLT-2"] == "capped_draft_limit"
    assert by_card["CON-1"] == "waiting_el_approval"
    assert all("at most 1200 characters" in p and "ONLY the order text" in p for p in prompts_seen)

    # Poll 2: PLT-1 fails a 2nd time (hits MAX_DRAFT_FAILURES=2)
    B.poll_once(
        cfg,
        kaneo_list_fn=lambda proj: [cards_by_proj["PLT"][0]] if proj == "PLT" else [],
        agy_runner=flaky_agy,
        active_agy_fn=lambda: 0,
        signaller=lambda *a: None,
        approvals_file=approvals,
        dedupe_file=dedupe_file,
        failures_file=failures_file,
        orders_dir=orders_dir,
    )
    calls_before_p3 = len(prompts_seen)

    # Poll 3: PLT-1 is skipped without calling agy (remembered >= 2 failures -> draft_failed)
    r3 = B.poll_once(
        cfg,
        kaneo_list_fn=lambda proj: [cards_by_proj["PLT"][0]] if proj == "PLT" else [],
        agy_runner=flaky_agy,
        active_agy_fn=lambda: 0,
        signaller=lambda *a: None,
        approvals_file=approvals,
        dedupe_file=dedupe_file,
        failures_file=failures_file,
        orders_dir=orders_dir,
    )
    assert r3["results"][0]["action"] == "draft_failed"
    assert len(prompts_seen) == calls_before_p3

    # Changed description resets failure count -> agy is called again!
    changed_card = {"id": "p1", "number": 1, "description": MAPPED_DESC + "\nupdated desc"}
    B.poll_once(
        cfg,
        kaneo_list_fn=lambda proj: [changed_card] if proj == "PLT" else [],
        agy_runner=flaky_agy,
        active_agy_fn=lambda: 0,
        signaller=lambda *a: None,
        approvals_file=approvals,
        dedupe_file=dedupe_file,
        failures_file=failures_file,
        orders_dir=orders_dir,
    )
    assert len(prompts_seen) == calls_before_p3 + 1


def test_plt161_live_fixes_profile_drop_prompt_repo_and_sha_env(tmp_path):
    # 2a & 2d: profiles.live.intake dropped so CHIEF_PROFILE=live keeps colocate_on=chief-plt; SHA env var honoured
    script = ROOT / "deploy" / "vm" / "setup-chief-workers.sh"
    text = script.read_text(encoding="utf-8")
    assert "SHA=${SHA:-" in text

    out_yaml = tmp_path / "orchestrator.vm.yaml"
    r = subprocess.run(
        ["bash", str(script), "generate-config", str(ROOT / "config/orchestrator.yaml"), str(out_yaml), sys.executable],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    loaded_live = C.load(path=out_yaml, env={"CHIEF_QUEUE": "chief-plt", "CHIEF_PROFILE": "live"})
    assert loaded_live["intake"]["colocate_on"] == "chief-plt"
    assert loaded_live["intake"]["handoff"]["mode"] == "chief_enqueue"

    # 2c: Target repo comes from card Repository line; PLT never defaults to COPUR/n8n-mcp
    plt_n8n = {"chief": "PLT", "repo": "COPUR/n8n-mcp"}
    assert B.extract_target_repo(MAPPED_DESC + "\n- **Repository:** COPUR/EV_PNC_infra\n", plt_n8n) == "COPUR/EV_PNC_infra"
    assert B.extract_target_repo(MAPPED_DESC, plt_n8n) == "UNCONFIRMED"


def test_extract_target_repo_hedef_repo_trailing_meta_and_multiple_repos():
    lend_spec = {"chief": "LEND", "repo": "COPUR/enhanced-loan-management"}
    desc_hedef = MAPPED_DESC + "\n**Hedef repo:** COPUR/elms-core · branch main · owner LEND\n"
    assert B.extract_target_repo(desc_hedef, lend_spec) == "COPUR/elms-core"

    desc_hedef_bt = MAPPED_DESC + "\n- **Hedef repo:** `COPUR/consent-api`\n"
    assert B.extract_target_repo(desc_hedef_bt, lend_spec) == "COPUR/consent-api"

    desc_multi = MAPPED_DESC + "\n**Hedef repo:** COPUR/repo-a, COPUR/repo-b\n"
    assert B.extract_target_repo(desc_multi, lend_spec) == "UNCONFIRMED"

    desc_two_lines = MAPPED_DESC + "\nRepository: COPUR/repo-a\n**Hedef repo:** COPUR/repo-b\n"
    assert B.extract_target_repo(desc_two_lines, lend_spec) == "UNCONFIRMED"
