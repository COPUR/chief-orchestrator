"""Reconcile Kaneo cards with merged pull requests during the scheduled Gate B sweep."""
from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping

_LOG = logging.getLogger(__name__)
_CARD = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z]+)*-[0-9]+$")
_URL = re.compile(r"^https://github\.com/([^/\s]+/[^/\s]+)/pull/([1-9][0-9]*)/?$", re.I)


def _header(text: str, name: str) -> str:
    m = re.search(r"(?im)^" + name + r":[ \t]*(\S+)", text or "")
    return m.group(1).strip() if m else ""


def _read_order(path: Any) -> str:
    try:
        return pathlib.Path(os.path.expanduser(str(path))).read_text(encoding="utf-8", errors="replace") if path else ""
    except OSError:
        return ""


def collect_links(
    gate_b_records: Iterable[Mapping[str, Any]],
    dispatch_records: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return explicit card/PR links. Gate B usually records no card, so use the agent's structured result too."""
    links: dict[tuple[str, str, int], dict[str, Any]] = {}
    reverted: set[tuple[str, int]] = set()

    def add(card: Any, repo: Any, num: Any, task_id: str = "") -> None:
        c = str(card or "").strip().upper()
        r = str(repo or "").strip()
        try:
            n = int(num)
        except (TypeError, ValueError):
            return
        if _CARD.match(c) and r.count("/") == 1 and n > 0:
            key = (c, r.lower(), n)
            if key not in links or task_id:
                links[key] = {"card": c, "repo": r, "pr": n, "task_id": task_id}

    for rec in gate_b_records:
        if not isinstance(rec, Mapping):
            continue
        if rec.get("revert_pr"):
            try:
                reverted.add((str(rec.get("repo") or "").lower(), int(rec.get("pr_number") or 0)))
            except (TypeError, ValueError):
                pass
            continue
        if rec.get("status") == "merged":
            add(rec.get("card_key"), rec.get("repo"), rec.get("pr_number"))

    latest: dict[str, Mapping[str, Any]] = {}
    for d in dispatch_records:
        if not isinstance(d, Mapping) or d.get("idempotent_replay"):
            continue
        c = str(d.get("card_key") or "").strip().upper()
        if not c:
            continue
        if str(d.get("status") or "") == "skipped_duplicate":
            continue
        prev = latest.get(c)
        if prev is None or str(d.get("timestamp_tsi") or "") >= str(prev.get("timestamp_tsi") or ""):
            latest[c] = d

    for c, d in latest.items():
        if str(d.get("status") or "").lower() not in ("ok", "done", "completed"):
            continue
        result = d.get("result")
        s = result.get("structured_output") if isinstance(result, Mapping) else None
        if not isinstance(s, Mapping) or s.get("status") != "done":
            continue
        if str(s.get("card") or "").strip().upper() != c:
            continue
        m = _URL.match(str(s.get("pr_url") or "").strip())
        if not m:
            continue
        order = _read_order(d.get("order"))
        order_repo = _header(order, "Repository")
        if order_repo and order_repo.lower() != m.group(1).lower():
            continue
        order_card = _header(order, "Card")
        if order_card and order_card.upper() != c:
            continue
        add(c, m.group(1), int(m.group(2)), _header(order, "TaskId"))

    return [v for (c, r, n), v in links.items() if (r, n) not in reverted]


def _project(card: str) -> str:
    return card.rsplit("-", 1)[0].upper()


def sync_merged_cards(
    links: Iterable[Mapping[str, Any]],
    *,
    client: Any,
    merged_prs: Callable[[str], set[int]],
    state_path: pathlib.Path,
    max_updates: int = 50,
    time_budget_s: float | None = None,
) -> dict[str, Any]:
    """Mark linked cards done once GitHub confirms the merge. Errors leave the link pending for the next sweep."""
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
    except (OSError, ValueError):
        raw = {}
    done: dict[str, str] = dict(raw) if isinstance(raw, dict) else {}
    out: dict[str, Any] = {"moved": [], "errors": []}
    project_cards: dict[str, dict[str, dict[str, Any]] | None] = {}
    repo_merged: dict[str, set[int] | None] = {}
    changed = False
    updates = 0
    started = time.monotonic()

    def cards_for(project: str) -> dict[str, dict[str, Any]] | None:
        if project not in project_cards:
            try:
                rows = client.list_tasks(project, ["planned", "to-do", "backlog", "in-progress", "in-review",
                                                   "decision-needed", "blocked", "done"])
                project_cards[project] = {f"{project}-{t['number']}": t for t in rows if t.get("number") is not None}
            except Exception as exc:  # noqa: BLE001
                project_cards[project] = None
                out["errors"].append(f"{project}: {type(exc).__name__}: {str(exc)[:200]}")
        return project_cards[project]

    try:
        for link in links:
            card, repo, num = str(link["card"]), str(link["repo"]), int(link["pr"])
            key = f"{card}|{repo.lower()}#{num}"
            if key in done:
                continue
            if time_budget_s is not None and time.monotonic() - started >= time_budget_s:
                break
            project = _project(card)
            try:
                client.project_id(project)
            except Exception:  # project not configured for orchestrator writes
                continue
            rk = repo.lower()
            if rk not in repo_merged:
                try:
                    repo_merged[rk] = merged_prs(repo)
                except Exception as exc:  # noqa: BLE001
                    repo_merged[rk] = None
                    out["errors"].append(f"{repo}: {type(exc).__name__}: {str(exc)[:200]}")
            merged = repo_merged[rk]
            if merged is None or num not in merged:
                continue
            cards = cards_for(project)
            if cards is None:
                continue
            task = cards.get(card)
            if task is None:
                continue  # archived or unknown: never guess
            tid = str(task.get("id") or "")
            if link.get("task_id") and str(link["task_id"]) != tid:
                continue
            try:
                actual, live = client._card_project(tid)
                if actual.upper() != card:
                    continue
                status = str(live.get("status") or "")
                if status in ("done", "archived"):
                    done[key] = status
                    changed = True
                    continue
                if status == "decision-needed":
                    continue  # leave owner decisions untouched
                title = str(live.get("title") or "")
                if link.get("merged_at") and live.get("createdAt"):
                    if _before(link["merged_at"], live["createdAt"]):
                        continue  # card was recreated after this PR merged
                if re.search(r"\bEPIC\b", title, re.I):
                    continue  # one merged PR does not complete an epic
                if updates >= max_updates:
                    break
                updates += 1
                url = f"https://github.com/{repo}/pull/{num}"
                res = client.set_status(tid, "done", card=card)
                if res.get("result") != "moved":
                    out["errors"].append(f"{card}: status change failed")
                    continue
                task["status"] = "done"
                out["moved"].append({"card": card, "pr_url": url})
                done[key] = "done"
                changed = True
                try:
                    client.comment(tid, f"Marked done: pull request #{num} was merged. {url}", card=card)
                except Exception:  # status is already correct; don't retry the transition
                    _LOG.warning("Kaneo comment failed after marking %s done", card)
            except Exception as exc:  # noqa: BLE001
                out["errors"].append(f"{card}: {type(exc).__name__}: {str(exc)[:200]}")
    finally:
        if changed:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(state_path.parent), prefix=".kaneo-merge-sync-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(done, fh, sort_keys=True)
                os.replace(tmp, state_path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
    return out


def _before(a: Any, b: Any) -> bool:
    from datetime import datetime
    try:
        x = datetime.fromisoformat(str(a).replace("Z", "+00:00"))
        y = datetime.fromisoformat(str(b).replace("Z", "+00:00"))
        return x < y
    except (TypeError, ValueError):
        return False


def add_inferred_links(
    links: list[dict[str, Any]],
    gate_b_records: Iterable[Mapping[str, Any]],
    dispatch_records: Iterable[Mapping[str, Any]],
    merged_by_repo: Mapping[str, list[Mapping[str, Any]]],
    projects: Iterable[str],
) -> list[dict[str, Any]]:
    """For Gate B merges without a recorded card, use an unambiguous card in the PR branch or title."""
    from .debt_scope import infer_card

    out = list(links)
    linked_prs = {(str(l["repo"]).lower(), int(l["pr"])) for l in out}
    linked_cards = {str(l["card"]).upper() for l in out}
    latest: dict[str, Mapping[str, Any]] = {}
    for d in dispatch_records:
        if not isinstance(d, Mapping) or d.get("idempotent_replay"):
            continue
        c = str(d.get("card_key") or "").upper()
        if c and (c not in latest or str(d.get("timestamp_tsi") or "") >= str(latest[c].get("timestamp_tsi") or "")):
            latest[c] = d

    records = [r for r in gate_b_records if isinstance(r, Mapping)]
    reverted = {(str(r.get("repo") or "").lower(), str(r.get("pr_number"))) for r in records if r.get("revert_pr")}
    projects = list(projects)
    for rec in records:
        if rec.get("status") != "merged":
            continue
        repo = str(rec.get("repo") or "")
        try:
            num = int(rec.get("pr_number") or 0)
        except (TypeError, ValueError):
            continue
        if (repo.lower(), num) in linked_prs or (repo.lower(), str(num)) in reverted:
            continue
        for pr in merged_by_repo.get(repo.lower(), []):
            if int(pr.get("number") or 0) != num:
                continue
            card = infer_card(pr, projects)
            if not card or card in linked_cards:
                break
            merged_at = str(pr.get("mergedAt") or "")
            d = latest.get(card)
            if d is not None:
                # A newer attempt on this card means earlier merged work must not close it.
                ts = str(d.get("timestamp_tsi") or "")
                if not merged_at or _before(merged_at, ts):
                    result = d.get("result")
                    so = result.get("structured_output") if isinstance(result, Mapping) else None
                    url = str(so.get("pr_url") or "") if isinstance(so, Mapping) else ""
                    if url.rstrip("/").lower() != f"https://github.com/{repo}/pull/{num}".lower():
                        break
                order = _read_order(d.get("order"))
                order_repo = _header(order, "Repository")
                if order_repo and order_repo.lower() != repo.lower():
                    break
            link = {"card": card, "repo": repo, "pr": num, "task_id": "", "merged_at": merged_at}
            if d is not None and url_matches(d, repo, num):
                link["task_id"] = _header(_read_order(d.get("order")), "TaskId")
            out.append(link)
            linked_prs.add((repo.lower(), num))
            linked_cards.add(card)
            break
    return out


def url_matches(d: Mapping[str, Any], repo: str, num: int) -> bool:
    result = d.get("result")
    so = result.get("structured_output") if isinstance(result, Mapping) else None
    return isinstance(so, Mapping) and str(so.get("pr_url") or "").rstrip("/").lower() == f"https://github.com/{repo}/pull/{num}".lower()


def run_live_sync(orch_cfg: Mapping[str, Any], *, ledger: Any, gh_bin: str,
                  time_budget_s: float = 60.0) -> dict[str, Any]:
    from . import chief_feed as CF
    from . import config as C
    from . import debt_scope as DS
    from . import kaneo_assign as K
    from . import vm_dispatch as V
    from .gate_b_prod import _default_gh_runner

    started = time.monotonic()
    vm = orch_cfg.get("vm_dispatch") or {}
    state_file = pathlib.Path(os.path.expanduser(str(vm.get("state_file") or "var/vm_dispatch/idempotency.json")))
    dispatch = V._load_idempotency_store(state_file)
    dispatch_records = [d for d in dispatch.values() if isinstance(d, Mapping)] if isinstance(dispatch, dict) else []
    records = _merged_records(ledger)
    links = collect_links(records, dispatch_records)

    base = dict(C.DEFAULTS.get("kaneo") or {})
    base.update(orch_cfg.get("kaneo") or {})
    base["writes_enabled"] = True  # same scoped, audited card writes as the dispatcher; not persisted
    projects = DS.projects_of({"kaneo": base})

    env = C.chief_feed_env()
    api_key = CF._resolve_kaneo_api_key(env)
    if not api_key:
        return {"moved": [], "errors": ["Kaneo API credentials not configured"]}
    client = K.KaneoClient({**orch_cfg, "kaneo": base},
                           transport=V._vm_kaneo_transport(str(env["kaneo_base_url"]), api_key))

    state_path = pathlib.Path(ledger.path).parent / "kaneo-merge-sync.json"
    processed = _load_state(state_path)
    fetched: dict[str, list[dict[str, Any]]] = {}
    failures: dict[str, Exception] = {}
    errors: list[str] = []

    def fetch(repo: str) -> list[dict[str, Any]]:
        rk = repo.lower()
        if rk in fetched:
            return fetched[rk]
        if rk in failures:
            raise failures[rk]
        try:
            rc, stdout, stderr = _default_gh_runner(
                [gh_bin, "pr", "list", "--repo", repo, "--state", "merged", "--limit", "500",
                 "--json", "number,state,title,headRefName,mergedAt"],
                timeout=20,
            )
            if rc != 0:
                raise RuntimeError(f"could not list merged pull requests (rc={rc})")
            data = json.loads(stdout or "[]")
            fetched[rk] = [p for p in data if isinstance(p, dict) and str(p.get("state") or "").upper() == "MERGED"]
            return fetched[rk]
        except Exception as exc:
            failures[rk] = exc
            raise

    # Rotate the starting repository so a time limit cannot repeatedly starve the same repositories.
    repos: dict[str, str] = {}
    for rec in records:
        repo = str(rec.get("repo") or "")
        if repo and rec.get("status") == "merged" and not rec.get("card_key"):
            marker = f"merged|{repo.lower()}#{rec.get('pr_number')}"
            if marker not in processed:
                repos.setdefault(repo.lower(), repo)
    order = list(repos.values())
    if order:
        offset = int(time.time() // 600) % len(order)
        order = order[offset:] + order[:offset]
    inferred_data: dict[str, list[Mapping[str, Any]]] = {}
    for repo in order:
        if time.monotonic() - started >= time_budget_s / 2:
            break
        try:
            inferred_data[repo.lower()] = fetch(repo)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{repo}: {type(exc).__name__}: {str(exc)[:200]}")

    links = add_inferred_links(links, records, dispatch_records, inferred_data, projects)
    merged_numbers = {rk: {int(p["number"]) for p in rows} for rk, rows in fetched.items()}

    def merged_prs(repo: str) -> set[int]:
        if repo.lower() not in merged_numbers:
            merged_numbers[repo.lower()] = {int(p["number"]) for p in fetch(repo)}
        return merged_numbers[repo.lower()]

    pending = [l for l in links if f"{l['card']}|{str(l['repo']).lower()}#{int(l['pr'])}" not in processed]
    if pending:
        offset = (int(time.time() // 600) * 17) % len(pending)
        pending = pending[offset:] + pending[:offset]
    result = sync_merged_cards(links=pending, client=client, merged_prs=merged_prs, state_path=state_path,
                               time_budget_s=max(0.0, time_budget_s - (time.monotonic() - started)))

    # Remember Gate B merged PRs once their inferred card has been processed, or no card could be inferred.
    state = _load_state(state_path)
    before = len(state)
    by_pr: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    for l in links:
        by_pr.setdefault((str(l["repo"]).lower(), int(l["pr"])), []).append(l)
    for rec in records:
        if rec.get("status") != "merged" or rec.get("card_key"):
            continue
        repo = str(rec.get("repo") or "").lower()
        if repo not in inferred_data:
            continue
        try:
            num = int(rec.get("pr_number") or 0)
        except (TypeError, ValueError):
            continue
        confirmed = num in merged_numbers.get(repo, set())
        associated = by_pr.get((repo, num), [])
        if confirmed and associated and all(f"{l['card']}|{repo}#{num}" in state for l in associated):
            state[f"merged|{repo}#{num}"] = "checked"
    if len(state) != before:
        DS.write_json(state_path, state)
    result["errors"] = errors + result["errors"]
    return result


def _load_state(path: pathlib.Path) -> dict[str, str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}
    return dict(raw) if isinstance(raw, dict) else {}


def _merged_records(ledger: Any) -> list[dict[str, Any]]:
    """Read only merged records from the large Gate B ledger."""
    path = pathlib.Path(ledger.path)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if '"merged"' not in line and '"revert_pr"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and (rec.get("status") == "merged" or rec.get("revert_pr")):
                out.append(rec)
    return out
