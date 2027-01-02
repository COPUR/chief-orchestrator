"""Assign-only Kaneo client (the owner approved 9 Dec 2026 10:31, relayed by Kai).

The orchestrator's Kaneo account may only set a card's assignee to the owner the runner expects for that card's
project. Every other Kaneo operation is refused before any network call, and every attempt (refused, planned,
applied, failed) is appended to an orchestrator-side hash-chained audit record.
"""
import json
import pathlib
import tempfile
import unittest

from orchestrator import kaneo_assign as KA


TASKS = {
    # taskId: (project slug, number, assignee user id or None)
    "t-con49": ("CON", 49, None),
    "t-elms6": ("ELMS", 6, None),
    "t-elms57": ("ELMS", 57, None),
    "t-plt8": ("PLT", 8, None),
    "t-opf7": ("OPF", 7, None),
    "t-msf8": ("MSF", 8, None),
    "t-den4": ("DEN", 4, "u-den"),
}
USERS = {"u-con": "Consent squad agent", "u-elms": "ELMS squad agent", "u-plt": "Platform squad agent",
         "u-opf": "OPF squad agent", "u-msf": "MSF squad agent", "u-den": "DEN squad agent"}


class FakeTransport:
    """Records every HTTP call; serves GET task and PUT assignee."""

    def __init__(self):
        self.calls = []
        self.tasks = {k: list(v) for k, v in TASKS.items()}
        self.fail_put = False

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        parts = path.strip("/").split("/")
        if method == "GET" and parts[:3] == ["api", "task", parts[2]] and parts[2] in self.tasks:
            slug, num, assignee = self.tasks[parts[2]]
            return 200, {"id": parts[2], "number": num, "projectId": "pid-" + slug, "userId": assignee,
                         "assigneeName": USERS.get(assignee)}
        if method == "PUT" and len(parts) == 4 and parts[:3] == ["api", "task", "assignee"]:
            if self.fail_put:
                return 403, {"message": "missing task:assign permission"}
            tid = parts[3]
            self.tasks[tid][2] = body.get("userId")
            return 200, {"id": tid, "userId": body.get("userId")}
        return 404, {"message": "not found"}


def make_cfg(tmp):
    return {
        "kaneo": {
            "base_url": "http://127.0.0.1:5173",
            "audit_file": str(pathlib.Path(tmp) / "kaneo-assign-audit.jsonl"),
            "container": "agent-squads-mcp-orchestrator-agent-1",
            "allowed_operations": [
                {"method": "GET", "path": "/api/task/{taskId}"},
                {"method": "PUT", "path": "/api/task/assignee/{taskId}"},
            ],
            # keyed by Kaneo project id (GET /api/task/{id} returns projectId, not the slug)
            "expected_owners": {
                "pid-CON": {"project": "CON", "user_id": "u-con", "agent": "consent-agent"},
                "pid-ELMS": {"project": "ELMS", "user_id": "u-elms", "agent": "elms-agent"},
                "pid-PLT": {"project": "PLT", "user_id": "u-plt", "agent": "platform-agent"},
                "pid-OPF": {"project": "OPF", "user_id": "u-opf", "agent": "opf-agent"},
                "pid-MSF": {"project": "MSF", "user_id": "u-msf", "agent": "msf-agent"},
                "pid-DEN": {"project": "DEN", "user_id": "u-den", "agent": "den-agent"},
            },
        }
    }


class AllowlistTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.t = FakeTransport()
        self.c = KA.AssignOnlyKaneoClient(make_cfg(self.tmp), transport=self.t)

    def test_every_other_operation_is_refused_before_network(self):
        refused = [
            ("PUT", "/api/task/status/t-con49"),
            ("PUT", "/api/task/description/t-con49"),
            ("PUT", "/api/task/title/t-con49"),
            ("PUT", "/api/task/priority/t-con49"),
            ("PUT", "/api/task/t-con49"),
            ("DELETE", "/api/task/t-con49"),
            ("POST", "/api/task/p1"),
            ("POST", "/api/comment/t-con49"),
            ("PUT", "/api/task/move/t-con49"),
            ("POST", "/api/external-link/task/t-con49"),
            ("PUT", "/api/workspaces/w1/members/u1/role"),
            ("POST", "/api/auth/organization/create-role"),
            ("GET", "/api/task/assignee/t-con49"),
            ("PATCH", "/api/task/assignee/t-con49"),
            ("PUT", "/api/task/assignee/t-con49/extra"),
            ("PUT", "/api/task/assignee/"),
        ]
        for method, path in refused:
            with self.subTest(op=f"{method} {path}"):
                with self.assertRaises(KA.OperationRefused):
                    self.c.request(method, path, {"x": 1})
        self.assertEqual(self.t.calls, [], "a refused operation must never reach the network")

    def test_allowlisted_operations_pass(self):
        self.c.request("GET", "/api/task/t-con49")
        self.assertEqual(self.t.calls[-1][0:2], ("GET", "/api/task/t-con49"))


class AssignTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.t = FakeTransport()
        self.cfg = make_cfg(self.tmp)
        self.c = KA.AssignOnlyKaneoClient(self.cfg, transport=self.t)

    def audit(self):
        p = pathlib.Path(self.cfg["kaneo"]["audit_file"])
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []

    def test_assign_to_expected_owner(self):
        r = self.c.assign("t-elms57", "u-elms", reason="runner expected owner")
        self.assertEqual(r["result"], "assigned")
        self.assertEqual(self.t.tasks["t-elms57"][2], "u-elms")
        puts = [c for c in self.t.calls if c[0] == "PUT"]
        self.assertEqual(puts, [("PUT", "/api/task/assignee/t-elms57", {"userId": "u-elms"})])

    def test_assign_to_non_expected_owner_refused(self):
        with self.assertRaises(KA.AssigneeRefused):
            self.c.assign("t-elms57", "u-opf", reason="runner expected owner")
        self.assertEqual([c for c in self.t.calls if c[0] == "PUT"], [])
        rec = self.audit()[-1]
        self.assertEqual(rec["result"], "refused-not-expected-owner")
        self.assertEqual(rec["card"], "ELMS-57")

    def test_project_without_mapping_refused(self):
        self.t.tasks["t-xyz"] = ["XYZ", 1, None]
        with self.assertRaises(KA.AssigneeRefused):
            self.c.assign("t-xyz", "u-con", reason="runner expected owner")
        self.assertEqual([c for c in self.t.calls if c[0] == "PUT"], [])

    def test_unassign_refused(self):
        with self.assertRaises(KA.AssigneeRefused):
            self.c.assign("t-den4", None, reason="runner expected owner")
        self.assertEqual([c for c in self.t.calls if c[0] == "PUT"], [])

    def test_already_assigned_to_expected_owner_is_noop(self):
        r = self.c.assign("t-den4", "u-den", reason="runner expected owner")
        self.assertEqual(r["result"], "noop-already-expected-owner")
        self.assertEqual([c for c in self.t.calls if c[0] == "PUT"], [])

    def test_dry_run_does_not_write(self):
        r = self.c.assign("t-con49", "u-con", reason="runner expected owner", dry_run=True)
        self.assertEqual(r["result"], "planned")
        self.assertEqual([c for c in self.t.calls if c[0] == "PUT"], [])

    def test_audit_records_card_old_new_reason_time_and_is_chained(self):
        self.c.assign("t-con49", "u-con", reason="runner expected owner")
        self.c.assign("t-plt8", "u-plt", reason="runner expected owner")
        recs = self.audit()
        self.assertEqual(len(recs), 2)
        r = recs[0]
        for k in ("card", "task_id", "old_assignee", "new_assignee", "reason", "at", "result", "prev_hash", "hash"):
            self.assertIn(k, r)
        self.assertEqual(r["card"], "CON-49")
        self.assertIsNone(r["old_assignee"])
        self.assertEqual(r["new_assignee"], "u-con")
        self.assertEqual(r["reason"], "runner expected owner")
        self.assertEqual(recs[1]["prev_hash"], recs[0]["hash"])
        self.assertTrue(KA.verify_audit_chain(pathlib.Path(self.cfg["kaneo"]["audit_file"])))

    def test_tampered_audit_detected(self):
        self.c.assign("t-con49", "u-con", reason="runner expected owner")
        self.c.assign("t-plt8", "u-plt", reason="runner expected owner")
        p = pathlib.Path(self.cfg["kaneo"]["audit_file"])
        lines = p.read_text().splitlines()
        rec = json.loads(lines[0]); rec["new_assignee"] = "u-opf"; lines[0] = json.dumps(rec)
        p.write_text("\n".join(lines) + "\n")
        self.assertFalse(KA.verify_audit_chain(p))

    def test_failed_put_is_audited(self):
        self.t.fail_put = True
        r = self.c.assign("t-msf8", "u-msf", reason="runner expected owner")
        self.assertEqual(r["result"], "failed")
        self.assertEqual(self.audit()[-1]["result"], "failed")

    def test_audit_never_contains_api_key(self):
        self.c.assign("t-opf7", "u-opf", reason="runner expected owner")
        txt = pathlib.Path(self.cfg["kaneo"]["audit_file"]).read_text().lower()
        self.assertNotIn("api_key", txt)
        self.assertNotIn("x-api-key", txt)


class ConfigTest(unittest.TestCase):
    def test_loader_defaults_and_validates_kaneo_section(self):
        from orchestrator import config
        c = config.load(env={})
        self.assertIn("kaneo", c)
        owners = c["kaneo"]["expected_owners"]
        by_project = {v["project"]: v for v in owners.values()}
        for slug in ("CON", "ELMS", "PLT", "OPF", "MSF"):
            self.assertIn(slug, by_project)
            self.assertTrue(by_project[slug]["user_id"])
        ops = {(o["method"], o["path"]) for o in c["kaneo"]["allowed_operations"]}
        self.assertEqual(ops, {("GET", "/api/task/{taskId}"), ("PUT", "/api/task/assignee/{taskId}")})


if __name__ == "__main__":
    unittest.main()


class MoreBranchesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.t = FakeTransport()
        self.cfg = make_cfg(self.tmp)
        self.c = KA.AssignOnlyKaneoClient(self.cfg, transport=self.t)

    def test_invalid_task_id_refused(self):
        with self.assertRaises(KA.OperationRefused):
            self.c.assign("../x", "u-con", reason="runner expected owner")
        self.assertEqual(self.t.calls, [])

    def test_get_failure_is_audited(self):
        r = self.c.assign("t-missing", "u-con", reason="runner expected owner")
        self.assertEqual(r["result"], "failed")

    def test_no_owner_mapping_result_recorded(self):
        self.t.tasks["t-xyz"] = ["XYZ", 1, None]
        with self.assertRaises(KA.AssigneeRefused):
            self.c.assign("t-xyz", "u-con", reason="runner expected owner")

    def test_chain_detects_prev_hash_break_and_blank_lines_and_missing_file(self):
        p = pathlib.Path(self.cfg["kaneo"]["audit_file"])
        self.assertTrue(KA.verify_audit_chain(p))  # missing file
        self.c.assign("t-con49", "u-con", reason="runner expected owner")
        self.c.assign("t-plt8", "u-plt", reason="runner expected owner")
        lines = p.read_text().splitlines()
        p.write_text(lines[0] + "\n\n" + lines[1] + "\n")  # blank line ignored
        self.assertTrue(KA.verify_audit_chain(p))
        rec = json.loads(lines[1]); rec["prev_hash"] = "f" * 64
        p.write_text(lines[0] + "\n" + json.dumps(rec) + "\n")
        self.assertFalse(KA.verify_audit_chain(p))

    def test_relative_audit_path_resolves_under_repo_root(self):
        cfg = make_cfg(self.tmp)
        cfg["kaneo"]["audit_file"] = "var/kaneo-assign/audit.jsonl"
        c = KA.AssignOnlyKaneoClient(cfg, transport=self.t)
        from orchestrator import config
        self.assertEqual(c.audit_path, config.ROOT / "var/kaneo-assign/audit.jsonl")


class TransportTest(unittest.TestCase):
    def _run(self, returncode=0, stdout="", stderr=""):
        import subprocess as sp
        from unittest import mock
        cfg = make_cfg(tempfile.mkdtemp())
        t = KA.container_transport(cfg)
        cp = sp.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)
        with mock.patch.object(KA.subprocess, "run", return_value=cp) as m:
            res = t("PUT", "/api/task/assignee/t1", {"userId": "u"})
        args = m.call_args[0][0]
        self.assertEqual(args[:4], ["docker", "exec", "-i", "agent-squads-mcp-orchestrator-agent-1"])
        self.assertNotIn("KANEO_API_KEY=", json.dumps(m.call_args.kwargs))
        return res

    def test_json_payload(self):
        self.assertEqual(self._run(stdout=json.dumps({"status": 200, "text": "{\"id\":\"t1\"}"})), (200, {"id": "t1"}))

    def test_empty_and_non_json_payload(self):
        self.assertEqual(self._run(stdout=json.dumps({"status": 204, "text": ""})), (204, {}))
        st, body = self._run(stdout=json.dumps({"status": 502, "text": "<html>bad gateway</html>"}))
        self.assertEqual(st, 502); self.assertIn("raw", body)

    def test_transport_error_raises(self):
        with self.assertRaises(RuntimeError):
            self._run(returncode=1, stderr="boom")

    def test_default_transport_is_container(self):
        from unittest import mock
        cfg = make_cfg(tempfile.mkdtemp())
        with mock.patch.object(KA, "container_transport", return_value=lambda *a, **k: (200, {})) as m:
            KA.AssignOnlyKaneoClient(cfg)
        m.assert_called_once()


class CliTest(unittest.TestCase):
    def _cli(self, argv, fake_client):
        from unittest import mock
        import io, contextlib
        buf = io.StringIO()
        with mock.patch.object(KA._config, "cfg", return_value=make_cfg(tempfile.mkdtemp())), \
             mock.patch.object(KA, "AssignOnlyKaneoClient", return_value=fake_client), \
             contextlib.redirect_stdout(buf):
            rc = KA.main(argv)
        return rc, json.loads(buf.getvalue())

    def test_cli_assign_ok_and_refused_and_verify(self):
        from unittest import mock
        fake = mock.Mock()
        fake.assign.return_value = {"result": "planned"}
        rc, out = self._cli(["assign", "--task-id", "t", "--assignee", "u", "--dry-run"], fake)
        self.assertEqual((rc, out["result"]), (0, "planned"))
        fake.assign.side_effect = KA.AssigneeRefused("nope")
        rc, out = self._cli(["assign", "--task-id", "t", "--assignee", "u"], fake)
        self.assertEqual((rc, out["result"]), (2, "refused"))
        fake.assign.side_effect = None
        fake.assign.return_value = {"result": "failed"}
        rc, out = self._cli(["assign", "--task-id", "t", "--assignee", "u"], fake)
        self.assertEqual(rc, 1)
        fake.audit_path = pathlib.Path(tempfile.mkdtemp()) / "none.jsonl"
        rc, out = self._cli(["verify-audit"], fake)
        self.assertEqual((rc, out["chain_ok"]), (0, True))
