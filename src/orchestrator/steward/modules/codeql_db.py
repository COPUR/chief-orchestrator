from __future__ import annotations
from .. import core as K
from ._paths import PathCollector


@K.register
class CodeqlDb(PathCollector):
    name = "codeql_db"
    patterns = ("codeql-db", "codeql_databases", "*.codeql-db")
    reason = "CodeQL database"

    def aged_specs(self):
        b = self.rules.get("bundle") or {}
        return [(b["path"], None, int(b.get("keep_latest", 1)), "codeql-bundle-*")] if b.get("path") else []

    def plan_other(self, event, items):
        if event.type == "scanner_db_updated":
            return self.aged()
        return []
