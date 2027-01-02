"""Economics ledger: CI, agent and inference budgets measured per card
(PLT-221 / UC-PLT-105 / PLT-FS-56 / PLT-F150).

Provides:
1. Provider-agnostic append-only per-dispatch ledger (`AppendOnlyEconomicsLedgerStore`) storing role,
   band (`S1`..`S4`), role-configured model alias, effort, duration, attempt number, review rounds,
   first-pass status, token usage (`input`, `output`, `cached`, `total` when reported by the adapter,
   or `"not reported"` without fake estimates when omitted), CI runs, and pushes per PR;
2. Deterministic per-card rollup and budget evaluation (`PerCardEconomicsEngine`) against configured
   push, CI duration, review-round, and per-band token caps (zero model calls);
3. Deduplicated, updatable Kaneo breach comment (`<!-- chief-economics-breach:<CARD_KEY> -->`) and
   nightly local summary grouped by `(band, role)`;
4. Fail-open observability isolation so ledger/storage/comment faults are logged locally and never
   block, delay, or fail an active card dispatch.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

GENESIS_HASH = "0" * 64
NOT_REPORTED = "not reported"
VALID_BANDS = frozenset({"S1", "S2", "S3", "S4"})
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.[A-Za-z]{2,}", re.I)

# Reject hard-coded commercial vendor/model product tokens inside role aliases
VENDOR_NAME_TOKENS_RE = re.compile(r"(?i)\b(?:gpt-[0-9A-Za-z]+|claude|anthropic|openai)\b")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_provider_agnostic_alias(model_alias: str) -> list[str]:
    """Ensure model_alias is a role-based tier alias rather than a hard-coded vendor model name."""
    errs: list[str] = []
    cleaned = model_alias.strip()
    if not cleaned:
        errs.append("MODEL_ALIAS_EMPTY")
    if VENDOR_NAME_TOKENS_RE.search(cleaned):
        errs.append(f"HARDCODED_PROVIDER_MODEL_FORBIDDEN:{cleaned}")
    return errs


@dataclasses.dataclass(frozen=True)
class EconomicsLedgerPolicy:
    enabled: bool
    card_id: str
    push_cap_per_pr: int
    ci_duration_cap_seconds: int
    review_rounds_cap: int
    band_token_caps: Mapping[str, int]
    comment_marker_prefix: str
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "EconomicsLedgerPolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            push_cap_per_pr=int(env_cfg["push_cap_per_pr"]),
            ci_duration_cap_seconds=int(env_cfg["ci_duration_cap_seconds"]),
            review_rounds_cap=int(env_cfg["review_rounds_cap"]),
            band_token_caps={str(k): int(v) for k, v in dict(env_cfg["band_token_caps"]).items()},
            comment_marker_prefix=str(env_cfg["comment_marker_prefix"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class DispatchEconomicsRecord:
    dispatch_id: str
    card_key: str
    role: str
    band: str
    model_alias: str
    effort: str
    duration_seconds: int
    attempt_number: int
    review_rounds: int
    succeeded: bool
    input_tokens: int | None
    output_tokens: int | None
    cached_tokens: int | None
    ci_runs: int
    pushes: int
    ci_duration_seconds: int = 0

    @property
    def first_pass(self) -> bool:
        return bool(self.succeeded and self.attempt_number == 1 and self.review_rounds == 0)

    def formatted_token_usage(self) -> dict[str, int] | str:
        if self.input_tokens is None or self.output_tokens is None:
            return NOT_REPORTED
        inp = int(self.input_tokens)
        out = int(self.output_tokens)
        cac = int(self.cached_tokens or 0)
        return {
            "input": inp,
            "output": out,
            "cached": cac,
            "total": inp + out,
        }

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DispatchEconomicsRecord":
        return cls(
            dispatch_id=str(raw["dispatch_id"]),
            card_key=str(raw["card_key"]),
            role=str(raw["role"]),
            band=str(raw["band"]),
            model_alias=str(raw["model_alias"]),
            effort=str(raw["effort"]),
            duration_seconds=int(raw["duration_seconds"]),
            attempt_number=int(raw["attempt_number"]),
            review_rounds=int(raw["review_rounds"]),
            succeeded=bool(raw["succeeded"]),
            input_tokens=None if raw.get("input_tokens") is None else int(raw["input_tokens"]),
            output_tokens=None if raw.get("output_tokens") is None else int(raw["output_tokens"]),
            cached_tokens=None if raw.get("cached_tokens") is None else int(raw["cached_tokens"]),
            ci_runs=int(raw["ci_runs"]),
            pushes=int(raw["pushes"]),
            ci_duration_seconds=int(raw.get("ci_duration_seconds", 0)),
        )


@dataclasses.dataclass(frozen=True)
class EconomicsRecordOutcome:
    ok: bool
    card_key: str
    dispatch_completed: bool
    ledger_persisted: bool
    duplicate_ignored: bool
    breaches: tuple[str, ...] = ()
    observability_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "card_key": self.card_key,
            "dispatch_completed": self.dispatch_completed,
            "ledger_persisted": self.ledger_persisted,
            "duplicate_ignored": self.duplicate_ignored,
            "breaches": list(self.breaches),
            "observability_error": self.observability_error,
        }


class AppendOnlyEconomicsLedgerStore:
    """Hash-chained append-only JSONL ledger store keyed idempotently by `dispatch_id`."""

    def __init__(self, path: pathlib.Path, *, inject_write_failure: bool = False) -> None:
        self._path = pathlib.Path(path)
        self._inject_write_failure = bool(inject_write_failure)

    def read_all(self) -> list[dict[str, Any]]:
        if not self._path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def append(self, rec: DispatchEconomicsRecord) -> bool:
        """Append record if `dispatch_id` is new; returns False if duplicate."""
        if self._inject_write_failure:
            raise OSError("economics ledger storage unavailable")

        existing = self.read_all()
        for row in existing:
            if row.get("dispatch_id") == rec.dispatch_id:
                return False

        prev_hash = existing[-1]["entry_hash"] if existing else GENESIS_HASH
        entry: dict[str, Any] = {
            "dispatch_id": rec.dispatch_id,
            "card_key": rec.card_key,
            "role": rec.role,
            "band": rec.band,
            "model_alias": rec.model_alias,
            "effort": rec.effort,
            "duration_seconds": rec.duration_seconds,
            "attempt_number": rec.attempt_number,
            "review_rounds": rec.review_rounds,
            "first_pass": rec.first_pass,
            "succeeded": rec.succeeded,
            "token_usage": rec.formatted_token_usage(),
            "ci_runs": rec.ci_runs,
            "pushes": rec.pushes,
            "ci_duration_seconds": rec.ci_duration_seconds,
            "prev_hash": prev_hash,
        }
        entry["entry_hash"] = _sha256_text(_canonical_json(entry))
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(entry) + "\n")
        return True

    def verify_chain(self) -> list[str]:
        if not self._path.is_file():
            return []
        errors: list[str] = []
        expected_prev = GENESIS_HASH
        for idx, raw in enumerate(self._path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                errors.append(f"LEDGER_JSON_CORRUPT:line={idx}")
                continue
            if rec.get("prev_hash") != expected_prev:
                errors.append(f"LEDGER_PREV_HASH_MISMATCH:line={idx}")
            recorded = rec.pop("entry_hash", "")
            computed = _sha256_text(_canonical_json(rec))
            if recorded != computed:
                errors.append(f"LEDGER_ENTRY_HASH_MISMATCH:line={idx}")
            expected_prev = recorded
        return errors


class InMemoryEconomicsCardAdapter:
    """Upsertable Kaneo card comment boundary for deduplicated budget breach alerts."""

    def __init__(self) -> None:
        self.comments: dict[str, list[dict[str, str]]] = {}
        self._seq = 0

    def upsert_comment(self, card_key: str, *, marker: str, body: str) -> str:
        bucket = self.comments.setdefault(card_key, [])
        for existing in bucket:
            if marker in existing["body"]:
                existing["body"] = body
                return existing["id"]
        self._seq += 1
        cid = f"econ-c-{self._seq}"
        bucket.append({"id": cid, "body": body})
        return cid


class PerCardEconomicsEngine:
    """Zero-model-call economics rollup, budget evaluator, nightly summarizer, and fail-open recorder."""

    def __init__(
        self,
        *,
        policy: EconomicsLedgerPolicy,
        store: AppendOnlyEconomicsLedgerStore,
        kaneo: InMemoryEconomicsCardAdapter,
        error_log_path: pathlib.Path,
    ) -> None:
        self.policy = policy
        self._store = store
        self._kaneo = kaneo
        self._error_log_path = pathlib.Path(error_log_path)

    def _log_observability_fault(self, card_key: str, err_msg: str) -> None:
        try:
            self._error_log_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"card_key": card_key, "error": err_msg}
            with self._error_log_path.open("a", encoding="utf-8") as fh:
                fh.write(_canonical_json(payload) + "\n")
        except Exception:
            pass

    def _marker(self, card_key: str) -> str:
        return f"<!-- {self.policy.comment_marker_prefix}:{card_key} -->"

    def _rollup_rows(self, card_key: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        latest = rows[-1]
        total_inp = 0
        total_out = 0
        total_cac = 0
        reported_count = 0
        not_reported_count = 0

        for r in rows:
            tu = r.get("token_usage")
            if isinstance(tu, dict):
                reported_count += 1
                total_inp += int(tu.get("input", 0))
                total_out += int(tu.get("output", 0))
                total_cac += int(tu.get("cached", 0))
            else:
                not_reported_count += 1

        token_summary: dict[str, int] | str
        if reported_count == 0:
            token_summary = NOT_REPORTED
        else:
            token_summary = {
                "input": total_inp,
                "output": total_out,
                "cached": total_cac,
                "total": total_inp + total_out,
            }

        return {
            "card_key": card_key,
            "role": str(latest["role"]),
            "band": str(latest["band"]),
            "model_alias": str(latest["model_alias"]),
            "effort": str(latest["effort"]),
            "duration_seconds": sum(int(r["duration_seconds"]) for r in rows),
            "attempts": max(int(r["attempt_number"]) for r in rows),
            "dispatches": len(rows),
            "review_rounds": max(int(r["review_rounds"]) for r in rows),
            "first_pass": bool(len(rows) == 1 and rows[0].get("first_pass")),
            "ci_runs": sum(int(r["ci_runs"]) for r in rows),
            "pushes": sum(int(r["pushes"]) for r in rows),
            "max_ci_duration_seconds": max(int(r.get("ci_duration_seconds", 0)) for r in rows),
            "token_usage": token_summary,
            "not_reported_dispatches": not_reported_count,
        }

    def rollup_card(self, card_key: str) -> dict[str, Any]:
        rows = [r for r in self._store.read_all() if r.get("card_key") == card_key]
        if not rows:
            return {}
        return self._rollup_rows(card_key, rows)

    def evaluate_breaches(self, rollup: Mapping[str, Any]) -> list[str]:
        breaches: list[str] = []
        pushes = int(rollup.get("pushes", 0))
        if pushes > self.policy.push_cap_per_pr:
            breaches.append(f"PUSH_CAP_BREACHED:{pushes}>{self.policy.push_cap_per_pr}")

        rounds = int(rollup.get("review_rounds", 0))
        if rounds > self.policy.review_rounds_cap:
            breaches.append(f"REVIEW_ROUNDS_CAP_BREACHED:{rounds}>{self.policy.review_rounds_cap}")

        max_ci = int(rollup.get("max_ci_duration_seconds", 0))
        if max_ci > self.policy.ci_duration_cap_seconds:
            breaches.append(f"CI_DURATION_CAP_BREACHED:{max_ci}>{self.policy.ci_duration_cap_seconds}")

        band = str(rollup.get("band", "S2"))
        tok_cap = self.policy.band_token_caps.get(band)
        tu = rollup.get("token_usage")
        if tok_cap is not None and isinstance(tu, Mapping):
            tot = int(tu.get("total", 0))
            if tot > tok_cap:
                breaches.append(f"TOKEN_CAP_BREACHED:{tot}>{tok_cap}")
        return breaches

    def record_dispatch(self, rec: DispatchEconomicsRecord) -> EconomicsRecordOutcome:
        """Record dispatch economics fail-open: logging/storage faults never fail or block the dispatch."""
        if not self.policy.enabled:
            return EconomicsRecordOutcome(
                ok=True,
                card_key=rec.card_key,
                dispatch_completed=True,
                ledger_persisted=False,
                duplicate_ignored=False,
                observability_error="economics_ledger_disabled",
            )

        try:
            alias_errs = validate_provider_agnostic_alias(rec.model_alias)
            if alias_errs:
                raise ValueError(";".join(alias_errs))
            if rec.band not in VALID_BANDS:
                raise ValueError(f"INVALID_BAND:{rec.band}")

            inserted = self._store.append(rec)
            if not inserted:
                return EconomicsRecordOutcome(
                    ok=True,
                    card_key=rec.card_key,
                    dispatch_completed=True,
                    ledger_persisted=False,
                    duplicate_ignored=True,
                )

            rollup = self.rollup_card(rec.card_key)
            breaches = self.evaluate_breaches(rollup)
            if breaches:
                marker = self._marker(rec.card_key)
                body = "\n".join(
                    [
                        marker,
                        f"### Economics Budget Breach — `{rec.card_key}` (`{rec.band}` / `{rec.role}`)",
                        f"- **Model Alias:** `{rec.model_alias}` (`{rec.effort}`)",
                        f"- **Measured:** pushes=`{rollup['pushes']}`, review_rounds=`{rollup['review_rounds']}`, "
                        f"ci_runs=`{rollup['ci_runs']}`, tokens=`{rollup['token_usage']}`",
                        "- **Breached Limits:**",
                        *[f"  - `{b}`" for b in breaches],
                    ]
                )
                self._kaneo.upsert_comment(rec.card_key, marker=marker, body=body)

            return EconomicsRecordOutcome(
                ok=True,
                card_key=rec.card_key,
                dispatch_completed=True,
                ledger_persisted=True,
                duplicate_ignored=False,
                breaches=tuple(breaches),
            )
        except Exception as exc:
            err_str = str(exc)
            self._log_observability_fault(rec.card_key, err_str)
            return EconomicsRecordOutcome(
                ok=True,
                card_key=rec.card_key,
                dispatch_completed=True,
                ledger_persisted=False,
                duplicate_ignored=False,
                observability_error=err_str,
            )

    def build_nightly_summary(self) -> dict[str, Any]:
        rows = self._store.read_all()
        by_card: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by_card.setdefault(str(r["card_key"]), []).append(r)

        buckets: dict[str, dict[str, Any]] = {}
        for r in rows:
            bkey = f"{r['band']}:{r['role']}"
            b = buckets.setdefault(
                bkey,
                {
                    "band": str(r["band"]),
                    "role": str(r["role"]),
                    "dispatches": 0,
                    "cards": 0,
                    "first_pass_cards": 0,
                    "first_pass_rate": 0.0,
                    "retries": 0,
                    "review_rounds": 0,
                    "ci_runs": 0,
                    "pushes": 0,
                    "reported_tokens_total": 0,
                    "not_reported_dispatches": 0,
                    "breached_cards": [],
                },
            )
            b["dispatches"] += 1
            b["ci_runs"] += int(r["ci_runs"])
            b["pushes"] += int(r["pushes"])
            tu = r.get("token_usage")
            if isinstance(tu, Mapping):
                b["reported_tokens_total"] += int(tu.get("total", 0))
            else:
                b["not_reported_dispatches"] += 1

        for card_key, card_rows in sorted(by_card.items()):
            rollup = self._rollup_rows(card_key, card_rows)
            bkey = f"{rollup['band']}:{rollup['role']}"
            b = buckets[bkey]
            b["cards"] += 1
            if rollup["first_pass"]:
                b["first_pass_cards"] += 1
            b["retries"] += max(0, int(rollup["attempts"]) - 1)
            b["review_rounds"] += int(rollup["review_rounds"])
            if self.evaluate_breaches(rollup):
                b["breached_cards"].append(card_key)

        for b in buckets.values():
            b["first_pass_rate"] = round(b["first_pass_cards"] / b["cards"], 4) if b["cards"] > 0 else 0.0

        return {"total_dispatches": len(rows), "by_band_and_role": buckets}


class PerCardEconomicsActivities:
    """Temporal activities wrapping fail-open dispatch economics recording and nightly rollups."""

    def __init__(self, engine: PerCardEconomicsEngine) -> None:
        self._engine = engine

    @activity.defn(name="record_card_dispatch_economics")
    async def record_card_dispatch_economics(self, payload: dict[str, Any]) -> dict[str, Any]:
        rec = DispatchEconomicsRecord.from_dict(payload["record"])
        return self._engine.record_dispatch(rec).to_dict()

    @activity.defn(name="build_nightly_economics_report")
    async def build_nightly_economics_report(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._engine.build_nightly_summary()


@workflow.defn(name="PerCardEconomicsLedgerWorkflow", sandboxed=False)
class PerCardEconomicsLedgerWorkflow:
    """Deterministic Temporal workflow recording per-card economics and building nightly summaries."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=2,
        )
        op = str(payload.get("operation", "record"))
        act_name = (
            "build_nightly_economics_report"
            if op == "nightly_summary"
            else "record_card_dispatch_economics"
        )
        return await workflow.execute_activity(
            act_name,
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=15),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-221",
    "UC-PLT-105",
    "PLT-FS-56",
    "PLT-F150",
    "PerCardEconomicsLedgerWorkflow",
    "not reported",
    "PUSH_CAP_BREACHED",
    "REVIEW_ROUNDS_CAP_BREACHED",
    "CHIEF_ECON_PUSH_CAP_PER_PR",
    "fail-open",
)


def validate_economics_ledger_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-221 adoption dossier completeness, provider-agnosticism, and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    if VENDOR_NAME_TOKENS_RE.search(markdown_text):
        errors.append("provider-agnostic violation: hard-coded vendor model name detected")
    return errors
