"""Intake store: idempotent upsert, revisions, status updates, listing, cursors, hash-chained audit."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import model as M, store as S


def test_upsert_create_duplicate_update_and_audit(tmp_path):
    st = S.IntakeStore(tmp_path / "i")
    a = M.WorkItem("mcp", "a-1", title="A").to_dict()
    r1, o1 = st.upsert(a, "u1")
    r2, o2 = st.upsert(a, "u2")
    b = M.WorkItem("mcp", "a-1", title="A2").to_dict()
    r3, o3 = st.upsert(b, "u1")
    assert (o1, o2, o3) == ("created", "duplicate", "updated") and r3["revision"] == 2 and r3["owner"] == "u1"
    assert r3["history"][0]["revision"] == 1
    st.update(a["id"], status="ready", sink={"sink": "x", "action": "recorded"})
    rec = st.get(a["id"])
    assert rec["status"] == "ready" and rec["sinks"][0]["sink"] == "x"
    assert st.verify_audit()
    lines = (tmp_path / "i/audit.jsonl").read_text().splitlines()
    assert [json.loads(l)["event"] for l in lines][:3] == ["created", "duplicate", "updated"]


def test_audit_tamper_is_detected_and_tokens_are_masked(tmp_path):
    st = S.IntakeStore(tmp_path)
    st.audit("x", note="token=abcdefghijklmnopqrstuvwx")
    st.audit("y")
    f = tmp_path / "audit.jsonl"
    assert "abcdefghijklmnop" not in f.read_text()
    lines = f.read_text().splitlines()
    d = json.loads(lines[0]); d["event"] = "forged"; lines[0] = json.dumps(d, sort_keys=True)
    f.write_text("\n".join(lines) + "\n")
    assert st.verify_audit() is False
    d = json.loads(lines[1]); d["prev"] = "0" * 64; lines[1] = json.dumps(d, sort_keys=True)
    f.write_text("\n".join(lines) + "\n\n")
    assert st.verify_audit() is False
    assert S.IntakeStore(tmp_path / "none").verify_audit() is True


def test_list_filters_cursor_and_find_card(tmp_path):
    st = S.IntakeStore(tmp_path)
    assert st.all() == [] and st.cursor("jira") is None
    for i in range(3):
        st.upsert(M.WorkItem("jira" if i else "figma", f"K-{i}", title=str(i)).to_dict(), "o" if i else "p")
    assert len(st.list()) == 3 and len(st.list(owner="o")) == 2 and len(st.list(source="figma")) == 1
    assert st.list(status="ready") == [] and len(st.list(limit=1)) == 1
    wid = M.WorkItem("jira", "K-1").id
    assert st.find_card("jira", "K-1") is None
    st.update(wid, card="DEN-9")
    assert st.find_card("jira", "K-1") == "DEN-9"
    st.set_cursor("jira", "2026-12-09 10:00"); st.set_cursor("figma", "{}")
    assert st.cursor("jira") == "2026-12-09 10:00"


def test_bad_ids_and_statuses_are_refused(tmp_path):
    st = S.IntakeStore(tmp_path)
    with pytest.raises(S.StoreError):
        st.get("../../etc/passwd")
    with pytest.raises(S.StoreError):
        st.get("wi-0000000000000000")
    a = M.WorkItem("mcp", "x").to_dict(); st.upsert(a, "u")
    with pytest.raises(S.StoreError):
        st.update(a["id"], status="merged")
