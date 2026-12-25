"""Locked journey (EL-147 / Card D): VM ops scripts in platform repository.

Mapping: UC-PLT-72 / PLT-FS-23 / PLT-F117 / plt/117_ops_scripts_in_platform_repo.feature.
Golden principles: RULE-CONC-02 [BLOCKER] (explicit timeout, bounded retry with
exponential backoff + jitter, circuit breaker), RULE-DIST-01 [CRITICAL]
(honour Retry-After on 429; Kaneo throttle <= 1 request/s default), RULE-SEC-01
[BLOCKER] (no hardcoded secrets, personal names, locations, host names or paths;
all masking lists and unit settings from uncommitted external config),
RULE-GATE-01..04 [BLOCKER], RULE-GOV-03 [BLOCKER].

Public interface required under `orchestrator.ops_platform`
(`src/orchestrator/ops_platform/`):

1. `anonymize_text(text: str | None, masking_cfg: dict | None = None) -> str | None`
   - Returns `None` when `text is None`, else redacts secret tokens (`gh[pousr]_*`,
     `github_pat_*`, `Bearer <tok>`, Telegram `<digits>:<30+chars>`,
     `password|passwd|secret|token|api_key=<val>`) to `"[REDACTED]"`, masks
     filesystem and tilde-home paths to `"[path]"`, and replaces
     configured terms from `masking_cfg`:
     * `owner_aliases: list[str]` -> `"owner"`
     * `names: list[str]` -> `"[owner-name]"`
     * `locations: list[str]` -> `"[location]"`
     * `hosts: list[str]` -> `"[host]"`
     Zero personal names, location names, user names, or host names may be
     hardcoded in committed source code.

2. `reset_ops_http_state() -> None`
   - Clears any module-level circuit-breaker or throttle state for test isolation.

3. `run_kaneo_github_sync(cfg: dict, *, apply: bool = False, kaneo_transport=None, github_transport=None, clock=None, report_path=None) -> dict`
   - Reads `cfg["ops_platform"]["sync"]` and `cfg["ops_platform"]["masking"]`.
   - `kaneo_transport(method: str, url: str, headers: dict, timeout: float) -> tuple[int, dict, Any]`
     (GET only; Kaneo is read-only source of truth).
   - `github_transport(query: str, variables: dict, headers: dict, timeout: float) -> tuple[int, dict, dict]`
     (GraphQL transport; zero `mutation` calls when `apply=False`; never calls
     `deleteProjectV2Item` or `deleteProjectV2`; newly ensured boards set
     `public: true`, never `public: false`).
   - `clock`: object with `.monotonic() -> float`, `.sleep(seconds: float) -> None`,
     and optional `.jitter() -> float` in `[0.0, 1.0)`.
   - Default `min_interval_s` is `1.0` (`<= 1` request/s to Kaneo); per-run GET
     cache avoids duplicate Kaneo GETs for the same path; explicit `0 < timeout <= 60`;
     honours `Retry-After` on 429/503; bounded retries (`<= 6` attempts) with
     exponential backoff + jitter; circuit breaker opens after `breaker_threshold`
     consecutive retryable failures and half-opens after `breaker_cooldown_s`.
   - Fails closed (`ok=False, status="red"`) with:
     * `reason="invalid_external_config"` when required external settings or secret
       files are missing/unreadable or contain unresolved `__...__` placeholders;
     * `reason="forbidden_operation"` when `direction != "kaneo-to-github-only"`,
       `allow_delete` is truthy, or `write_back_kaneo` is truthy;
     * `reason="circuit_open"` while breaker is open before cooldown;
     * `reason="upstream_unavailable"` when retries exhaust.
   - Returns:
     `{"ok": bool, "status": "green"|"red", "mode": "apply"|"dry-run", "reason": str,
       "findings": list[str], "boards": list[dict], "ensured_boards": list[dict],
       "requests": {"kaneo": int, "github": int}}`.

4. `build_and_send_status_report(cfg: dict, *, dry_run: bool = False, force: bool = False, now_tsi=None, command_runner=None, kaneo_transport=None, telegram_transport=None, clock=None) -> dict`
   - Reads `cfg["ops_platform"]["status_report"]` and `cfg["ops_platform"]["masking"]`.
   - `command_runner(argv: list[str], timeout: float) -> tuple[int, str, str]`.
   - `telegram_transport(url: str, form_fields: dict, timeout: float) -> tuple[int, dict]`.
   - Deterministic (zero LLM calls), TSİ fixed at UTC+03:00 (no hardcoded IANA
     Continent/City literal), Kaneo queries throttled `<= 1` request/s, skips
     sending outside `active_hours_tsi` unless `force=True` and in `dry_run=True`,
     redacts secrets and never echoes bot token on error.
   - Returns:
     `{"ok": bool, "status": "green"|"red", "sent": bool, "skipped_window": bool,
       "text": str, "reason": str, "findings": list[str]}`.

5. `install_ops_units(cfg: dict, *, target_root=None, command_runner=None) -> dict`
   - Reads `cfg["ops_platform"]["deploy"]`, renders and installs
     `kaneo-github-sync.service`, `kaneo-github-sync.timer`,
     `orchestrator-status-report.service`, `orchestrator-status-report.timer`,
     validates zero unresolved `__...__` tokens and zero inline secret assignments,
     and idempotently runs `systemctl daemon-reload` and `systemctl enable --now`
     for both timers via `command_runner` only when unit files change.
   - Returns:
     `{"ok": bool, "status": "green"|"red", "changed": bool,
       "installed_units": list[str], "unit_paths": dict[str, str],
       "reason": str, "findings": list[str]}`.

Locked: never edit, skip, xfail or weaken this file.
"""
from __future__ import annotations

import copy
import datetime as dt
import importlib
import inspect
import json
import re
from pathlib import Path

from orchestrator import config as C

_CANDIDATE = Path(__file__).resolve().parents[2] / "config/orchestrator.yaml"
CONFIG_FILE = _CANDIDATE if _CANDIDATE.exists() else C.DEFAULT_FILE
TSI = dt.timezone(dt.timedelta(hours=3), name="TSİ")
SYNC_MARKER = "<!-- kaneo-github-sync:created -->"


def _ops():
    return importlib.import_module("orchestrator.ops_platform")


class _Clock:
    def __init__(self, jitter_val: float = 0.25):
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.jitter_val = jitter_val

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        s = float(seconds)
        self.sleeps.append(s)
        self.now += s

    def jitter(self) -> float:
        return self.jitter_val


def _cfg(tmp_path: Path, overrides: dict | None = None) -> dict:
    cfg = C.load(path=CONFIG_FILE, env={})
    secrets_dir = tmp_path / "ext_secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    kaneo_env = secrets_dir / "kaneo.env"
    gh_env = secrets_dir / "github.env"
    tg_env = secrets_dir / "telegram.env"
    kaneo_env.write_text("KANEO_API_KEY=synthetic-kaneo-key-0001\n", encoding="utf-8")
    gh_env.write_text("GITHUB_PROJECTS_TOKEN=synthetic-gh-token-0002\n", encoding="utf-8")
    tg_env.write_text(
        "TELEGRAM_BOT_TOKEN=9999999:AAFakeSyntheticBotTokenForTests0123456789\n"
        "TELEGRAM_ALLOWED_CHAT_ID=100200300\n",
        encoding="utf-8",
    )
    ops_cfg = {
        "masking": {
            "owner_aliases": ["SyntheticFounder"],
            "names": ["SyntheticSurname"],
            "locations": ["SyntheticHarborCity"],
            "hosts": ["synthetic-vm-node"],
        },
        "sync": {
            "direction": "kaneo-to-github-only",
            "github_owner": "EXAMPLE-ORG",
            "kaneo_api_url": "http://kaneo.invalid/api",
            "kaneo_secret_file": str(kaneo_env),
            "github_secret_file": str(gh_env),
            "kaneo_id_field": "Kaneo ID",
            "sync_marker": SYNC_MARKER,
            "min_interval_s": 1.0,
            "timeout_s": 30.0,
            "max_attempts": 5,
            "retry_after_cap_s": 900.0,
            "breaker_threshold": 5,
            "breaker_cooldown_s": 60.0,
            "status_map": {
                "to-do": "Todo",
                "planned": "Todo",
                "in-progress": "In Progress",
                "in-review": "In Progress",
                "blocked": "In Progress",
                "done": "Done",
            },
            "skip_statuses": ["archived"],
            "ensure_public_boards": False,
            "boards": [
                {
                    "project_number": 10,
                    "board_title": "SYN Sample Delivery",
                    "kaneo_workspace": "sample-ws",
                    "kaneo_project": "SYN",
                    "kaneo_project_id": "proj-syn-01",
                    "issue_repo": "sample-service",
                }
            ],
        },
        "status_report": {
            "state_dir": str(tmp_path / "state"),
            "runtime_var_dir": str(tmp_path / "runtime_var"),
            "kaneo_api_url": "http://kaneo.invalid/api",
            "kaneo_secret_file": str(kaneo_env),
            "telegram_secret_file": str(tg_env),
            "plt_project_id": "proj-plt-01",
            "system_units": ["chief-orch-worker@plt", "chief-orch-web"],
            "user_units": ["mcp-gateway"],
            "containers": ["orch-temporal", "orch-kaneo"],
            "active_hours_tsi": [7, 23],
            "window_minutes": 15,
            "max_len": 1200,
            "min_interval_s": 1.0,
            "timeout_s": 20.0,
        },
        "deploy": {
            "service_user": "opsrunner",
            "service_uid": 1042,
            "install_dir": str(tmp_path / "deployed_ops"),
            "state_dir": str(tmp_path / "deployed_state"),
            "systemd_unit_dir": str(tmp_path / "systemd_units"),
            "sync_env_file": str(gh_env),
            "telegram_env_file": str(tg_env),
            "sync_on_calendar": "*-*-* 07..23:00/30:00",
            "report_on_calendar": "*-*-* 07..23:00/15:00",
        },
    }
    if overrides:
        _deep_update(ops_cfg, overrides)
    cfg["ops_platform"] = ops_cfg
    return cfg


def _deep_update(dst: dict, src: dict) -> dict:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_update(dst[k], v)
        else:
            dst[k] = copy.deepcopy(v)
    return dst


def _kaneo_page(tasks: list[dict], page: int = 1, total_pages: int = 1) -> dict:
    return {
        "data": {"columns": [{"slug": "to-do", "tasks": tasks}], "plannedTasks": [], "archivedTasks": []},
        "pagination": {"page": page, "totalPages": total_pages},
    }


class _StatefulGitHub:
    """In-memory GitHub Projects v2 fake recording queries, mutations, and timeouts."""

    def __init__(self, items: list[dict]):
        self.calls: list[tuple[str, dict]] = []
        self.timeouts: list[float] = []
        self.mutations: list[tuple[str, dict]] = []
        self.made_public: list[str] = []
        self.boards: dict[int, dict] = {
            10: {
                "id": "PVT_10",
                "number": 10,
                "title": "SYN Sample Delivery",
                "closed": False,
                "public": True,
                "fields": [
                    {
                        "__typename": "ProjectV2SingleSelectField",
                        "id": "FLD_STATUS",
                        "name": "Status",
                        "dataType": "SINGLE_SELECT",
                        "options": [
                            {"id": "OPT_TODO", "name": "Todo"},
                            {"id": "OPT_IP", "name": "In Progress"},
                            {"id": "OPT_DONE", "name": "Done"},
                        ],
                    },
                    {
                        "__typename": "ProjectV2Field",
                        "id": "FLD_KID",
                        "name": "Kaneo ID",
                        "dataType": "TEXT",
                    },
                ],
                "items": copy.deepcopy(items),
            }
        }
        self._next_board = 11
        self._next_draft = 100

    def __call__(self, query: str, variables: dict, headers: dict, timeout: float):
        assert "deleteProjectV2" not in query, "deleting GitHub boards or items is forbidden"
        self.calls.append((query, dict(variables or {})))
        self.timeouts.append(timeout)
        q_compact = query.replace(" ", "")
        if "mutation" in query:
            self.mutations.append((query, dict(variables or {})))
            if "createProjectV2(" in q_compact:
                num = self._next_board
                self._next_board += 1
                bid = f"PVT_{num}"
                title = variables.get("t") or variables.get("title") or f"Board {num}"
                self.boards[num] = {
                    "id": bid,
                    "number": num,
                    "title": title,
                    "closed": False,
                    "public": False,
                    "fields": copy.deepcopy(self.boards[10]["fields"]),
                    "items": [],
                }
                return 200, {}, {"data": {"createProjectV2": {"projectV2": {"id": bid, "number": num, "title": title}}}}
            if "updateProjectV2(" in q_compact:
                assert "public:false" not in q_compact, "boards must never be set private"
                pid = variables.get("p") or variables.get("projectId")
                self.made_public.append(pid)
                for b in self.boards.values():
                    if b["id"] == pid:
                        b["public"] = True
                return 200, {}, {"data": {"updateProjectV2": {"projectV2": {"id": pid, "public": True}}}}
            if "addProjectV2DraftIssue" in query:
                self._next_draft += 1
                iid = f"ITEM_D{self._next_draft}"
                cid = f"DI_{self._next_draft}"
                pid = variables.get("p") or variables.get("projectId")
                title = variables.get("t") if "t" in variables else variables.get("title", "")
                body = variables.get("b") if "b" in variables else variables.get("body", "")
                board = next(b for b in self.boards.values() if b["id"] == pid)
                board["items"].append({
                    "id": iid,
                    "type": "DRAFT_ISSUE",
                    "isArchived": False,
                    "content": {"__typename": "DraftIssue", "id": cid, "title": title, "body": body},
                    "fieldValues": {"nodes": []},
                })
                return 200, {}, {"data": {"addProjectV2DraftIssue": {"projectItem": {"id": iid}}}}
            if "updateProjectV2ItemFieldValue" in query:
                pid = variables.get("p") or variables.get("projectId")
                iid = variables.get("i") or variables.get("itemId")
                fid = variables.get("f") or variables.get("fieldId")
                board = next(b for b in self.boards.values() if b["id"] == pid)
                item = next(it for it in board["items"] if it["id"] == iid)
                field = next(f for f in board["fields"] if f["id"] == fid)
                nodes = [n for n in item["fieldValues"]["nodes"] if (n.get("field") or {}).get("name") != field["name"]]
                val_obj = variables.get("value") if isinstance(variables.get("value"), dict) else {}
                if any(k in variables for k in ("o", "optionId", "singleSelectOptionId")) or "singleSelectOptionId" in val_obj:
                    oid = (
                        variables.get("o")
                        or variables.get("optionId")
                        or variables.get("singleSelectOptionId")
                        or val_obj.get("singleSelectOptionId")
                    )
                    opt_name = next(o["name"] for o in field["options"] if o["id"] == oid)
                    nodes.append({
                        "__typename": "ProjectV2ItemFieldSingleSelectValue",
                        "name": opt_name,
                        "field": {"name": field["name"]},
                    })
                else:
                    txt = (
                        variables["t"]
                        if "t" in variables
                        else (variables["text"] if "text" in variables else val_obj.get("text", ""))
                    )
                    nodes.append({
                        "__typename": "ProjectV2ItemFieldTextValue",
                        "text": txt,
                        "field": {"name": field["name"]},
                    })
                item["fieldValues"]["nodes"] = nodes
                return 200, {}, {"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": iid}}}}
            if "archiveProjectV2Item" in query:
                pid = variables.get("p") or variables.get("projectId")
                iid = variables.get("i") or variables.get("itemId")
                board = next(b for b in self.boards.values() if b["id"] == pid)
                item = next(it for it in board["items"] if it["id"] == iid)
                item["isArchived"] = True
                return 200, {}, {"data": {"archiveProjectV2Item": {"item": {"id": iid}}}}
            if "updateProjectV2DraftIssue" in query:
                did = variables.get("d") or variables.get("draftIssueId")
                for b in self.boards.values():
                    for it in b["items"]:
                        if (it.get("content") or {}).get("id") == did:
                            it["content"]["title"] = variables.get("t") or variables.get("title")
                return 200, {}, {"data": {"updateProjectV2DraftIssue": {"draftIssue": {"id": did}}}}
        if "projectsV2(" in q_compact:
            nodes = [
                {"id": b["id"], "number": b["number"], "title": b["title"], "closed": b["closed"], "public": b["public"]}
                for b in sorted(self.boards.values(), key=lambda x: x["number"])
            ]
            return 200, {}, {"data": {"viewer": {"id": "ORG_1", "projectsV2": {"nodes": nodes}}}}
        num = int(variables.get("n") or variables.get("number") or variables.get("project_number"))
        b = self.boards[num]
        return 200, {}, {
            "data": {
                "viewer": {
                    "projectV2": {
                        "id": b["id"],
                        "number": b["number"],
                        "title": b["title"],
                        "fields": {"nodes": b["fields"]},
                        "items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": b["items"]},
                    }
                }
            }
        }


def _board_items_seed() -> list[dict]:
    return [
        {
            "id": "ITEM_I4",
            "type": "ISSUE",
            "isArchived": False,
            "content": {
                "__typename": "Issue",
                "number": 4,
                "title": "Existing bound issue",
                "state": "OPEN",
                "body": "",
                "repository": {"name": "sample-service"},
            },
            "fieldValues": {"nodes": [{"__typename": "ProjectV2ItemFieldSingleSelectValue", "name": "Todo", "field": {"name": "Status"}}]},
        },
        {
            "id": "ITEM_DSYN3",
            "type": "DRAFT_ISSUE",
            "isArchived": False,
            "content": {
                "__typename": "DraftIssue",
                "id": "DI_3",
                "title": "[SYN-3] Old sync draft",
                "body": f"Kaneo card: SYN-3\n\n{SYNC_MARKER}",
            },
            "fieldValues": {
                "nodes": [
                    {"__typename": "ProjectV2ItemFieldSingleSelectValue", "name": "Todo", "field": {"name": "Status"}},
                    {"__typename": "ProjectV2ItemFieldTextValue", "text": "SYN-3", "field": {"name": "Kaneo ID"}},
                ]
            },
        },
        {
            "id": "ITEM_FOREIGN",
            "type": "DRAFT_ISSUE",
            "isArchived": False,
            "content": {"__typename": "DraftIssue", "id": "DI_99", "title": "Manual note", "body": "created manually by operator"},
            "fieldValues": {"nodes": []},
        },
    ]


# 1. Happy path: dry-run makes zero writes; apply updates, adds masked draft, archives sync-owned draft, creates public board, and is idempotent
def test_locked_one_way_sync_dry_run_and_apply_are_idempotent_and_masked(tmp_path):
    ops = _ops()
    ops.reset_ops_http_state()
    cfg = _cfg(tmp_path, {"sync": {"ensure_public_boards": True}})
    clock = _Clock()
    kaneo_methods: list[str] = []

    tasks = [
        {
            "id": "t1",
            "number": 1,
            "title": "Close https://github.com/EXAMPLE-ORG/sample-service/issues/4 in SyntheticHarborCity",
            "description": "See EXAMPLE-ORG/sample-service/issues/4",
            "status": "done",
            "priority": "high",
        },
        {
            "id": "t2",
            "number": 2,
            "title": "Rollout on synthetic-vm-node for SyntheticFounder",
            "description": f"path {tmp_path / 'secret.conf'}",
            "status": "in-review",
            "priority": "medium",
        },
        {"id": "t3", "number": 3, "title": "Retired item", "description": "", "status": "archived", "priority": "low"},
    ]

    def kaneo_tx(method: str, url: str, headers: dict, timeout: float):
        kaneo_methods.append(method)
        assert method == "GET", f"Kaneo is read-only source of truth; got {method}"
        if "/workspace" in url:
            return 200, {}, [{"id": "ws1", "slug": "sample-ws", "name": "Sample WS"}]
        if "/project" in url:
            return 200, {}, [
                {"id": "proj-syn-01", "slug": "SYN", "name": "SYN Sample"},
                {"id": "proj-new-02", "slug": "NEWP", "name": "New SyntheticFounder Squad"},
            ]
        if "proj-new-02" in url:
            return 200, {}, _kaneo_page([])
        return 200, {}, _kaneo_page(tasks)

    gh = _StatefulGitHub(_board_items_seed())
    report_dry = tmp_path / "dry-report.json"
    dry = ops.run_kaneo_github_sync(
        cfg, apply=False, kaneo_transport=kaneo_tx, github_transport=gh, clock=clock, report_path=report_dry
    )
    assert dry["ok"] is True and dry["status"] == "green" and dry["mode"] == "dry-run"
    assert gh.mutations == [], "dry-run must execute zero GraphQL mutations"
    b0 = next(b for b in dry["boards"] if b["project_number"] == 10)
    assert b0["planned"] == {"add": 1, "update": 1, "archive": 1}
    assert any("Manual note" in g["item"] for g in b0["gaps"]["board_items_without_card"])
    raw_report = report_dry.read_text(encoding="utf-8")
    for forbidden in ("SyntheticHarborCity", "SyntheticFounder", "synthetic-vm-node", "synthetic-kaneo-key"):
        assert forbidden not in raw_report

    applied = ops.run_kaneo_github_sync(
        cfg, apply=True, kaneo_transport=kaneo_tx, github_transport=gh, clock=_Clock()
    )
    assert applied["ok"] is True and applied["status"] == "green" and applied["mode"] == "apply"
    assert gh.made_public, "newly ensured GitHub Project board must be set public:true"
    items_10 = gh.boards[10]["items"]
    foreign = next(it for it in items_10 if it["id"] == "ITEM_FOREIGN")
    assert foreign["isArchived"] is False, "foreign manual items must never be archived"
    archived_sync = next(it for it in items_10 if it["id"] == "ITEM_DSYN3")
    assert archived_sync["isArchived"] is True
    added_draft = next(it for it in items_10 if it["id"].startswith("ITEM_D1"))
    assert added_draft["content"]["title"] == "[SYN-2] Rollout on [host] for owner"

    muts_before_rerun = len(gh.mutations)
    rerun = ops.run_kaneo_github_sync(
        cfg, apply=True, kaneo_transport=kaneo_tx, github_transport=gh, clock=_Clock()
    )
    assert rerun["ok"] is True
    b_rerun = next(b for b in rerun["boards"] if b["project_number"] == 10)
    assert b_rerun["planned"] == {"add": 0, "update": 0, "archive": 0}
    assert len(gh.mutations) == muts_before_rerun, "second apply when in sync must perform zero mutations"
    assert set(kaneo_methods) == {"GET"}


# 2. Kaneo 429 mitigation: <= 1 req/s throttle default, Retry-After honoured, jittered backoff, explicit timeouts
def test_locked_kaneo_throttle_one_req_per_sec_retry_after_and_explicit_timeouts(tmp_path):
    ops = _ops()
    ops.reset_ops_http_state()
    cfg = _cfg(tmp_path)

    def _run_with_jitter(jval: float):
        ops.reset_ops_http_state()
        clock = _Clock(jitter_val=jval)
        stamps: list[float] = []
        timeouts: list[float] = []
        state = {"p1": 0, "p2": 0}

        def kaneo_tx(method: str, url: str, headers: dict, timeout: float):
            stamps.append(clock.monotonic())
            timeouts.append(timeout)
            clock.now += 0.05
            if "page=1" in url:
                state["p1"] += 1
                if state["p1"] == 1:
                    return 429, {"Retry-After": "11"}, {}
                return 200, {}, _kaneo_page([{"id": "t1", "number": 1, "title": "A", "status": "to-do"}], page=1, total_pages=3)
            if "page=2" in url:
                state["p2"] += 1
                if state["p2"] == 1:
                    return 429, {}, {}
                return 200, {}, _kaneo_page([{"id": "t2", "number": 2, "title": "B", "status": "to-do"}], page=2, total_pages=3)
            return 200, {}, _kaneo_page([{"id": "t3", "number": 3, "title": "C", "status": "to-do"}], page=3, total_pages=3)

        gh = _StatefulGitHub([])
        res = ops.run_kaneo_github_sync(cfg, apply=False, kaneo_transport=kaneo_tx, github_transport=gh, clock=clock)
        return res, clock, stamps, timeouts + gh.timeouts

    res_a, clock_a, stamps_a, timeouts_a = _run_with_jitter(0.1)
    res_b, clock_b, _, _ = _run_with_jitter(0.85)
    assert res_a["ok"] is True and res_b["ok"] is True
    assert all(isinstance(t, (int, float)) and 0 < t <= 60 for t in timeouts_a), f"bad timeouts: {timeouts_a}"
    assert any(s >= 11.0 for s in clock_a.sleeps), f"Retry-After 11s ignored: {clock_a.sleeps}"
    gaps = [b - a for a, b in zip(stamps_a, stamps_a[1:])]
    assert len(gaps) >= 3 and all(g >= 1.0 - 1e-9 for g in gaps), f"Kaneo throttle exceeded 1 req/s: gaps={gaps}"
    assert tuple(round(x, 4) for x in clock_a.sleeps) != tuple(round(x, 4) for x in clock_b.sleeps), "429 backoff lacks jitter"


# 3. Circuit breaker: persistent 429 opens breaker (fail-fast, zero upstream calls) and half-opens after cooldown
def test_locked_circuit_breaker_opens_on_persistent_429_and_half_opens_after_cooldown(tmp_path):
    ops = _ops()
    ops.reset_ops_http_state()
    cfg = _cfg(tmp_path, {"sync": {"max_attempts": 3, "breaker_threshold": 3, "breaker_cooldown_s": 60.0}})
    clock = _Clock()
    calls = {"n": 0, "healthy": False}

    def kaneo_tx(method: str, url: str, headers: dict, timeout: float):
        calls["n"] += 1
        if not calls["healthy"]:
            return 429, {}, {}
        return 200, {}, _kaneo_page([{"id": "t1", "number": 1, "title": "Recovered", "status": "to-do"}])

    gh = _StatefulGitHub([])
    first = ops.run_kaneo_github_sync(cfg, apply=False, kaneo_transport=kaneo_tx, github_transport=gh, clock=clock)
    assert first["ok"] is False and first["status"] == "red"
    assert 1 <= calls["n"] <= 6, f"retries not bounded: {calls['n']}"
    assert any("[BLOCKER][RULE-CONC-02]" in f for f in first["findings"]), first["findings"]

    before_open_call = calls["n"]
    fast_fail = ops.run_kaneo_github_sync(cfg, apply=False, kaneo_transport=kaneo_tx, github_transport=gh, clock=clock)
    assert fast_fail["ok"] is False and fast_fail["status"] == "red"
    assert fast_fail["reason"] == "circuit_open"
    assert calls["n"] == before_open_call, "open circuit breaker must fail fast with zero Kaneo HTTP calls"

    clock.now += 65.0
    calls["healthy"] = True
    probed = ops.run_kaneo_github_sync(cfg, apply=False, kaneo_transport=kaneo_tx, github_transport=gh, clock=clock)
    assert probed["ok"] is True and probed["status"] == "green"
    assert calls["n"] > before_open_call


# 4. Red conditions: missing secret file, unresolved placeholder token, or non-one-way direction fails closed
def test_locked_red_missing_or_placeholder_external_config_fails_closed(tmp_path):
    ops = _ops()
    ops.reset_ops_http_state()
    called = {"n": 0}

    def _never(*a, **kw):
        called["n"] += 1
        raise AssertionError("transport must not be called when external config is invalid")

    bad_secret = _cfg(tmp_path, {"sync": {"kaneo_secret_file": str(tmp_path / "missing.env")}})
    r1 = ops.run_kaneo_github_sync(bad_secret, apply=False, kaneo_transport=_never, github_transport=_never, clock=_Clock())
    assert r1["ok"] is False and r1["status"] == "red" and r1["reason"] == "invalid_external_config"
    assert any("[BLOCKER][RULE-SEC-01]" in f for f in r1["findings"]), r1["findings"]

    bad_placeholder = _cfg(tmp_path, {"sync": {"github_owner": "__EXTERNAL_REQUIRED__"}})
    r2 = ops.run_kaneo_github_sync(bad_placeholder, apply=False, kaneo_transport=_never, github_transport=_never, clock=_Clock())
    assert r2["ok"] is False and r2["status"] == "red" and r2["reason"] == "invalid_external_config"

    bad_dir = _cfg(tmp_path, {"sync": {"direction": "bidirectional"}})
    r3 = ops.run_kaneo_github_sync(bad_dir, apply=False, kaneo_transport=_never, github_transport=_never, clock=_Clock())
    assert r3["ok"] is False and r3["status"] == "red" and r3["reason"] in ("invalid_external_config", "forbidden_operation")
    assert called["n"] == 0


# 5. Bypass attempts: forged sync marker on manual draft is never archived; delete/writeback config flags rejected
def test_locked_bypass_forged_marker_delete_flag_and_writeback_rejected(tmp_path):
    ops = _ops()
    ops.reset_ops_http_state()
    cfg = _cfg(tmp_path)
    forged_items = [
        {
            "id": "ITEM_FORGED",
            "type": "DRAFT_ISSUE",
            "isArchived": False,
            "content": {
                "__typename": "DraftIssue",
                "id": "DI_FORGED",
                "title": "[SYN-99] Lookalike draft",
                "body": "Kaneo card: SYN-99\n<!-- kaneo-github-sync:forged -->",
            },
            "fieldValues": {"nodes": [{"__typename": "ProjectV2ItemFieldTextValue", "text": "SYN-99", "field": {"name": "Kaneo ID"}}]},
        }
    ]
    gh = _StatefulGitHub(forged_items)
    res = ops.run_kaneo_github_sync(
        cfg,
        apply=True,
        kaneo_transport=lambda m, u, h, t: (200, {}, _kaneo_page([])),
        github_transport=gh,
        clock=_Clock(),
    )
    assert res["ok"] is True
    assert gh.boards[10]["items"][0]["isArchived"] is False, "draft with forged marker must not be archived"

    for bypass in ({"allow_delete": True}, {"write_back_kaneo": True}):
        bad = _cfg(tmp_path, {"sync": bypass})
        rb = ops.run_kaneo_github_sync(
            bad,
            apply=True,
            kaneo_transport=lambda *a: (_ for _ in ()).throw(AssertionError("must reject before transport")),
            github_transport=lambda *a: (_ for _ in ()).throw(AssertionError("must reject before transport")),
            clock=_Clock(),
        )
        assert rb["ok"] is False and rb["status"] == "red" and rb["reason"] == "forbidden_operation"


# 6. Status report: deterministic sections, window & dry-run gating, <= 1 req/s Kaneo throttle, and token redaction on error
def test_locked_status_report_deterministic_window_redaction_and_error_safety(tmp_path):
    ops = _ops()
    ops.reset_ops_http_state()
    cfg = _cfg(tmp_path)
    clock = _Clock()
    kaneo_stamps: list[float] = []
    tg_calls: list[tuple[str, dict, float]] = []

    def cmd_runner(argv: list[str], timeout: float):
        assert isinstance(argv, list) and 0 < timeout <= 60
        joined = " ".join(argv)
        if "is-active" in joined:
            return 0, "active\n", ""
        if "docker" in argv and "inspect" in argv:
            return 0, "running\n", ""
        if "journalctl" in argv and "-o" in argv and "json" in argv:
            row = json.dumps({
                "PRIORITY": "3",
                "_SYSTEMD_UNIT": "chief-orch-worker@plt.service",
                "MESSAGE": "ERROR token=ghp_LeakedJournalToken123456789012345 on synthetic-vm-node in SyntheticHarborCity for SyntheticFounder",
            })
            return 0, row + "\n", ""
        return 0, "", ""

    def kaneo_tx(method: str, url: str, headers: dict, timeout: float):
        kaneo_stamps.append(clock.monotonic())
        clock.now += 0.02
        if "page=1" in url:
            return 200, {}, _kaneo_page([{"id": "k1", "number": 1, "status": "to-do"}], page=1, total_pages=2)
        return 200, {}, _kaneo_page([{"id": "k2", "number": 2, "status": "in-progress"}], page=2, total_pages=2)

    def tg_ok(url: str, fields: dict, timeout: float):
        tg_calls.append((url, dict(fields), timeout))
        return 200, {"ok": True, "result": {"message_id": 77}}

    inside = dt.datetime(2026, 12, 25, 14, 30, tzinfo=TSI)
    r_ok = ops.build_and_send_status_report(
        cfg, now_tsi=inside, command_runner=cmd_runner, kaneo_transport=kaneo_tx, telegram_transport=tg_ok, clock=clock
    )
    assert r_ok["ok"] is True and r_ok["status"] == "green" and r_ok["sent"] is True
    assert len(tg_calls) == 1 and 0 < tg_calls[0][2] <= 60
    assert len(kaneo_stamps) == 2 and (kaneo_stamps[1] - kaneo_stamps[0]) >= 1.0 - 1e-9
    for secret_or_pii in ("ghp_LeakedJournalToken", "SyntheticHarborCity", "SyntheticFounder", "synthetic-vm-node", "AAFakeSyntheticBotToken"):
        assert secret_or_pii not in r_ok["text"]
    assert (Path(cfg["ops_platform"]["status_report"]["state_dir"]) / "state.json").exists()

    outside = dt.datetime(2026, 12, 25, 3, 15, tzinfo=TSI)
    r_night = ops.build_and_send_status_report(
        cfg, now_tsi=outside, command_runner=cmd_runner, kaneo_transport=kaneo_tx, telegram_transport=tg_ok, clock=_Clock()
    )
    assert r_night["ok"] is True and r_night["sent"] is False and r_night["skipped_window"] is True
    assert len(tg_calls) == 1

    r_dry = ops.build_and_send_status_report(
        cfg, dry_run=True, now_tsi=inside, command_runner=cmd_runner, kaneo_transport=kaneo_tx, telegram_transport=tg_ok, clock=_Clock()
    )
    assert r_dry["ok"] is True and r_dry["sent"] is False and len(tg_calls) == 1

    r_err = ops.build_and_send_status_report(
        cfg,
        now_tsi=inside,
        command_runner=cmd_runner,
        kaneo_transport=kaneo_tx,
        telegram_transport=lambda u, f, t: (401, {"ok": False, "description": f"unauthorized {u}"}),
        clock=_Clock(),
    )
    assert r_err["ok"] is False and r_err["status"] == "red" and r_err["reason"] == "telegram_send_failed"
    dumped = json.dumps(r_err)
    assert "AAFakeSyntheticBotToken" not in dumped, "bot token must never leak in error status or findings"


# 7. Reproducible systemd deployment: idempotent install of all 4 units and rejection of placeholders or inline secrets
def test_locked_deploy_units_reproducible_idempotent_and_reject_inline_secrets(tmp_path):
    ops = _ops()
    cfg = _cfg(tmp_path)
    sys_cmds: list[list[str]] = []

    def runner(argv: list[str], timeout: float):
        sys_cmds.append(list(argv))
        return 0, "", ""

    first = ops.install_ops_units(cfg, command_runner=runner)
    assert first["ok"] is True and first["status"] == "green" and first["changed"] is True
    expected = {
        "kaneo-github-sync.service",
        "kaneo-github-sync.timer",
        "orchestrator-status-report.service",
        "orchestrator-status-report.timer",
    }
    assert set(first["installed_units"]) == expected
    snapshots = {}
    for name in expected:
        p = Path(first["unit_paths"][name])
        assert p.exists()
        txt = p.read_text(encoding="utf-8")
        assert "__" not in txt
        snapshots[name] = txt
        if name.endswith(".service"):
            assert "User=opsrunner" in txt and "EnvironmentFile=" in txt
    assert any("daemon-reload" in c for c in sys_cmds)

    cmds_after_first = len(sys_cmds)
    second = ops.install_ops_units(cfg, command_runner=runner)
    assert second["ok"] is True and second["status"] == "green" and second["changed"] is False
    assert len(sys_cmds) == cmds_after_first, "idempotent re-install must not re-run systemctl when nothing changed"
    for name, before_txt in snapshots.items():
        assert Path(second["unit_paths"][name]).read_text(encoding="utf-8") == before_txt

    bad_inline = _cfg(tmp_path, {"deploy": {"sync_env_file": "GITHUB_PROJECTS_TOKEN=ghp_InlineSecret123456789012345"}})
    r_bad1 = ops.install_ops_units(bad_inline, command_runner=runner)
    assert r_bad1["ok"] is False and r_bad1["status"] == "red" and r_bad1["reason"] == "invalid_deploy_config"
    assert any("[BLOCKER][RULE-SEC-01]" in f for f in r_bad1["findings"]), r_bad1["findings"]

    bad_user = _cfg(tmp_path, {"deploy": {"service_user": "__UNSET_USER__"}})
    r_bad2 = ops.install_ops_units(bad_user, command_runner=runner)
    assert r_bad2["ok"] is False and r_bad2["status"] == "red" and r_bad2["reason"] == "invalid_deploy_config"


# 8. Config-driven anonymizer and single-loader / zero-hardcoded-location source hygiene
def test_locked_anonymizer_config_driven_and_module_hygiene(tmp_path):
    ops = _ops()
    cfg = _cfg(tmp_path)
    mcfg = cfg["ops_platform"]["masking"]

    sample = "SyntheticFounder SyntheticSurname met in SyntheticHarborCity on synthetic-vm-node key=ghp_AbCdEfGhIjKlMnOpQrStUvWxYz1234"
    masked = ops.anonymize_text(sample, mcfg)
    assert "owner" in masked and "[owner-name]" in masked and "[location]" in masked and "[host]" in masked
    assert "ghp_AbCdEf" not in masked
    assert ops.anonymize_text("Alias alignment on machine learning", mcfg) == "Alias alignment on machine learning"
    assert ops.anonymize_text("https://github.com/EXAMPLE-ORG/sample-service/issues/4", mcfg) == (
        "https://github.com/EXAMPLE-ORG/sample-service/issues/4"
    )

    empty_masked = ops.anonymize_text(
        sample, {"owner_aliases": [], "names": [], "locations": [], "hosts": []}
    )
    assert "SyntheticHarborCity" in empty_masked and "SyntheticFounder" in empty_masked
    assert "ghp_AbCdEf" not in empty_masked, "secret redaction must stay active even when custom masking lists are empty"

    pkg_file = Path(inspect.getfile(ops)).resolve()
    pkg_dir = pkg_file.parent if pkg_file.name == "__init__.py" else pkg_file.parent
    py_files = [pkg_file] if pkg_file.name != "__init__.py" else sorted(pkg_dir.rglob("*.py"))
    env_pat = re.compile(r"os\.environ\.get\(\s*[\"']|os\.environ\[\s*[\"']|os\.getenv\(\s*[\"']")
    tz_pat = re.compile(r"ZoneInfo\(\s*[\"'][A-Za-z]+/[A-Za-z_]+[\"']\s*\)")
    for pf in py_files:
        src = pf.read_text(encoding="utf-8")
        assert not env_pat.search(src), f"direct env read outside config.py in {pf.name}"
        assert not tz_pat.search(src), f"hardcoded Continent/City timezone literal in {pf.name}"
