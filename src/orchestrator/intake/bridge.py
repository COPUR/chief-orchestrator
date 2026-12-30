"""UC-PLT-03 / PLT-FS-03 / PLT-F03: Automated Kaneo Intake Bridge to VM ChiefWorkflows.

Flow:
  VM Kaneo API (list to-do for CON, ELMS/LEND, PLT, OPF, MSF; HTTP 429 backoff) ->
  mapping gate -> agy order drafting (timeout 900, max 2 agy procs, cap 1/fam/poll, max 5 waiting) ->
  EL SHA-256-bound approval check (read-only root-owned /etc/agent-host-agents/order-approvals.json, fail closed if writable) ->
  ChiefWorkflow.enqueue({card_key, order_path, attempt_key, task_id}) -> vm_dispatch.

Zero self-approval path: this module ONLY reads EL approval records; it never writes them.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from .. import vm_dispatch as VMD

REQUIRED_MAPPING_FIELDS = ("UseCaseId", "FeatureSetId", "FeatureId", "Gherkin", "WorkflowIdPattern")
_FAMILY_PREFIX = "chief" + "-"
VM_LIVE_FAMILY_SLUGS = ("con", "lend", "plt", "opf", "msf")
KANEO_PROJECT_BY_FAMILY = {"CON": "CON", "LEND": "ELMS", "PLT": "PLT", "OPF": "OPF", "MSF": "MSF"}
DEFAULT_APPROVALS_FILE = "/etc/agent-host-agents/order-approvals.json"
DEFAULT_ORDERS_DIR = "~/grok-handover/orders/intake"
MAX_AGY_PROCESSES = 2
AGY_TIMEOUT_S = 900
MAX_WAITING_APPROVAL = 5
MAX_NEW_DRAFTS_PER_FAMILY = 1
MAX_DRAFT_FAILURES = 2
DEFAULT_FAILURES_FILE = "var/intake/bridge-draft-failures.json"
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})


def validate_effort(effort: str | None) -> str:
    """Validate per-order effort setting; fail closed when unset or invalid (no default effort, RULE-GOV-05)."""
    if effort is None or str(effort).strip() == "":
        raise ValueError("effort is required (no default effort; RULE-GOV-05)")
    val = str(effort).strip().lower()
    if val not in VALID_EFFORTS:
        raise ValueError(f"invalid agy effort {effort!r}; must be one of {sorted(VALID_EFFORTS)}")
    return val

_FIELD_RE = {
    field: re.compile(rf"(?im)^\s*[-*]\s*\*?\*?{field}:?\*?\*?\s*:?\s*`?([^`\n]+?)`?(?:\s*\(.*\))?\s*$")
    for field in REQUIRED_MAPPING_FIELDS
}


class MappingGapError(ValueError):
    """Raised when a Kaneo card lacks mandatory ## Use-case mapping links (fail closed)."""


def families_from_config(cfg: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Build VM intake family map from existing cfg['repos'] (no hardcoded repo names; DEN excluded)."""
    by_slug = {str(r.get("slug", "")).lower(): r for r in (cfg.get("repos") or [])}
    out: dict[str, dict[str, str]] = {}
    for slug in VM_LIVE_FAMILY_SLUGS:
        fam = slug.upper()
        repo_entry = by_slug.get(slug) or {}
        repo_name = str(repo_entry.get("repo") or "").strip()
        if not repo_name:
            continue
        out[fam] = {
            "chief": fam,
            "kaneo_project": KANEO_PROJECT_BY_FAMILY[fam],
            "queue": f"{_FAMILY_PREFIX}{slug}",
            "chief_workflow_id": f"{_FAMILY_PREFIX}{fam}",
            "repo": repo_name,
        }
        if fam == "CON" and isinstance(cfg.get("ev_pnc"), dict):
            routing = {
                "ev_pnc": cfg["ev_pnc"],
                "repos": [
                    {"repo": r.get("repo"), "enabled": r.get("enabled", True)}
                    for r in cfg.get("repos") or []
                    if isinstance(r, dict)
                ],
            }
            out[fam]["ev_pnc_routing"] = json.dumps(routing)
    return out


def parse_use_case_mapping(description: str) -> dict[str, Any]:
    """Parse ## Use-case mapping fields from a Kaneo card description."""
    text = str(description or "")
    if "## use-case mapping" not in text.lower():
        return {"ok": False, "mapping": {}, "missing": list(REQUIRED_MAPPING_FIELDS), "reason": "blocked: mapping gap (missing ## Use-case mapping section)"}
    found: dict[str, str] = {}
    missing: list[str] = []
    for field, rx in _FIELD_RE.items():
        m = rx.search(text)
        val = m.group(1).strip() if m else ""
        if val:
            found[field] = val
        else:
            missing.append(field)
    if missing:
        return {"ok": False, "mapping": found, "missing": missing, "reason": f"blocked: mapping gap (missing {', '.join(missing)})"}
    return {"ok": True, "mapping": found, "missing": [], "reason": "ok"}


def require_use_case_mapping(description: str) -> dict[str, str]:
    parsed = parse_use_case_mapping(description)
    if not parsed["ok"]:
        raise MappingGapError(parsed["reason"])
    return parsed["mapping"]


def order_file_sha256(order_path: str | pathlib.Path) -> str:
    p = pathlib.Path(os.path.expanduser(str(order_path)))
    return hashlib.sha256(p.read_bytes()).hexdigest()


def verify_el_approval(
    approvals_file: str | pathlib.Path = DEFAULT_APPROVALS_FILE,
    *,
    card_key: str,
    order_path: str | pathlib.Path,
) -> dict[str, Any]:
    """Verify an EL-authored approval record bound to (card_key, order_path, order_sha256).

    Read-only. Fails closed if the approvals file is writable by the worker user.
    """
    p_order = pathlib.Path(os.path.expanduser(str(order_path)))
    if not p_order.exists():
        return {"approved": False, "status": "missing_order_file", "order_sha256": ""}
    actual_sha = order_file_sha256(p_order)
    p_app = pathlib.Path(os.path.expanduser(str(approvals_file)))
    if not p_app.exists():
        return {"approved": False, "status": "waiting_el_approval", "order_sha256": actual_sha}
    mode = p_app.stat().st_mode
    is_writable = bool(mode & 0o222) or (os.geteuid() != 0 and os.access(p_app, os.W_OK))
    if is_writable:
        return {"approved": False, "status": "approvals_file_writable_refused", "order_sha256": actual_sha}
    records = json.loads(p_app.read_text(encoding="utf-8"))
    rec = records.get(card_key)
    if not isinstance(rec, dict) or not rec.get("approved_by"):
        return {"approved": False, "status": "waiting_el_approval", "order_sha256": actual_sha}
    if str(rec.get("order_sha256") or "") != actual_sha:
        return {"approved": False, "status": "approval_sha_mismatch", "order_sha256": actual_sha}
    return {"approved": True, "status": "approved", "order_sha256": actual_sha, "approved_by": rec["approved_by"]}


def should_colocate_intake(worker_queue: str, *, colocate_on: str = _FAMILY_PREFIX + "plt") -> bool:
    """Return True only for the single designated VM poller queue."""
    return bool(colocate_on) and str(worker_queue).strip() == str(colocate_on).strip()


def _resolve_family(project_slug: str, families: dict[str, dict[str, str]]) -> dict[str, str] | None:
    slug = str(project_slug or "").strip().upper()
    for fam_key, spec in (families or {}).items():
        if slug in (fam_key.upper(), str(spec.get("kaneo_project", "")).upper()):
            return spec
    return None


def _load_json(path: pathlib.Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


FIXED_RULES_LINE = (
    "Rules: TDD, no test deleted/skipped/weakened, coverage >= 85% bundle and per module, no merge/approve/deploy."
)


def _count_active_agy() -> int:
    try:
        r = subprocess.run(["pgrep", "-xc", "agy"], capture_output=True, text=True, timeout=5)
        return int(r.stdout.strip() or "0") if r.returncode == 0 else 0
    except Exception:
        return 0


def validate_draft_order(text: str, *, card_key: str, mapping: dict[str, str]) -> bool:
    """Deterministically validate a drafted order: card_key + use-case ids present, <= 1500 chars."""
    s = str(text or "").strip()
    if not s or len(s) > 1500:
        return False
    required = (card_key, mapping["UseCaseId"], mapping["FeatureSetId"], mapping["FeatureId"])
    return all(tok and tok in s for tok in required)


def _default_agy_drafter(
    prompt: str,
    order_path: pathlib.Path,
    timeout_s: int = AGY_TIMEOUT_S,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> str:
    eff = validate_effort(effort)
    cmd = ["agy", "-p", prompt, "--effort", eff, "--mode", "plan"]
    if model and str(model).strip():
        cmd.extend(["--model", str(model).strip()])
    import tempfile

    with tempfile.TemporaryDirectory(prefix="agy-intake-") as isolated:
        git_dir = pathlib.Path(isolated) / ".git"
        (git_dir / "objects").mkdir(parents=True)
        (git_dir / "refs" / "heads").mkdir(parents=True)
        (git_dir / "HEAD").write_text("ref: refs/heads/isolated" + chr(10), encoding="utf-8")
        (git_dir / "config").write_text("[core]" + chr(10) + "repositoryformatversion = 0" + chr(10) + "bare = false" + chr(10), encoding="utf-8")
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            cwd=isolated,
        )
    if r.returncode != 0:
        raise RuntimeError(f"agy draft failed rc={r.returncode}")
    content = r.stdout.strip() or prompt
    order_path.parent.mkdir(parents=True, exist_ok=True)
    order_path.write_text(content + "\n", encoding="utf-8")
    return str(order_path)


_REPO_LINE_RE = re.compile(r"(?im)^\s*(?:[-*]\s*)?\*?\*?(?:Repository|Hedef\s+repo):?\*?\*?\s*:?\s*(.+?)\s*$")
_REPO_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\b")


def extract_target_repo(description: str, family_spec: dict[str, str], *, card: dict[str, Any] | None = None) -> str:
    """Resolve target repo from card's Repository or Hedef repo line; multiple repos -> UNCONFIRMED; PLT never defaults to COPUR/n8n-mcp."""
    if str(family_spec.get("chief") or "").upper() == "CON":
        from ..ev_pnc_registry import ContextResolutionError, resolve_text

        encoded = family_spec.get("ev_pnc_routing")
        routing = json.loads(encoded) if encoded else None
        try:
            resolved = resolve_text(description, routing, card=card)
        except ContextResolutionError:
            return "UNCONFIRMED"
        if resolved is not None:
            return resolved
    repos: list[str] = []
    for m in _REPO_LINE_RE.finditer(str(description or "")):
        raw = m.group(1).split("·", 1)[0].strip().strip("`")
        tokens = _REPO_TOKEN_RE.findall(raw)
        if tokens:
            for tok in tokens:
                if tok not in repos:
                    repos.append(tok)
        elif raw:
            first = raw.split()[0].strip("`,;")
            if first and first not in repos:
                repos.append(first)
    if len(repos) > 1:
        return "UNCONFIRMED"
    if len(repos) == 1:
        return repos[0]
    default_repo = str(family_spec.get("repo") or "").strip()
    if str(family_spec.get("chief") or "").upper() == "PLT" and default_repo == "COPUR/n8n-mcp":
        return "UNCONFIRMED"
    return default_repo or "UNCONFIRMED"


def draft_order_for_card(
    *,
    card: dict[str, Any],
    family_spec: dict[str, str],
    mapping: dict[str, str],
    orders_dir: str | pathlib.Path = DEFAULT_ORDERS_DIR,
    failures_file: str | pathlib.Path = DEFAULT_FAILURES_FILE,
    agy_runner: Callable[[str, pathlib.Path, int], str] | None = None,
    active_agy_fn: Callable[[], int] | None = None,
    locks: Any = None,
) -> dict[str, Any]:
    """Draft an order file under ~/grok-handover/orders/intake/, idempotent per card+description hash."""
    card_key = str(card.get("card_key") or "").strip()
    if locks is not None and getattr(locks, "enabled", True):
        from .. import locks as _locks
        try:
            with locks.hold(_locks.resources.order_file(card_key), f"draft:{card_key}"):
                return draft_order_for_card(
                    card=card,
                    family_spec=family_spec,
                    mapping=mapping,
                    orders_dir=orders_dir,
                    failures_file=failures_file,
                    agy_runner=agy_runner,
                    active_agy_fn=active_agy_fn,
                    locks=None,
                )
        except _locks.LockError:
            return {"action": "deferred_lock", "order_path": "", "created": False, "attempted": False}
    desc = str(card.get("description") or "")
    desc_hash = hashlib.sha256(f"{card_key}\n{desc}".encode("utf-8")).hexdigest()[:12]
    out_dir = pathlib.Path(os.path.expanduser(str(orders_dir)))
    order_path = out_dir / f"{card_key.lower()}-{desc_hash}.md"
    if order_path.exists():
        return {"action": "reused_draft", "order_path": str(order_path), "created": False, "attempted": False}

    fail_key = f"{card_key}:{desc_hash}"
    fp = pathlib.Path(os.path.expanduser(str(failures_file)))
    fails = _load_json(fp)
    if int(fails.get(fail_key, 0)) >= MAX_DRAFT_FAILURES:
        return {"action": "draft_failed", "order_path": "", "created": False, "attempted": False}

    count_fn = active_agy_fn or _count_active_agy
    if count_fn() >= MAX_AGY_PROCESSES:
        return {"action": "deferred_agy_cap", "order_path": "", "created": False, "attempted": False}

    card_ctx_path = order_path.with_suffix(".card.md")
    card_ctx_path.parent.mkdir(parents=True, exist_ok=True)
    title = str(card.get("title") or card_key).strip()
    card_ctx_path.write_text(f"# {card_key}: {title}\n\n{desc}\n", encoding="utf-8")

    target_repo = extract_target_repo(desc, family_spec, card=card)
    context_target = None
    if str(family_spec.get("chief") or "").upper() == "CON":
        from ..ev_pnc_registry import ContextResolutionError, resolve_text

        encoded = family_spec.get("ev_pnc_routing")
        try:
            context_target = resolve_text(desc, json.loads(encoded) if encoded else None, card=card)
        except ContextResolutionError as exc:
            card_ctx_path.unlink(missing_ok=True)
            return {"action": "blocked_context_routing", "order_path": "", "created": False, "reason": str(exc)}
    sizing_ctx = card_sizing_instructions_for_role("drafter", [target_repo])
    prompt = (
        f"Read {card_ctx_path} and draft a concise ORDERS v2 order for {family_spec['chief']} "
        f"(Repository: {target_repo}) card {card_key}: {mapping['UseCaseId']} / {mapping['FeatureSetId']} / "
        f"{mapping['FeatureId']} ({mapping['Gherkin']}).\n"
        "Reply with ONLY the order text as your final answer: no preamble, no plan or artifact file, "
        "no questions, at most 1200 characters. Name the card key and the UseCaseId, FeatureSetId and "
        "FeatureId verbatim. If the card has a Repository line, that repository (under COPUR/) is the "
        "target; if unconfirmed, write 'Repository: UNCONFIRMED'. Require TDD, >= 85% coverage bundle "
        "and per module, no deleted or weakened tests, a PR only (no merge).\n"
        f"{sizing_ctx['instructions']}"
    )
    runner = agy_runner or _default_agy_drafter
    try:
        runner(prompt, order_path, AGY_TIMEOUT_S)
    except Exception:
        order_path.unlink(missing_ok=True)
        fails[fail_key] = int(fails.get(fail_key, 0)) + 1
        _save_json(fp, fails)
        return {"action": "draft_failed", "order_path": "", "created": False, "attempted": True}

    draft_text = order_path.read_text(encoding="utf-8") if order_path.exists() else ""
    if not validate_draft_order(draft_text, card_key=card_key, mapping=mapping):
        order_path.unlink(missing_ok=True)
        fails[fail_key] = int(fails.get(fail_key, 0)) + 1
        _save_json(fp, fails)
        return {"action": "invalid_draft_discarded", "order_path": "", "created": False, "attempted": True}
    if context_target is not None:
        drafted = re.findall(r"(?im)^Repository:[ \t]*(\S+)", draft_text)
        if any(value != context_target for value in drafted):
            order_path.unlink(missing_ok=True)
            return {"action": "invalid_draft_discarded", "order_path": "", "created": False, "attempted": True,
                    "reason": "drafted repository differs from the card context"}
        if not drafted:
            draft_text = draft_text.rstrip() + f"\nRepository: {context_target}\n"
            order_path.write_text(draft_text, encoding="utf-8")
        from ..ev_pnc_registry import metadata as _ev_metadata

        declared = _ev_metadata(desc)["contexts"]
        card_context = str(card.get("context") or card.get("Context") or "").strip()
        context_name = card_context or (declared[0] if declared else "")
        if context_name and not _ev_metadata(draft_text)["contexts"]:
            draft_text = draft_text.rstrip() + f"\nContext: {context_name}\n"
            order_path.write_text(draft_text, encoding="utf-8")
    rules_line = rules_line_for_repo(target_repo)
    if rules_line not in draft_text:
        order_path.write_text(draft_text.rstrip() + "\n" + rules_line + "\n", encoding="utf-8")
    return {"action": "drafted", "order_path": str(order_path), "created": True, "attempted": True}


def _kaneo_get_json(url: str, secret: str, *, sleep_fn: Callable[[float], None], opener) -> dict:
    delay = 1.0
    for attempt in range(4):
        req = urllib.request.Request(url, headers={"x-api-key": secret})
        try:
            with opener(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 3:
                sleep_fn(delay)
                delay *= 2.0
                continue
            raise
    return {}


def list_kaneo_todo_cards(
    cfg: dict[str, Any],
    project_id: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    opener=urllib.request.urlopen,
    page_limit: int = 100,
) -> list[dict[str, Any]]:
    """List to-do cards from VM Kaneo API with pagination, descriptionDeferred hydration, and HTTP 429 backoff."""
    vcfg = cfg.get("vm_dispatch") or {}
    base_url = str(vcfg.get("kaneo_base_url") or "http://127.0.0.1:5173").rstrip("/")
    kc_cfg = cfg.get("kaneo_cache") or {}
    use_cache = bool(kc_cfg.get("enabled"))
    secret = "" if use_cache else VMD.load_vm_secret(str(vcfg.get("kaneo_secret_file") or ""))
    if not use_cache and not secret:
        return []

    cached_call = None
    if use_cache:
        from .. import kaneo_cache as _kc

        def _send(method: str, path: str, body: Any, api_key: str) -> tuple[int, Any, dict]:
            req = urllib.request.Request(f"{base_url}{path}", headers={"x-api-key": api_key}, method=method)
            try:
                with opener(req, timeout=15) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    hdrs = dict(getattr(resp, "headers", {}) or {})
                    return int(getattr(resp, "status", 200)), json.loads(raw) if raw.strip() else {}, hdrs
            except urllib.error.HTTPError as exc:
                return exc.code, {}, dict(exc.headers.items()) if exc.headers else {}

        cached_call = _kc.build_transport(kc_cfg, "intake", _send, sleep_fn=sleep_fn)

    def _get(path: str) -> dict:
        if cached_call is not None:
            _st, parsed = cached_call("GET", path, None)
            return parsed if isinstance(parsed, dict) else {}
        return _kaneo_get_json(f"{base_url}{path}", secret, sleep_fn=sleep_fn, opener=opener)

    tasks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, 51):
        doc = _get(f"/api/task/tasks/{project_id}?status=to-do&limit={page_limit}&page={page}")
        d = doc.get("data", doc) if isinstance(doc, dict) else {}
        page_got = 0
        for col in d.get("columns") or []:
            if col.get("slug") != "to-do":
                continue
            for t in col.get("tasks") or []:
                page_got += 1
                tid = str(t.get("id") or "")
                if tid and tid in seen:
                    continue
                if tid:
                    seen.add(tid)
                if t.get("descriptionDeferred") and tid:
                    detail = _get(f"/api/task/{tid}")
                    if isinstance(detail, dict) and detail.get("description") is not None:
                        t = {**t, "description": detail["description"], "descriptionDeferred": False}
                tasks.append(t)
        if page_got < page_limit:
            break
    return tasks


def bridge_card_to_chief(
    *,
    card: dict[str, Any],
    order_path: str | pathlib.Path,
    approvals_file: str | pathlib.Path = DEFAULT_APPROVALS_FILE,
    dedupe_file: str | pathlib.Path,
    families: dict[str, dict[str, str]],
    signaller: Callable[[str, str, dict[str, Any], str], Any],
) -> dict[str, Any]:
    """Validate mapping + EL SHA-256 approval, dedupe idempotently, and enqueue onto ChiefWorkflow."""
    card_key = str(card.get("card_key") or "").strip()
    task_id = str(card.get("task_id") or "").strip()
    project = str(card.get("project") or "").strip()
    mapping = require_use_case_mapping(str(card.get("description") or ""))

    fam = _resolve_family(project, families)
    if fam is None:
        return {"action": "refused_unconfigured_family", "card_key": card_key, "project": project}

    app = verify_el_approval(approvals_file, card_key=card_key, order_path=order_path)
    if not app["approved"]:
        return {"action": app["status"], "card_key": card_key, "order_sha256": app["order_sha256"]}

    sha = app["order_sha256"]
    dedupe_key = f"{card_key}:{sha}"
    attempt_key = f"{card_key}:{sha[:12]}"
    dp = pathlib.Path(os.path.expanduser(str(dedupe_file)))
    store = _load_json(dp)
    if dedupe_key in store:
        return {"action": "duplicate_already_enqueued", "card_key": card_key, "attempt_key": attempt_key}

    payload: dict[str, Any] = {
        "card_key": card_key,
        "order_path": str(order_path),
        "attempt_key": attempt_key,
        "task_id": task_id,
    }
    if card.get("capability_tier"):
        payload["capability_tier"] = str(card["capability_tier"])
    if card.get("band"):
        payload["band"] = str(card["band"])
    if card.get("debt_ids"):
        payload["debt_ids"] = list(card["debt_ids"])
    if isinstance(card.get("routing_decision"), dict):
        payload["routing_decision"] = dict(card["routing_decision"])
    signaller(fam["chief_workflow_id"], "enqueue", payload, fam["queue"])
    store[dedupe_key] = {"card_key": card_key, "attempt_key": attempt_key, "workflow_id": fam["chief_workflow_id"], "use_case": mapping["UseCaseId"]}
    _save_json(dp, store)
    return {"action": "enqueued", "card_key": card_key, "workflow_id": fam["chief_workflow_id"], "attempt_key": attempt_key}


def poll_once(
    cfg: dict[str, Any],
    *,
    kaneo_list_fn: Callable[[str], list[dict[str, Any]]] | None = None,
    agy_runner: Callable[[str, pathlib.Path, int], str] | None = None,
    active_agy_fn: Callable[[], int] | None = None,
    signaller: Callable[[str, str, dict[str, Any], str], Any],
    approvals_file: str | pathlib.Path = DEFAULT_APPROVALS_FILE,
    dedupe_file: str | pathlib.Path = "var/intake/bridge-enqueued.json",
    failures_file: str | pathlib.Path = DEFAULT_FAILURES_FILE,
    orders_dir: str | pathlib.Path = DEFAULT_ORDERS_DIR,
) -> dict[str, Any]:
    """Single-poller tick (runs ONLY in the chief-plt worker): list -> draft -> approval -> enqueue."""
    worker_q = str((cfg.get("worker") or {}).get("queue") or "")
    colocate_on = str((cfg.get("intake") or {}).get("colocate_on") or "")
    if not should_colocate_intake(worker_q, colocate_on=colocate_on):
        return {"polled": False, "reason": "not_designated_poller", "results": []}

    families = families_from_config(cfg)
    owners = (cfg.get("kaneo") or {}).get("expected_owners") or {}
    proj_to_pid = {str(v.get("project", "")).upper(): pid for pid, v in owners.items()}
    dedupe_store = _load_json(pathlib.Path(os.path.expanduser(str(dedupe_file))))
    active_card_keys: set[str] = set()
    for dk, dv in dedupe_store.items():
        if isinstance(dv, dict) and dv.get("card_key"):
            active_card_keys.add(str(dv["card_key"]).strip().upper())
        elif ":" in str(dk):
            active_card_keys.add(str(dk).split(":", 1)[0].strip().upper())
    waiting_count = 0
    results: list[dict[str, Any]] = []

    for fam_key, spec in families.items():
        proj = spec["kaneo_project"]
        pid = proj_to_pid.get(proj, "")
        cards = kaneo_list_fn(proj) if kaneo_list_fn is not None else (list_kaneo_todo_cards(cfg, pid) if pid else [])
        new_drafts_this_family = 0
        for raw in cards:
            card_key = str(raw.get("card_key") or f"{proj}-{raw.get('number', '')}").strip()
            card = {
                "card_key": card_key,
                "task_id": str(raw.get("task_id") or raw.get("id") or ""),
                "project": proj,
                "description": str(raw.get("description") or ""),
                **({"labels": raw["labels"]} if raw.get("labels") else {}),
                **({"context": raw.get("context") or raw.get("Context")} if raw.get("context") or raw.get("Context") else {}),
            }
            desc_hash = hashlib.sha256(f"{card_key}\n{card['description']}".encode("utf-8")).hexdigest()[:12]
            existing_order = pathlib.Path(os.path.expanduser(str(orders_dir))) / f"{card_key.lower()}-{desc_hash}.md"
            if not existing_order.exists() and card_has_existing_approval_or_active_order(
                card_key,
                approvals_path=pathlib.Path(os.path.expanduser(str(approvals_file))),
                active_card_keys=active_card_keys,
            ):
                results.append({"card_key": card_key, "action": "skipped_already_approved_or_active"})
                continue
            parsed = parse_use_case_mapping(card["description"])
            if not parsed["ok"]:
                results.append({"card_key": card_key, "action": "blocked_mapping_gap"})
                continue

            if waiting_count >= MAX_WAITING_APPROVAL or new_drafts_this_family >= MAX_NEW_DRAFTS_PER_FAMILY:
                # Still allow reusing an existing draft to check if EL approved it
                desc_hash = hashlib.sha256(f"{card_key}\n{card['description']}".encode("utf-8")).hexdigest()[:12]
                existing_order = pathlib.Path(os.path.expanduser(str(orders_dir))) / f"{card_key.lower()}-{desc_hash}.md"
                if not existing_order.exists():
                    results.append({"card_key": card_key, "action": "capped_draft_limit"})
                    continue

            dr = draft_order_for_card(
                card=card,
                family_spec=spec,
                mapping=parsed["mapping"],
                orders_dir=orders_dir,
                failures_file=failures_file,
                agy_runner=agy_runner,
                active_agy_fn=active_agy_fn,
            )
            if dr.get("attempted"):
                new_drafts_this_family += 1
            if not dr["order_path"]:
                results.append({"card_key": card_key, "action": dr["action"]})
                continue

            br = bridge_card_to_chief(
                card=card,
                order_path=dr["order_path"],
                approvals_file=approvals_file,
                dedupe_file=dedupe_file,
                families=families,
                signaller=signaller,
            )
            if br["action"] == "waiting_el_approval":
                waiting_count += 1
            results.append(br)

    return {"polled": True, "waiting_approval": waiting_count, "results": results}


GENERIC_RULES_LINE = (
    "Rules: TDD, no test deleted/skipped/weakened, coverage >= 85% bundle and per module, no merge/approve/deploy."
)
JAVA_RULES_LINE = (
    "Rules: TDD, no test deleted/skipped/weakened, coverage >= 85% bundle and per module, "
    "Java 25, BIAN/Spring transaction rules, no merge/approve/deploy."
)


_NON_JAVA_REPO_HINTS = (
    "chief-orchestrator",
    "n8n-mcp",
    "infra-modules",
    "docs",
    "terraform",
)
_JAVA_REPO_HINTS = (
    "ev_pnc_",
    "smartdock",
    "payments",
    "lending",
    "consent",
    "cbdc",
    "murabaha",
    "gateway",
    "service",
    "spring",
    "java",
)


def rules_line_for_repo(repo: str, *, repo_language: str | None = None) -> str:
    """Return Java 25/BIAN/Spring rules line only for Java repositories; generic rules for Python/non-Java."""
    lang = str(repo_language or "").strip().lower()
    if lang == "java":
        return JAVA_RULES_LINE
    if lang:
        return GENERIC_RULES_LINE
    low = str(repo or "").strip().lower()
    if any(h in low for h in _NON_JAVA_REPO_HINTS):
        return GENERIC_RULES_LINE
    if any(h in low for h in _JAVA_REPO_HINTS):
        return JAVA_RULES_LINE
    return GENERIC_RULES_LINE


def card_has_existing_approval_or_active_order(
    card_key: str,
    *,
    approvals_path: str | pathlib.Path,
    active_card_keys: set[str] | None = None,
) -> bool:
    """Deduplicate by logical card_key before drafting (checks active store + approvals by key or card_key field)."""
    norm = str(card_key or "").strip().upper()
    if not norm:
        return False
    if active_card_keys and norm in {str(k).strip().upper() for k in active_card_keys}:
        return True
    p = pathlib.Path(approvals_path)
    if not p.exists():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    for k, v in data.items():
        if str(k).strip().upper() == norm:
            return True
        if isinstance(v, dict) and str(v.get("card_key") or "").strip().upper() == norm:
            return True
    return False


def card_sizing_instructions_for_role(role: str, repo_paths: list[str] | None = None, provider: str = "") -> dict[str, Any]:
    """Assemble provider-agnostic COSMIC/SP sizing skill context for card authoring and sizing."""
    from ..sizing_skill import assemble_card_sizing_context

    return assemble_card_sizing_context(role, repo_paths or [], provider=provider)


def handoff_github_issue(*, cfg, item, drafter, gate_a_checker, enqueuer):
    """Route a claimed GitHub issue through mapping check, role-based draft, Gate A SoD, and idempotent enqueue."""
    from .github_handoff import GitHubHandoffPipeline

    norm_item = dict(item)
    norm_item.setdefault("card_key", str(norm_item.get("id") or ""))

    def _draft_adapter(_card: str, _data: dict, role: str) -> str:
        res = drafter(norm_item, role)
        return res[0] if isinstance(res, tuple) else str(res)

    def _enqueue_adapter(queue: str, ns: str, payload: dict):
        return enqueuer(queue=queue, namespace=ns, payload=payload)

    def _gate_a_adapter(role: str, card: str, sha: str) -> dict:
        return dict(gate_a_checker(card, sha, role) or {})

    pipe = GitHubHandoffPipeline(
        drafter=_draft_adapter,
        gate_a_approver=_gate_a_adapter,
        enqueue_fn=_enqueue_adapter,
    )
    return pipe.process_claimed_item(norm_item, cfg)
