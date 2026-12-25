"""One-way Kaneo -> GitHub Projects v2 sync for ops_platform."""
from __future__ import annotations

import json
import pathlib
import re
import time
from typing import Any, Callable

from .http_client import (
    CircuitOpenError,
    UpstreamUnavailableError,
    default_kaneo_transport,
    kaneo_get_resilient,
)
from .masking import anonymize_text

_PLACEHOLDER_RE = re.compile(r"__[A-Z0-9_]+__")


def _load_env_file(path: str) -> dict[str, str]:
    p = pathlib.Path(str(path or ""))
    if not p.is_file():
        return {}
    out: dict[str, str] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _fail(mode: str, reason: str, finding: str, reqs: dict[str, int] | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "status": "red",
        "mode": mode,
        "reason": reason,
        "findings": [finding],
        "boards": [],
        "ensured_boards": [],
        "requests": reqs or {"kaneo": 0, "github": 0},
    }


def _extract_kaneo_id(item: dict[str, Any], field_name: str) -> str:
    for fv in ((item.get("fieldValues") or {}).get("nodes") or []):
        fld = fv.get("field") or {}
        if fld.get("name") == field_name and fv.get("text"):
            return str(fv["text"]).strip()
    return ""


def _extract_status(item: dict[str, Any]) -> str:
    for fv in ((item.get("fieldValues") or {}).get("nodes") or []):
        fld = fv.get("field") or {}
        if fld.get("name") == "Status" and fv.get("name"):
            return str(fv["name"]).strip()
    return ""


def run_kaneo_github_sync(
    cfg: dict[str, Any],
    *,
    apply: bool = False,
    kaneo_transport: Callable[[str, str, dict[str, str], float], tuple[int, dict, Any]] | None = None,
    github_transport: Callable[[str, dict[str, Any], dict[str, str], float], tuple[int, dict, dict]] | None = None,
    clock: Any | None = None,
    report_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Run one-way Kaneo -> GitHub Projects v2 sync (dry-run by default)."""
    mode = "apply" if apply else "dry-run"
    ops = cfg.get("ops_platform") or {}
    sc = ops.get("sync") or {}
    masking_cfg = ops.get("masking") or {}

    if sc.get("direction") != "kaneo-to-github-only" or sc.get("allow_delete") or sc.get("write_back_kaneo"):
        return _fail(mode, "forbidden_operation", "[BLOCKER][RULE-SEC-01] sync:1 forbidden sync direction or delete/write-back flag")

    github_owner = str(sc.get("github_owner") or "").strip()
    kaneo_api_url = str(sc.get("kaneo_api_url") or "").strip().rstrip("/")
    kaneo_secret_file = str(sc.get("kaneo_secret_file") or "").strip()
    gh_secret_file = str(sc.get("github_secret_file") or "").strip()
    boards_cfg = list(sc.get("boards") or [])

    for val in (github_owner, kaneo_api_url, kaneo_secret_file, gh_secret_file):
        if not val or _PLACEHOLDER_RE.search(val):
            return _fail(mode, "invalid_external_config", "[BLOCKER][RULE-SEC-01] sync:1 missing or placeholder external config")

    kaneo_key = _load_env_file(kaneo_secret_file).get("KANEO_API_KEY", "")
    gh_token = _load_env_file(gh_secret_file).get("GITHUB_PROJECTS_TOKEN", "")
    if not kaneo_key or not gh_token or _PLACEHOLDER_RE.search(kaneo_key) or _PLACEHOLDER_RE.search(gh_token):
        return _fail(mode, "invalid_external_config", "[BLOCKER][RULE-SEC-01] sync:1 missing or placeholder secret file")

    kt = kaneo_transport if kaneo_transport is not None else default_kaneo_transport
    clk = clock if clock is not None else time
    timeout_s = max(1.0, min(60.0, float(sc.get("timeout_s") or 30.0)))
    min_interval = float(sc.get("min_interval_s") if sc.get("min_interval_s") is not None else 1.0)
    max_attempts = int(sc.get("max_attempts") or 5)
    ra_cap = float(sc.get("retry_after_cap_s") or 900.0)
    b_thr = int(sc.get("breaker_threshold") or 5)
    b_cool = float(sc.get("breaker_cooldown_s") or 60.0)
    status_map = dict(sc.get("status_map") or {})
    skip_statuses = {str(s).lower() for s in (sc.get("skip_statuses") or [])}
    kaneo_id_field = str(sc.get("kaneo_id_field") or "Kaneo ID")
    sync_marker = str(sc.get("sync_marker") or "<!-- kaneo-github-sync:created -->")

    reqs = {"kaneo": 0, "github": 0}
    get_cache: dict[str, Any] = {}
    k_headers = {"x-api-key": kaneo_key}
    gh_headers = {"Authorization": f"Bearer {gh_token}", "Content-Type": "application/json"}

    def gh_call(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if not apply and "mutation" in query:
            raise RuntimeError("mutation forbidden in dry-run")
        reqs["github"] += 1
        assert github_transport is not None
        code, _hdrs, data = github_transport(query, variables, gh_headers, timeout_s)
        if not (200 <= int(code) < 300):
            raise UpstreamUnavailableError(f"github HTTP {code}")
        return data or {}

    boards_out: list[dict[str, Any]] = []
    ensured_boards: list[dict[str, Any]] = []

    try:
        for bcfg in boards_cfg:
            pid = str(bcfg.get("kaneo_project_id") or "")
            proj_slug = str(bcfg.get("kaneo_project") or "")
            proj_num = bcfg.get("project_number")
            if not pid or _PLACEHOLDER_RE.search(pid):
                return _fail(mode, "invalid_external_config", "[BLOCKER][RULE-SEC-01] sync:1 invalid board kaneo_project_id", reqs)

            # 1. Fetch Kaneo tasks (paginated, cached per run)
            kaneo_tasks: list[dict[str, Any]] = []
            page = 1
            while page <= 50:
                url = f"{kaneo_api_url}/task/tasks/{pid}?page={page}&limit=100"
                doc, c_n = kaneo_get_resilient(
                    url,
                    k_headers,
                    transport=kt,
                    clock=clk,
                    timeout_s=timeout_s,
                    min_interval_s=min_interval,
                    max_attempts=max_attempts,
                    retry_after_cap_s=ra_cap,
                    breaker_threshold=b_thr,
                    breaker_cooldown_s=b_cool,
                    cache=get_cache,
                )
                reqs["kaneo"] += c_n
                d = doc.get("data", doc) if isinstance(doc, dict) else {}
                for col in d.get("columns") or []:
                    col_slug = str(col.get("slug") or "to-do").lower()
                    for t in col.get("tasks") or []:
                        st = str(t.get("status") or col_slug).lower()
                        if st in skip_statuses:
                            continue
                        t_copy = dict(t)
                        t_copy["_status"] = st
                        t_copy["_key"] = f"{proj_slug}-{t.get('number', t.get('id', ''))}"
                        kaneo_tasks.append(t_copy)
                pag = doc.get("pagination") if isinstance(doc, dict) else {}
                total_pages = int((pag or {}).get("totalPages") or 1)
                if page >= total_pages:
                    break
                page += 1

            # 2. Fetch GitHub board snapshot
            board_data: dict[str, Any] = {}
            if github_transport is not None and proj_num is not None:
                resp = gh_call(
                    "query($o:String!,$n:Int!){organization(login:$o){projectV2(number:$n){id number title public fields(first:20){nodes{... on ProjectV2SingleSelectField{id name options{id name}} ... on ProjectV2Field{id name}}} items(first:100){nodes{id type isArchived content{__typename ... on DraftIssue{id title body}} fieldValues(first:20){nodes{... on ProjectV2ItemFieldTextValue{text field{... on ProjectV2FieldCommon{name}}} ... on ProjectV2ItemFieldSingleSelectValue{name field{... on ProjectV2FieldCommon{name}}}}}}}}}}",
                    {"o": github_owner, "n": int(proj_num)},
                )
                data_root = resp.get("data") or {}
                board_data = (
                    (data_root.get("viewer") or {}).get("projectV2")
                    or (data_root.get("organization") or {}).get("projectV2")
                    or {}
                )

            board_id = str(board_data.get("id") or "")
            items = list(((board_data.get("items") or {}).get("nodes") or []))
            fields = list(((board_data.get("fields") or {}).get("nodes") or []))
            status_field = next((f for f in fields if f.get("name") == "Status"), {})
            kid_field = next((f for f in fields if f.get("name") == kaneo_id_field), {})
            opt_by_name = {o["name"]: o["id"] for o in (status_field.get("options") or [])}

            existing_by_kid: dict[str, dict[str, Any]] = {}
            existing_by_issue: dict[int, dict[str, Any]] = {}
            for it in items:
                kid = _extract_kaneo_id(it, kaneo_id_field)
                if kid:
                    existing_by_kid[kid] = it
                content = it.get("content") or {}
                if it.get("type") == "ISSUE" and content.get("number") is not None:
                    existing_by_issue[int(content["number"])] = it

            issue_repo = str(bcfg.get("issue_repo") or "")
            issue_ref_re = re.compile(rf"(?:{re.escape(issue_repo)}/)?issues/(\d+)") if issue_repo else re.compile(r"issues/(\d+)")

            kaneo_keys = {t["_key"] for t in kaneo_tasks}
            created = updated = archived = 0

            matched_ids: set[str] = set()
            for t in kaneo_tasks:
                key = t["_key"]
                raw_title = str(t.get("title") or "")
                raw_desc = str(t.get("description") or "")
                title = anonymize_text(f"[{key}] {raw_title}", masking_cfg) or key
                desc = anonymize_text(raw_desc, masking_cfg) or ""
                body = f"{desc}\n\n{sync_marker}".strip()
                target_status = status_map.get(t["_status"], "Todo")

                matched_item = existing_by_kid.get(key)
                if matched_item is None:
                    m_iss = issue_ref_re.search(f"{raw_title}\n{raw_desc}")
                    if m_iss and int(m_iss.group(1)) in existing_by_issue:
                        matched_item = existing_by_issue[int(m_iss.group(1))]

                if matched_item is not None:
                    matched_ids.add(str(matched_item.get("id") or ""))

                if matched_item is None:
                    created += 1
                    if apply and github_transport is not None and board_id:
                        add_r = gh_call(
                            "mutation($p:ID!,$t:String!,$b:String!){addProjectV2DraftIssue(input:{projectId:$p,title:$t,body:$b}){projectItem{id}}}",
                            {"p": board_id, "t": title, "b": body},
                        )
                        new_iid = (((add_r.get("data") or {}).get("addProjectV2DraftIssue") or {}).get("projectItem") or {}).get("id")
                        if new_iid and kid_field.get("id"):
                            gh_call(
                                "mutation($p:ID!,$i:ID!,$f:ID!,$t:String!){updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:{text:$t}}){projectV2Item{id}}}",
                                {"p": board_id, "i": new_iid, "f": kid_field["id"], "t": key},
                            )
                        if new_iid and status_field.get("id") and target_status in opt_by_name:
                            gh_call(
                                "mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:{singleSelectOptionId:$o}}){projectV2Item{id}}}",
                                {"p": board_id, "i": new_iid, "f": status_field["id"], "o": opt_by_name[target_status]},
                            )
                else:
                    it = matched_item
                    cur_status = _extract_status(it)
                    cur_kid = _extract_kaneo_id(it, kaneo_id_field)
                    if cur_status != target_status or cur_kid != key:
                        updated += 1
                        if apply and github_transport is not None and board_id:
                            if cur_kid != key and kid_field.get("id"):
                                gh_call(
                                    "mutation($p:ID!,$i:ID!,$f:ID!,$t:String!){updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:{text:$t}}){projectV2Item{id}}}",
                                    {"p": board_id, "i": it["id"], "f": kid_field["id"], "t": key},
                                )
                            if cur_status != target_status and status_field.get("id") and target_status in opt_by_name:
                                gh_call(
                                    "mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:{singleSelectOptionId:$o}}){projectV2Item{id}}}",
                                    {"p": board_id, "i": it["id"], "f": status_field["id"], "o": opt_by_name[target_status]},
                                )

            # Archive stale sync-created drafts only (never human drafts without marker, never issues, never delete)
            for kid, it in existing_by_kid.items():
                if kid in kaneo_keys or it.get("isArchived"):
                    continue
                if it.get("type") != "DRAFT_ISSUE":
                    continue
                body_txt = str((it.get("content") or {}).get("body") or "")
                if sync_marker not in body_txt:
                    continue
                archived += 1
                if apply and github_transport is not None and board_id:
                    gh_call(
                        "mutation($p:ID!,$i:ID!){archiveProjectV2Item(input:{projectId:$p,itemId:$i}){item{id}}}",
                        {"p": board_id, "i": it["id"]},
                    )

            orphan_items = [
                {"id": str(it.get("id") or ""), "item": str((it.get("content") or {}).get("title") or "")}
                for it in items
                if not it.get("isArchived")
                and str(it.get("id") or "") not in matched_ids
                and sync_marker not in str((it.get("content") or {}).get("body") or "")
            ]

            boards_out.append({
                "project_number": proj_num,
                "kaneo_project": proj_slug,
                "kaneo_count": len(kaneo_tasks),
                "planned": {"add": created, "update": updated, "archive": archived},
                "gaps": {"board_items_without_card": orphan_items},
                "created": created,
                "updated": updated,
                "archived": archived,
            })

        if sc.get("ensure_public_boards") and github_transport is not None:
            existing_gh_boards_resp = gh_call(
                "query{viewer{id projectsV2(first:50){nodes{id number title closed public}}}}",
                {},
            )
            existing_gh_titles = {
                str(b.get("title") or "").strip().lower()
                for b in (((existing_gh_boards_resp.get("data") or {}).get("viewer") or {}).get("projectsV2") or {}).get("nodes") or []
            }
            ws_doc, c_ws = kaneo_get_resilient(
                f"{kaneo_api_url}/workspace",
                k_headers,
                transport=kt,
                clock=clk,
                timeout_s=timeout_s,
                min_interval_s=min_interval,
                max_attempts=max_attempts,
                retry_after_cap_s=ra_cap,
                breaker_threshold=b_thr,
                breaker_cooldown_s=b_cool,
                cache=get_cache,
            )
            reqs["kaneo"] += c_ws
            ws_list = ws_doc if isinstance(ws_doc, list) else (ws_doc.get("data") or [])
            configured_pids = {str(b.get("kaneo_project_id") or "") for b in boards_cfg}
            for ws in ws_list:
                ws_id = ws.get("id") or ""
                p_doc, c_p = kaneo_get_resilient(
                    f"{kaneo_api_url}/project?workspaceId={ws_id}",
                    k_headers,
                    transport=kt,
                    clock=clk,
                    timeout_s=timeout_s,
                    min_interval_s=min_interval,
                    max_attempts=max_attempts,
                    retry_after_cap_s=ra_cap,
                    breaker_threshold=b_thr,
                    breaker_cooldown_s=b_cool,
                    cache=get_cache,
                )
                reqs["kaneo"] += c_p
                projs = p_doc if isinstance(p_doc, list) else (p_doc.get("data") or [])
                for prj in projs:
                    prj_id = str(prj.get("id") or "")
                    if not prj_id or prj_id in configured_pids:
                        continue
                    safe_title = anonymize_text(str(prj.get("name") or prj.get("slug") or prj_id), masking_cfg) or prj_id
                    if safe_title.strip().lower() in existing_gh_titles:
                        continue
                    if apply:
                        cr = gh_call(
                            "mutation($o:ID!,$t:String!){createProjectV2(input:{ownerId:$o,title:$t}){projectV2{id number title}}}",
                            {"o": github_owner, "t": safe_title},
                        )
                        pv = ((cr.get("data") or {}).get("createProjectV2") or {}).get("projectV2") or {}
                        if pv.get("id"):
                            gh_call(
                                "mutation($p:ID!){updateProjectV2(input:{projectId:$p,public:true}){projectV2{id public}}}",
                                {"p": pv["id"]},
                            )
                        ensured_boards.append({"kaneo_project_id": prj_id, "title": safe_title, "public": True, "project_number": pv.get("number")})
                    else:
                        ensured_boards.append({"kaneo_project_id": prj_id, "title": safe_title, "public": True, "planned": True})

    except CircuitOpenError:
        return _fail(mode, "circuit_open", "[BLOCKER][RULE-CONC-02] sync:1 kaneo circuit breaker open", reqs)
    except UpstreamUnavailableError as exc:
        return _fail(mode, "upstream_unavailable", f"[BLOCKER][RULE-CONC-02] sync:1 {exc}", reqs)

    result = {
        "ok": True,
        "status": "green",
        "mode": mode,
        "reason": "ok",
        "findings": [],
        "boards": boards_out,
        "ensured_boards": ensured_boards,
        "requests": reqs,
    }
    if report_path is not None:
        rp = pathlib.Path(str(report_path))
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    return result
