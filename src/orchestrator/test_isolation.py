"""Keep test processes from writing the production agent_economics database.

Tests run on the VM can inherit the production ledger settings
(AGENT_ECONOMICS_LEDGER_BACKEND=postgres, AGENT_ECONOMICS_PG_SCHEMA=agent_economics).
The older guard only redirected to JSONL when no backend and no schema were set, so those
inherited settings sent fixture rows into the production routing ledger and wait records.

Under a test process, any write that targets the production schema fails closed unless the
target is a throwaway test schema (agent_economics_t...). Reads stay allowed.
"""

from __future__ import annotations

import re

PRODUCTION_SCHEMA = "agent_economics"
TEST_SCHEMA_RE = re.compile(r"^agent_economics_t[a-z0-9]+$")
_WRITE_RE = re.compile(
    r"\b(insert\s+into|update|delete\s+from|truncate|drop|alter|create)\b",
    re.IGNORECASE,
)


class ProductionDatabaseWriteRefused(RuntimeError):
    """Raised when a test process tries to write the production agent_economics schema."""


def under_test() -> bool:
    """True inside pytest, including subprocesses that inherited the session marker."""
    from . import config as _cfg

    env = _cfg.agent_economics_pg_env()
    if env["under_pytest"] or env["test_session"]:
        return True
    return False


def is_production_schema(schema: str | None) -> bool:
    name = (schema or "").strip() or PRODUCTION_SCHEMA
    return not TEST_SCHEMA_RE.match(name)


def refuse_production_write(schema: str | None, sql: str, *, db: str | None = None) -> None:
    """Fail closed: a test process may not write the production schema."""
    if not under_test():
        return
    if not is_production_schema(schema):
        return
    if db and db.strip() not in ("", "agent_economics"):
        return
    if _WRITE_RE.search(sql or ""):
        raise ProductionDatabaseWriteRefused(
            f"refusing test write to production schema {schema or PRODUCTION_SCHEMA!r}"
        )
