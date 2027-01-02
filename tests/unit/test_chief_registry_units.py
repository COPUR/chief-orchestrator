"""Chief registry (the owner, 9 Dec 2026 15:34): chiefs onboard themselves instead of a static list. Unit level: register,
heartbeat, deregister, list, health by TTL, selection of a healthy chief, the per-chief work outbox (next_work), the
hash-chained audit and input validation. Nothing is ever deleted: deregistered chiefs and finished work stay on record."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator.chiefs import registry as R
from orchestrator import kaneo_assign as KA


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def reg(tmp_path, ttl=60, clock=None):
    return R.ChiefRegistry(tmp_path / "chiefs", ttl_s=ttl, clock=clock or Clock())


def den(r, cid="den-chief", **kw):
    a = dict(family="DEN", task_queue="chief-den", capabilities=["tdd", "bdd"], kaneo_user="FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
             identity_ref="keychain:chief.den.orch-token", by=f"chief:{cid}")
    a.update(kw)
    return r.register(cid, **a)


def test_register_then_list_shows_live_healthy_chief(tmp_path):
    r = reg(tmp_path)
    rec = den(r)
    assert rec["status"] == "live" and rec["family"] == "DEN" and rec["task_queue"] == "chief-den"
    assert rec["capabilities"] == ["bdd", "tdd"]
    [only] = r.list()
    assert only["chief_id"] == "den-chief" and only["healthy"] is True


def test_heartbeat_keeps_chief_live_and_lapse_makes_it_unhealthy(tmp_path):
    clk = Clock()
    r = reg(tmp_path, ttl=60, clock=clk)
    den(r)
    clk.t += 59
    assert r.healthy("den-chief")
    clk.t += 2
    assert not r.healthy("den-chief")
    r.heartbeat("den-chief", by="chief:den-chief")
    assert r.healthy("den-chief")


def test_heartbeat_of_unknown_or_deregistered_chief_is_refused(tmp_path):
    r = reg(tmp_path)
    with pytest.raises(R.RegistryError):
        r.heartbeat("nobody", by="x")
    den(r)
    r.deregister("den-chief", by="chief:den-chief")
    with pytest.raises(R.RegistryError):
        r.heartbeat("den-chief", by="chief:den-chief")
    assert r.get("den-chief")["status"] == "deregistered"          # kept on record, never deleted
    assert not r.healthy("den-chief")


def test_select_picks_most_recent_healthy_chief_of_the_family(tmp_path):
    clk = Clock()
    r = reg(tmp_path, ttl=60, clock=clk)
    den(r, "den-a")
    clk.t += 10
    den(r, "den-b")
    den(r, "con-a", family="CON", task_queue="chief-con")
    assert r.select("DEN")["chief_id"] == "den-b"
    clk.t += 55                                                     # den-a lapsed (65 s), den-b still fresh (55 s)
    assert r.select("DEN")["chief_id"] == "den-b"
    clk.t += 10
    assert r.select("DEN") is None
    assert r.select("MSF") is None


def test_list_filters_by_family(tmp_path):
    r = reg(tmp_path)
    den(r, "den-a"); den(r, "con-a", family="CON", task_queue="chief-con")
    assert [c["chief_id"] for c in r.list("CON")] == ["con-a"]


def test_reregistering_updates_and_revives(tmp_path):
    r = reg(tmp_path)
    den(r)
    r.deregister("den-chief", by="chief:den-chief")
    rec = den(r, capabilities=["tdd"])
    assert rec["status"] == "live" and rec["capabilities"] == ["tdd"] and rec["registrations"] == 2


@pytest.mark.parametrize("field,value", [
    ("family", "den"), ("family", "D"), ("task_queue", "release"), ("task_queue", "chief-con"),
    ("kaneo_user", "bad user"), ("identity_ref", "plain-token-value"), ("capabilities", "tdd"),
    ("capabilities", ["x" * 81]), ("capabilities", ["ok"] * 51)])
def test_register_validates_every_field(tmp_path, field, value):
    r = reg(tmp_path)
    with pytest.raises(R.RegistryError):
        den(r, **{field: value})


def test_bad_chief_id_refused(tmp_path):
    with pytest.raises(R.RegistryError):
        den(reg(tmp_path), "Bad Id")


def test_outbox_next_work_is_fifo_and_marks_taken(tmp_path):
    r = reg(tmp_path)
    den(r)
    r.enqueue_work("den-chief", {"card_key": "DEN-1", "workflow_id": "card-DEN-1", "title": "a"})
    r.enqueue_work("den-chief", {"card_key": "DEN-2", "workflow_id": "card-DEN-2", "title": "b"})
    w = r.next_work("den-chief")
    assert w["card_key"] == "DEN-1" and w["state"] == "taken"
    assert r.next_work("den-chief")["card_key"] == "DEN-2"
    assert r.next_work("den-chief") is None
    assert r.work_for("den-chief", "DEN-1")["state"] == "taken"


def test_enqueue_same_card_replaces_instead_of_duplicating(tmp_path):
    r = reg(tmp_path)
    den(r)
    r.enqueue_work("den-chief", {"card_key": "DEN-1", "workflow_id": "w1"})
    r.enqueue_work("den-chief", {"card_key": "DEN-1", "workflow_id": "w1", "title": "changed"})
    assert r.next_work("den-chief")["title"] == "changed"
    assert r.next_work("den-chief") is None


def test_finish_work_moves_to_history_and_unknown_work_is_refused(tmp_path):
    r = reg(tmp_path)
    den(r)
    r.enqueue_work("den-chief", {"card_key": "DEN-1", "workflow_id": "w1"})
    done = r.finish_work("den-chief", "DEN-1", "requeued")
    assert done["state"] == "requeued"
    assert r.work_for("den-chief", "DEN-1") is None and r.next_work("den-chief") is None
    assert r.history("den-chief")[-1]["card_key"] == "DEN-1"
    with pytest.raises(R.RegistryError):
        r.finish_work("den-chief", "DEN-404", "completed")
    with pytest.raises(R.RegistryError):
        r.enqueue_work("den-chief", {"card_key": "DEN-2"})        # no workflow id
    with pytest.raises(R.RegistryError):
        r.enqueue_work("ghost", {"card_key": "DEN-2", "workflow_id": "w"})


def test_every_change_is_audited_in_a_verifiable_chain(tmp_path):
    r = reg(tmp_path)
    den(r); r.heartbeat("den-chief", by="chief:den-chief"); r.deregister("den-chief", by="orchestrator:admin")
    lines = r.audit_path.read_text().splitlines()
    assert [__import__("json").loads(l)["event"] for l in lines] == ["register", "heartbeat", "deregister"]
    assert KA.verify_audit_chain(r.audit_path)


def test_from_config_uses_loader_values(tmp_path):
    c = {"chiefs": {"store_dir": str(tmp_path / "x"), "heartbeat_ttl_s": 120}}
    r = R.from_config(c)
    assert r.ttl_s == 120 and r.root == tmp_path / "x"


def test_corrupt_store_is_an_error_not_silent_reset(tmp_path):
    r = reg(tmp_path)
    den(r)
    (tmp_path / "chiefs" / "chiefs.json").write_text("{not json")
    with pytest.raises(R.RegistryError):
        r.list()
