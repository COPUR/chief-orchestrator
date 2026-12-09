"""Integration: AAA interceptors on the REAL Temporal server (namespace agentops), own throwaway queue aaa-it-*.
The client interceptor stamps the caller's identity, the workflow interceptor propagates it to activities and the
activity interceptor authorises against the queue + activity policy, writes audit rows and denies otherwise."""
import asyncio, concurrent.futures, datetime, json, pathlib, sys, uuid
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowFailureError
from temporalio.worker import Worker
from orchestrator import config as OC
from orchestrator.aaa import identity as I, audit as A, temporal as T


@activity.defn(name="aaa_it_write")
def aaa_it_write(x: str) -> str:
    me = I.current()
    return f"{x}:{getattr(me, 'client_id', None)}:{getattr(me, 'on_behalf_of', None)}"


@workflow.defn(name="AaaItWorkflow", sandboxed=False)
class AaaItWorkflow:
    @workflow.run
    async def run(self, x: str) -> str:
        return await workflow.execute_activity("aaa_it_write", x, start_to_close_timeout=datetime.timedelta(seconds=20),
                                               retry_policy=__import__("temporalio.common", fromlist=["RetryPolicy"]).RetryPolicy(maximum_attempts=1))


def run(q, identity, catalog, store, *, stamp=True, enforce=True):
    async def go():
        cfg = OC.load(env={})
        policy = {"aaa_it_write": ("write", "repo")}
        base = await Client.connect(cfg["temporal"]["target"], namespace=cfg["temporal"]["namespace"])
        c = await Client.connect(cfg["temporal"]["target"], namespace=cfg["temporal"]["namespace"],
                                 interceptors=[T.ClientIdentityInterceptor()] if stamp else [])
        aaa = T.AaaWorkerInterceptor(catalog=catalog, store=store, policy=policy, queue_repo={q: "daily-ev-news-agent"}, enforce=enforce)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            async with Worker(base, task_queue=q, workflows=[AaaItWorkflow], activities=[aaa_it_write],
                              activity_executor=ex, interceptors=[aaa]):
                if identity is None:
                    return await c.execute_workflow(AaaItWorkflow.run, "hi", id=f"{q}-wf", task_queue=q,
                                                    execution_timeout=datetime.timedelta(seconds=40))
                with I.acting_as(identity):
                    return await c.execute_workflow(AaaItWorkflow.run, "hi", id=f"{q}-wf", task_queue=q,
                                                    execution_timeout=datetime.timedelta(seconds=40))
    return asyncio.run(go())


def queue():
    return f"aaa-it-{uuid.uuid4().hex[:8]}"   # own throwaway queue names only


def granted(catalog, cid, *roles):
    c = dict(catalog); i = c[cid]
    c[cid] = I.Identity(i.client_id, i.actor_type, frozenset(set(i.roles) | set(roles)), credential_service=i.credential_service)
    return c


@pytest.fixture()
def cat():
    from orchestrator.aaa import settings as S
    return I.catalog(OC.load(env={}), S.load(env={}))


def rows(st):
    return [json.loads(r["body"]) for r in st.rows()]


def test_allowed_identity_runs_and_is_audited(tmp_path, cat):
    st, q = A.FileStore(tmp_path / "t.jsonl"), queue()
    c = granted(cat, "agent-den", f"queue:{q}:submit")
    res = run(q, I.delegated(c["agent-den"], "ali", "jti-it"), c, st)
    assert res == "hi:agent-den:ali"
    ev = rows(st)
    assert [e["action"] for e in ev] == ["temporal.activity.aaa_it_write", "temporal.activity.aaa_it_write.result"]
    assert ev[0]["decision"] == "allow" and ev[0]["on_behalf_of"] == "ali" and ev[0]["resource"] == "repo:daily-ev-news-agent"
    assert ev[0]["credential_fingerprint"] == A.fingerprint("jti-it") and ev[1]["reason"] == "ok" and A.verify(st.rows())["ok"]


def test_identity_without_repo_write_is_denied(tmp_path, cat):
    st, q = A.FileStore(tmp_path / "t.jsonl"), queue()
    c = granted(cat, "agent-den-reviewer", f"queue:{q}:submit")
    with pytest.raises(WorkflowFailureError) as ex:
        run(q, c["agent-den-reviewer"], c, st)
    assert "aaa-denied" in str(ex.value.cause) + str(getattr(ex.value.cause, "cause", ""))
    ev = rows(st)
    assert [e["decision"] for e in ev] == ["deny"] and ev[0]["actor_id"] == "agent-den-reviewer"


def test_identity_without_queue_role_is_denied(tmp_path, cat):
    st, q = A.FileStore(tmp_path / "t.jsonl"), queue()
    with pytest.raises(WorkflowFailureError):
        run(q, cat["agent-den"], cat, st)
    ev = rows(st)
    assert ev[0]["decision"] == "deny" and "queue" in ev[0]["reason"]


def test_missing_identity_is_denied(tmp_path, cat):
    st, q = A.FileStore(tmp_path / "t.jsonl"), queue()
    with pytest.raises(WorkflowFailureError):
        run(q, None, cat, st, stamp=False)
    ev = rows(st)
    assert ev[0]["decision"] == "deny" and ev[0]["actor_id"] == "unknown" and "identity" in ev[0]["reason"]


def test_audit_mode_logs_deny_but_lets_legacy_unstamped_calls_through(tmp_path, cat):
    st, q = A.FileStore(tmp_path / "t.jsonl"), queue()
    assert run(q, None, cat, st, stamp=False, enforce=False) == "hi:None:None"
    ev = rows(st)
    assert ev[0]["decision"] == "deny" and ev[0]["reason"].startswith("not enforced:")
    assert ev[-1]["action"].endswith(".result") and ev[-1]["reason"] == "ok"
