"""Gate A automation: card key validation, bounded retries, credential fallback, and activity runner."""
from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import urllib.error
import urllib.request
from typing import Any, Callable

import yaml
from temporalio.common import RetryPolicy


class KaneoCardNotFoundError(LookupError):
    """Raised when a Kaneo card does not exist (non-retryable)."""


class UnparseableCardIdError(ValueError):
    """Raised when an order draft lacks a valid <PROJ>-<N> (N >= 1) card key (non-retryable)."""


class KaneoAuthError(PermissionError):
    """Raised when Kaneo authentication fails (non-retryable)."""


GATE_A_ACTIVITY_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    non_retryable_error_types=[
        "KaneoCardNotFoundError",
        "UnparseableCardIdError",
        "PermissionError",
        "KaneoAuthError",
    ],
)

_CARD_KEY_RE = re.compile(r"^([A-Z][A-Z0-9]{1,10})-([1-9][0-9]*)$")
_SECRET_RE = re.compile(
    r"(?i)(?:gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,}|Bearer\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"(?:KANEO_API_KEY|API_KEY|TOKEN|SECRET|PASSWORD)\s*=\s*[^\s,;\"']+)"
)
_ABS_PATH_RE = re.compile(r"(?<!\w)/(?:home|Users|etc|opt|var|tmp|run|root|srv)/[A-Za-z0-9._/-]+")


@dataclasses.dataclass
class CardDraft:
    card_key: str
    family: str = ""
    target_repo: str = ""
    order_sha256: str = ""
    feature_path: str = ""
    aidlc_required: bool = False
    aidlc_evidence_present: bool = False
    draft_path: str = ""
    draft_sha256: str = ""
    repo: str = ""


GateADraft = CardDraft


@dataclasses.dataclass
class GateAChecklistInput:
    draft: CardDraft
    roles: dict[str, Any] = dataclasses.field(default_factory=dict)
    approvals_path: str = ""
    config_path: str = ""
    report_path: str = ""
    max_retries: int = 2


GateAWorkflowInput = GateAChecklistInput


class AdapterRegistry:
    def __init__(self, *, allow_stub: bool = False) -> None:
        self.allow_stub = allow_stub


_RUNTIME_HOOKS: dict[str, Any] = {
    "registry": None,
    "kaneo_comment": None,
    "approval_writer": None,
}


def set_gate_a_runtime_hooks(
    *,
    registry: Any = None,
    kaneo_comment: Callable[[str, str], Any] | None = None,
    approval_writer: Callable[[pathlib.Path, str, str], Any] | None = None,
) -> None:
    _RUNTIME_HOOKS["registry"] = registry
    _RUNTIME_HOOKS["kaneo_comment"] = kaneo_comment
    _RUNTIME_HOOKS["approval_writer"] = approval_writer


def redact_log_text(text: str) -> str:
    """Redact secrets and absolute host paths from log output."""
    out = _SECRET_RE.sub("[REDACTED]", str(text or ""))
    out = _ABS_PATH_RE.sub("[path]", out)
    return out


def validate_card_key(card_key: str | None) -> tuple[str, int]:
    """Validate <PROJ>-<N> with N >= 1; raise UnparseableCardIdError otherwise."""
    raw = str(card_key or "").strip().upper()
    m = _CARD_KEY_RE.fullmatch(raw)
    if not m:
        raise UnparseableCardIdError(f"unparseable card id: {card_key!r}")
    return m.group(1), int(m.group(2))


def _parse_key_from_env_text(text: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "=" in s:
            k, v = s.split("=", 1)
            if k.strip() in ("KANEO_API_KEY", "API_KEY"):
                return v.strip().strip('"').strip("'")
        elif len(s) >= 8:
            return s
    return ""


def load_roles_config_from_yaml(config_path: str | pathlib.Path) -> dict[str, Any]:
    """Load gate_a.roles config from a YAML file."""
    doc = yaml.safe_load(pathlib.Path(str(config_path)).read_text(encoding="utf-8")) or {}
    return dict((doc.get("gate_a") or {}).get("roles") or {})


def _load_kaneo_api_key(env: dict[str, str] | None = None) -> str:
    """Load Kaneo API key with fallback to CREDENTIALS_DIRECTORY/kaneo_bot_env on PermissionError."""
    e = dict(os.environ) if env is None else dict(env)
    for k in ("KANEO_API_KEY", "kaneo_api_key"):
        if str(e.get(k) or "").strip():
            return str(e[k]).strip()

    candidates: list[pathlib.Path] = []
    for k in ("KANEO_KEY_FILE", "KANEO_SECRET_FILE", "kaneo_env_file"):
        if e.get(k):
            candidates.append(pathlib.Path(str(e[k])))
    for k in ("CREDENTIALS_DIRECTORY", "credentials_dir"):
        if e.get(k):
            candidates.append(pathlib.Path(str(e[k])) / "kaneo_bot_env")

    for p in candidates:
        if not p.exists():
            continue
        try:
            key = _parse_key_from_env_text(p.read_text(encoding="utf-8"))
            if key:
                return key
        except PermissionError:
            continue
    return ""


def _resolve_kaneo_task_id(
    base_url: str,
    api_key: str,
    card_key: str,
    *,
    cfg_path: str | pathlib.Path | None = None,
    opener: Callable[..., Any] | None = None,
) -> str:
    """Resolve Kaneo task_id for card_key; raise KaneoCardNotFoundError on 404 or missing card."""
    proj, num = validate_card_key(card_key)
    project_id = proj
    if cfg_path and pathlib.Path(str(cfg_path)).is_file():
        doc_cfg = yaml.safe_load(pathlib.Path(str(cfg_path)).read_text(encoding="utf-8")) or {}
        owners = (doc_cfg.get("kaneo") or {}).get("expected_owners") or {}
        for pid, meta in owners.items():
            if str((meta or {}).get("project") or "").upper() == proj:
                project_id = str(pid)
                break
    open_fn = opener if opener is not None else urllib.request.urlopen
    url = f"{base_url.rstrip('/')}/api/task/tasks/{project_id}?limit=100&page=1"
    req = urllib.request.Request(url, headers={"x-api-key": api_key})
    try:
        with open_fn(req, timeout=15) as resp:
            doc = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise KaneoCardNotFoundError(f"kaneo card not found: {card_key}") from exc
        if exc.code in (401, 403):
            raise KaneoAuthError(f"kaneo auth error ({exc.code})") from exc
        raise

    data = doc.get("data", doc) if isinstance(doc, dict) else {}
    for col in data.get("columns") or []:
        for t in col.get("tasks") or []:
            if int(t.get("number") or -1) == num:
                tid = str(t.get("id") or "").strip()
                if tid:
                    return tid
    raise KaneoCardNotFoundError(f"kaneo card not found: {card_key}")


def _append_report(report_path: str | pathlib.Path | None, record: dict[str, Any]) -> None:
    if not report_path:
        return
    p = pathlib.Path(str(report_path))
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


async def run_gate_a_activity(
    inp: GateAChecklistInput | dict[str, Any],
    *,
    kaneo_resolver: Callable[[str], str] | None = None,
    kaneo_comment: Callable[[str, str], Any] | None = None,
    report_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Execute Gate A activity with non-retryable fast-fail on unparseable or missing cards."""
    if isinstance(inp, GateAChecklistInput):
        card_key = inp.draft.card_key
        draft_sha = inp.draft.order_sha256 or inp.draft.draft_sha256
        approvals_path = inp.approvals_path
        rep_path = report_path or inp.report_path
    else:
        draft = inp.get("draft") or inp
        card_key = str(draft.get("card_key") or "")
        draft_sha = str(draft.get("order_sha256") or draft.get("draft_sha256") or "")
        approvals_path = str(inp.get("approvals_path") or "")
        rep_path = report_path or inp.get("report_path")

    try:
        validate_card_key(card_key)
    except UnparseableCardIdError as exc:
        rec = {
            "card_key": card_key,
            "draft_sha256": draft_sha,
            "status": "needs_refinement",
            "outcome": "needs_refinement",
            "reason": str(exc),
        }
        _append_report(rep_path, rec)
        return rec

    comment_fn = kaneo_comment if kaneo_comment is not None else _RUNTIME_HOOKS.get("kaneo_comment")
    writer_fn = _RUNTIME_HOOKS.get("approval_writer")

    if kaneo_resolver is not None:
        try:
            kaneo_resolver(card_key)
        except KaneoCardNotFoundError as exc:
            rec = {
                "card_key": card_key,
                "draft_sha256": draft_sha,
                "status": "CARD_MISSING",
                "outcome": "card_missing",
                "reason": str(exc),
            }
            _append_report(rep_path, rec)
            return rec

    if comment_fn is not None:
        try:
            comment_fn(card_key, f"Gate A checked for {card_key} ({draft_sha[:12]})")
        except KaneoCardNotFoundError as exc:
            rec = {
                "card_key": card_key,
                "draft_sha256": draft_sha,
                "status": "CARD_MISSING",
                "outcome": "card_missing",
                "reason": str(exc),
            }
            _append_report(rep_path, rec)
            return rec
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                rec = {
                    "card_key": card_key,
                    "draft_sha256": draft_sha,
                    "status": "CARD_MISSING",
                    "outcome": "card_missing",
                    "reason": f"kaneo HTTP 404 for {card_key}",
                }
                _append_report(rep_path, rec)
                return rec
            raise

    if writer_fn is not None and approvals_path:
        writer_fn(pathlib.Path(approvals_path), card_key, draft_sha)

    rec = {
        "card_key": card_key,
        "draft_sha256": draft_sha,
        "status": "APPROVED",
        "outcome": "approved",
        "reason": "ok",
    }
    _append_report(rep_path, rec)
    return rec
