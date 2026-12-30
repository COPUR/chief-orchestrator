"""ORCH-12 (UC-ORCH-BACKLOG / ORCH-F-12): Per-endpoint I/O budget test harness.

Provides a reusable integration-test harness for PLT and family chiefs:
  - Loads per-endpoint I/O budgets solely through `orchestrator.config.io_budget_harness_env`
    and a versioned JSON budget file (`policy/io-budgets.json`), never hardcoded in tests.
  - Counts DB queries via a DB-API datasource proxy or ORM statistics hooks, counts file and
    network calls via scoped reversible runtime interceptors, measures wall-clock latency, and
    verifies the test ran against a seeded mid-size dataset.
  - Fails the test (`IoBudgetExceededError`) whenever any budget is exceeded, even when functional
    assertions pass, and formats a CI-friendly table summary.
  - Enforces a PR review check requiring a substantive written justification whenever any budget
    ceiling is raised, a dataset floor is lowered, or an endpoint budget is removed.
"""
from __future__ import annotations

import ast
import builtins
from contextlib import contextmanager
from dataclasses import dataclass
import io
import json
import os
import pathlib
import random
import socket
import sqlite3
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

from . import config as _cfg

_PLACEHOLDER_JUSTIFICATIONS = frozenset({"tbd", "todo", "none", "n/a", "na", "ok", "later", "bump"})
_FAMILIES = ("PLT", "DEN", "CON", "MSF", "OPF", "CBDC", "LEND", "ELMS")


class IoBudgetError(Exception):
    """Base error raised by the per-endpoint I/O budget harness."""


class IoBudgetConfigError(IoBudgetError, ValueError):
    """Raised when a budget declaration or budget file is missing or invalid."""


class IoBudgetExceededError(IoBudgetError, AssertionError):
    """Raised when an endpoint exceeds its declared I/O or latency budget."""


@dataclass(frozen=True)
class EndpointIoBudget:
    """Declared per-endpoint I/O and latency budget on a seeded mid-size dataset."""

    endpoint_id: str
    max_db_queries: int
    max_file_calls: int
    max_network_calls: int
    max_latency_ms: float
    dataset_min_rows: int = 500

    def validate(self) -> None:
        if not str(self.endpoint_id or "").strip():
            raise IoBudgetConfigError("endpoint_id must be non-empty")
        for field_name, val in (
            ("max_db_queries", self.max_db_queries),
            ("max_file_calls", self.max_file_calls),
            ("max_network_calls", self.max_network_calls),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise IoBudgetConfigError(f"{self.endpoint_id}: {field_name} must be a non-negative integer, got {val!r}")
        if isinstance(self.max_latency_ms, bool) or not isinstance(self.max_latency_ms, (int, float)) or float(self.max_latency_ms) <= 0.0:
            raise IoBudgetConfigError(f"{self.endpoint_id}: max_latency_ms must be positive, got {self.max_latency_ms!r}")
        if isinstance(self.dataset_min_rows, bool) or not isinstance(self.dataset_min_rows, int) or self.dataset_min_rows <= 0:
            raise IoBudgetConfigError(f"{self.endpoint_id}: dataset_min_rows must be positive, got {self.dataset_min_rows!r}")


@dataclass(frozen=True)
class IoBudgetResult:
    """Observed per-request I/O and latency counts evaluated against an EndpointIoBudget."""

    endpoint_id: str
    budget: EndpointIoBudget
    db_queries: int
    file_calls: int
    network_calls: int
    latency_ms: float
    seeded_rows: int
    breaches: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return len(self.breaches) == 0


class DatasourceCursorProxy:
    """DB-API cursor proxy counting every SQL statement executed on a cursor."""

    def __init__(self, cursor: Any, record_fn: Callable[[str], None]) -> None:
        self._cursor = cursor
        self._record_fn = record_fn

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        self._record_fn(str(sql))
        return self._cursor.execute(sql, *args, **kwargs)

    def executemany(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        self._record_fn(str(sql))
        return self._cursor.executemany(sql, *args, **kwargs)

    def executescript(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        self._record_fn(str(sql))
        return self._cursor.executescript(sql, *args, **kwargs)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._cursor)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class DatasourceQueryProxy:
    """DB-API connection proxy counting all executed SQL queries for I/O budget assertions."""

    def __init__(self, connection: Any, record_fn: Callable[[str], None]) -> None:
        self._conn = connection
        self._record_fn = record_fn

    def cursor(self, *args: Any, **kwargs: Any) -> DatasourceCursorProxy:
        return DatasourceCursorProxy(self._conn.cursor(*args, **kwargs), self._record_fn)

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> DatasourceCursorProxy:
        self._record_fn(str(sql))
        return DatasourceCursorProxy(self._conn.execute(sql, *args, **kwargs), self._record_fn)

    def executemany(self, sql: str, *args: Any, **kwargs: Any) -> DatasourceCursorProxy:
        self._record_fn(str(sql))
        return DatasourceCursorProxy(self._conn.executemany(sql, *args, **kwargs), self._record_fn)

    def executescript(self, sql: str, *args: Any, **kwargs: Any) -> DatasourceCursorProxy:
        self._record_fn(str(sql))
        return DatasourceCursorProxy(self._conn.executescript(sql, *args, **kwargs), self._record_fn)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def seed_midsize_sqlite_dataset(
    conn: sqlite3.Connection,
    *,
    rows: int = 1000,
    seed: int = 42,
) -> int:
    """Seed a deterministic mid-size synthetic dataset (orders + child items, skewed hot keys, zero PII)."""
    if rows <= 0:
        raise IoBudgetConfigError(f"rows must be positive, got {rows}")
    rng = random.Random(seed)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id INTEGER PRIMARY KEY,
            family TEXT NOT NULL,
            status TEXT NOT NULL,
            amount_cents INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_orders_family_order ON orders(family, order_id);
        CREATE TABLE IF NOT EXISTS order_items (
            item_id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            sku TEXT NOT NULL,
            qty INTEGER NOT NULL,
            FOREIGN KEY(order_id) REFERENCES orders(order_id)
        );
        CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id);
        """
    )
    order_batch = []
    item_batch = []
    for oid in range(1, rows + 1):
        # Realistic skewed distribution: 45% hot key ("PLT"), remainder spread across families
        fam = "PLT" if rng.random() < 0.45 else rng.choice(_FAMILIES)
        status = "VERIFIED" if oid % 5 else "PENDING"
        amount = rng.randint(500, 250_000)
        order_batch.append((oid, fam, status, amount))
        for j in range(1, (oid % 3) + 2):
            item_batch.append((oid, f"SKU-{fam}-{j:02d}", j))
    conn.executemany("INSERT INTO orders(order_id, family, status, amount_cents) VALUES (?, ?, ?, ?)", order_batch)
    conn.executemany("INSERT INTO order_items(order_id, sku, qty) VALUES (?, ?, ?)", item_batch)
    conn.commit()
    return rows


def _parse_budget_mapping(raw_doc: Any, *, default_min_rows: int) -> dict[str, EndpointIoBudget]:
    if not isinstance(raw_doc, Mapping):
        raise IoBudgetConfigError("budget document must be a JSON object")
    endpoints = raw_doc.get("endpoints")
    if not isinstance(endpoints, Mapping):
        raise IoBudgetConfigError("budget document must define an 'endpoints' object")
    parsed: dict[str, EndpointIoBudget] = {}
    for ep_id, spec in endpoints.items():
        if not isinstance(spec, Mapping):
            raise IoBudgetConfigError(f"endpoint {ep_id!r} spec must be an object")
        try:
            budget = EndpointIoBudget(
                endpoint_id=str(ep_id),
                max_db_queries=spec["max_db_queries"],
                max_file_calls=spec["max_file_calls"],
                max_network_calls=spec["max_network_calls"],
                max_latency_ms=float(spec["max_latency_ms"]),
                dataset_min_rows=int(spec.get("dataset_min_rows", default_min_rows)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise IoBudgetConfigError(f"invalid budget spec for {ep_id!r}: {exc}") from exc
        budget.validate()
        parsed[budget.endpoint_id] = budget
    return parsed


def load_endpoint_budgets(
    budgets_path: str | pathlib.Path | None = None,
    *,
    env: dict[str, str] | None = None,
) -> dict[str, EndpointIoBudget]:
    """Load and validate declared endpoint I/O budgets via the single config loader and versioned file."""
    settings = _cfg.io_budget_harness_env(env=env)
    path = pathlib.Path(budgets_path) if budgets_path is not None else pathlib.Path(settings["budgets_file"])
    if not path.is_file():
        raise IoBudgetConfigError(f"budget file not found: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IoBudgetConfigError(f"failed to parse budget file {path}: {exc}") from exc
    return _parse_budget_mapping(doc, default_min_rows=int(settings["default_dataset_min_rows"]))


def get_endpoint_budget(
    endpoint_id: str,
    *,
    budgets_path: str | pathlib.Path | None = None,
    env: dict[str, str] | None = None,
) -> EndpointIoBudget:
    """Resolve one endpoint's declared I/O budget; fail closed if undeclared."""
    budgets = load_endpoint_budgets(budgets_path=budgets_path, env=env)
    key = str(endpoint_id or "").strip()
    if key not in budgets:
        raise IoBudgetConfigError(f"undeclared endpoint I/O budget: {key!r}")
    return budgets[key]


class IoBudgetSession:
    """Active per-request I/O measurement session tracking DB, file, network, and latency counts."""

    def __init__(
        self,
        budget: EndpointIoBudget,
        *,
        db_connection: Any | None = None,
        seeded_rows: int = 0,
    ) -> None:
        budget.validate()
        self.budget = budget
        self.seeded_rows = int(seeded_rows)
        self.queries: list[str] = []
        self._orm_queries = 0
        self._file_calls = 0
        self._network_calls = 0
        self.db = DatasourceQueryProxy(db_connection, self.record_db_query) if db_connection is not None else None
        self.result: IoBudgetResult | None = None

    def record_db_query(self, sql: str = "<query>") -> None:
        self.queries.append(sql)

    def record_orm_stats(self, *, query_count: int) -> None:
        if query_count < 0:
            raise IoBudgetConfigError("ORM query_count must be non-negative")
        self._orm_queries += int(query_count)

    def record_file_call(self) -> None:
        self._file_calls += 1

    def record_network_call(self) -> None:
        self._network_calls += 1

    def finalize(self, *, latency_ms: float) -> IoBudgetResult:
        total_db = len(self.queries) + self._orm_queries
        breaches: list[str] = []
        if self.seeded_rows < self.budget.dataset_min_rows:
            breaches.append(f"seeded_rows: {self.seeded_rows} < required {self.budget.dataset_min_rows}")
        if total_db > self.budget.max_db_queries:
            breaches.append(f"db_queries: {total_db} > budget {self.budget.max_db_queries}")
        if self._file_calls > self.budget.max_file_calls:
            breaches.append(f"file_calls: {self._file_calls} > budget {self.budget.max_file_calls}")
        if self._network_calls > self.budget.max_network_calls:
            breaches.append(f"network_calls: {self._network_calls} > budget {self.budget.max_network_calls}")
        if latency_ms > self.budget.max_latency_ms:
            breaches.append(f"latency_ms: {latency_ms:.2f} > budget {self.budget.max_latency_ms:.2f}")

        self.result = IoBudgetResult(
            endpoint_id=self.budget.endpoint_id,
            budget=self.budget,
            db_queries=total_db,
            file_calls=self._file_calls,
            network_calls=self._network_calls,
            latency_ms=round(latency_ms, 3),
            seeded_rows=self.seeded_rows,
            breaches=tuple(breaches),
        )
        return self.result


@contextmanager
def measure_endpoint_io(
    budget: EndpointIoBudget,
    *,
    db_connection: Any | None = None,
    seeded_rows: int = 0,
    clock: Callable[[], float] | None = None,
    enforce: bool = True,
) -> Iterator[IoBudgetSession]:
    """Execute an endpoint integration block under DB, file, network, and latency instrumentation."""
    session = IoBudgetSession(budget, db_connection=db_connection, seeded_rows=seeded_rows)
    timer = clock or time.perf_counter

    orig_builtin_open = builtins.open
    orig_io_open = io.open
    orig_listdir = os.listdir
    orig_scandir = os.scandir
    orig_connect = socket.socket.connect

    def _tracked_open(*args: Any, **kwargs: Any) -> Any:
        session.record_file_call()
        return orig_builtin_open(*args, **kwargs)

    def _tracked_listdir(*args: Any, **kwargs: Any) -> Any:
        session.record_file_call()
        return orig_listdir(*args, **kwargs)

    def _tracked_scandir(*args: Any, **kwargs: Any) -> Any:
        session.record_file_call()
        return orig_scandir(*args, **kwargs)

    def _tracked_connect(sock_self: socket.socket, address: Any) -> Any:
        session.record_network_call()
        return orig_connect(sock_self, address)

    builtins.open = _tracked_open  # type: ignore[assignment]
    io.open = _tracked_open  # type: ignore[assignment]
    os.listdir = _tracked_listdir  # type: ignore[assignment]
    os.scandir = _tracked_scandir  # type: ignore[assignment]
    socket.socket.connect = _tracked_connect  # type: ignore[assignment]

    t0 = timer()
    body_exc: BaseException | None = None
    try:
        yield session
    except BaseException as exc:
        body_exc = exc
        raise
    finally:
        t1 = timer()
        builtins.open = orig_builtin_open  # type: ignore[assignment]
        io.open = orig_io_open  # type: ignore[assignment]
        os.listdir = orig_listdir  # type: ignore[assignment]
        os.scandir = orig_scandir  # type: ignore[assignment]
        socket.socket.connect = orig_connect  # type: ignore[assignment]
        res = session.finalize(latency_ms=max(0.0, (t1 - t0) * 1000.0))
        if body_exc is None and enforce and not res.passed:
            raise IoBudgetExceededError(
                f"I/O budget exceeded for {budget.endpoint_id}: {'; '.join(res.breaches)}"
            )


def scan_tests_for_hardcoded_budgets(test_paths: Sequence[str | pathlib.Path]) -> list[dict[str, Any]]:
    """Detect integration test files that hardcode EndpointIoBudget(...) literals instead of loading via config/file."""
    findings: list[dict[str, Any]] = []
    for item in test_paths:
        p = pathlib.Path(item)
        if not p.is_file():
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn_name = ""
            if isinstance(node.func, ast.Name):
                fn_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr
            if fn_name == "EndpointIoBudget":
                findings.append(
                    {
                        "file": str(p),
                        "line": getattr(node, "lineno", 1),
                        "detail": "Hardcoded EndpointIoBudget literal in test; use get_endpoint_budget() / policy/io-budgets.json",
                    }
                )
    return findings


def _extract_justification(text: str, token: str, min_chars: int) -> str | None:
    low_token = token.lower()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith(low_token):
            explanation = stripped[len(token) :].strip()
            if len(explanation) >= min_chars and explanation.lower() not in _PLACEHOLDER_JUSTIFICATIONS:
                return explanation
    return None


def verify_budget_change_justification(
    base_budgets: Mapping[str, EndpointIoBudget],
    head_budgets: Mapping[str, EndpointIoBudget],
    *,
    pr_body: str = "",
    commit_messages: Sequence[str] = (),
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Reject PRs that raise an I/O budget ceiling, lower dataset_min_rows, or delete a budget without written justification."""
    settings = _cfg.io_budget_harness_env(env=env)
    token = str(settings["justification_token"])
    min_chars = int(settings["min_justification_chars"])

    raised: list[str] = []
    removed: list[str] = []
    for ep_id, base_b in sorted(base_budgets.items()):
        head_b = head_budgets.get(ep_id)
        if head_b is None:
            removed.append(ep_id)
            continue
        for attr in ("max_db_queries", "max_file_calls", "max_network_calls", "max_latency_ms"):
            old_v = getattr(base_b, attr)
            new_v = getattr(head_b, attr)
            if new_v > old_v:
                raised.append(f"{ep_id}.{attr}: {old_v} -> {new_v}")
        if head_b.dataset_min_rows < base_b.dataset_min_rows:
            raised.append(f"{ep_id}.dataset_min_rows lowered: {base_b.dataset_min_rows} -> {head_b.dataset_min_rows}")

    if not raised and not removed:
        return {
            "approved": True,
            "raised_budgets": [],
            "removed_budgets": [],
            "justification": "",
            "reason": "No I/O budgets raised or weakened.",
        }

    combined_text = "\n".join([pr_body, *commit_messages])
    explanation = _extract_justification(combined_text, token, min_chars)
    if explanation is None:
        return {
            "approved": False,
            "raised_budgets": raised,
            "removed_budgets": removed,
            "justification": "",
            "reason": f"Budget ceiling raised or removed without valid written justification ({token} <reason >= {min_chars} chars>).",
        }
    return {
        "approved": True,
        "raised_budgets": raised,
        "removed_budgets": removed,
        "justification": explanation,
        "reason": "Budget increase includes written justification.",
    }


def verify_budget_file_diff(
    base_json_text: str,
    head_json_text: str,
    *,
    pr_body: str = "",
    commit_messages: Sequence[str] = (),
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Parse base and head budget JSON documents and enforce the PR budget-increase justification gate."""
    settings = _cfg.io_budget_harness_env(env=env)
    default_rows = int(settings["default_dataset_min_rows"])
    try:
        base_doc = json.loads(base_json_text)
        head_doc = json.loads(head_json_text)
    except json.JSONDecodeError as exc:
        raise IoBudgetConfigError(f"invalid budget JSON in diff: {exc}") from exc
    base_map = _parse_budget_mapping(base_doc, default_min_rows=default_rows)
    head_map = _parse_budget_mapping(head_doc, default_min_rows=default_rows)
    return verify_budget_change_justification(
        base_map,
        head_map,
        pr_body=pr_body,
        commit_messages=commit_messages,
        env=env,
    )


def format_ci_report(results: Sequence[IoBudgetResult]) -> str:
    """Render observed vs budgeted per-endpoint I/O counts for CI logs."""
    lines = [
        "=== Per-Endpoint I/O Budget Report ===",
        "Endpoint | Seeded Rows | DB Queries | File Calls | Net Calls | Latency (ms) | Verdict",
        "-" * 92,
    ]
    for r in results:
        verdict = "PASS" if r.passed else f"FAIL ({'; '.join(r.breaches)})"
        lines.append(
            f"{r.endpoint_id} | {r.seeded_rows} (>={r.budget.dataset_min_rows}) | "
            f"{r.db_queries}/{r.budget.max_db_queries} | "
            f"{r.file_calls}/{r.budget.max_file_calls} | "
            f"{r.network_calls}/{r.budget.max_network_calls} | "
            f"{r.latency_ms:.2f}/{r.budget.max_latency_ms:.2f} | {verdict}"
        )
    return "\n".join(lines)
