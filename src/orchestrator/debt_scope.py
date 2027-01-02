"""Scope Gate B debt to the card, pull request or repository it concerns."""
from __future__ import annotations

import json
import os
import pathlib
import re
import tempfile
from typing import Any, Iterable, Mapping

CARD_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z]+)*-[0-9]+$")
URL_RE = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/pull/([1-9][0-9]*)", re.I)
PR_REF_RE = re.compile(r"^(?P<repo>[^#\s]+/[^#\s]+)#(?P<num>[1-9][0-9]*)$")
_CACHE: dict[str, tuple[tuple[int, int, int], Any]] = {}


def read_text(path: Any) -> str:
    try:
        return pathlib.Path(os.path.expanduser(str(path))).read_text(encoding="utf-8", errors="replace") if path else ""
    except OSError:
        return ""


def _top(text: str) -> str:
    top = str(text or "").replace("\r", "").split("\n\n", 1)[0]
    first, sep, rest = top.partition("\n")
    if first.startswith("ORDERS") and " | " in first:
        first = first.replace(" | ", "\n")
    return first + sep + rest


def header(text: str, name: str) -> str:
    m = re.search(r"(?im)^" + re.escape(name) + r":[ \t]*(\S+)", _top(text))
    return m.group(1).strip() if m else ""


def parse_pr(value: Any) -> tuple[str, int] | None:
    s = str(value or "").strip()
    m = PR_REF_RE.match(s)
    if m:
        return m.group("repo").lower(), int(m.group("num"))
    u = URL_RE.fullmatch(s.rstrip("/"))
    if u:
        return u.group(1).lower(), int(u.group(2))
    return None


def _cached(path: pathlib.Path, loader: Any, default: Any) -> Any:
    try:
        st = path.stat()
    except OSError:
        return default
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = _CACHE.get(str(path))
    if hit and hit[0] == sig:
        return hit[1]
    try:
        value = loader(path)
    except (OSError, ValueError, TypeError, AttributeError):
        return default
    _CACHE[str(path)] = (sig, value)
    return value


def write_json(path: pathlib.Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + "-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def projects_of(cfg: Mapping[str, Any]) -> set[str]:
    k = cfg.get("kaneo") or {}
    return {str(o.get("project") or "").upper() for o in (k.get("expected_owners") or {}).values()
            if isinstance(o, Mapping) and o.get("project")}


def infer_card(pr: Mapping[str, Any], projects: Iterable[str]) -> str:
    """Infer one card from the branch, then the title. Ambiguous references are ignored."""
    explicit = str(pr.get("card_key") or "").strip().upper()
    if CARD_RE.match(explicit):
        return explicit
    names = sorted({str(p).upper() for p in projects if p}, key=len, reverse=True)
    if not names:
        return ""
    pat = re.compile(r"(?<![A-Z0-9])(" + "|".join(re.escape(n) for n in names) + r")[-_]([1-9][0-9]*)(?![0-9])")
    for field in ("headRefName", "head_ref", "title"):
        value = str(pr.get(field) or "").upper()
        if field == "title" and value.startswith("REVERT"):
            return ""
        if field != "title" and value.startswith("DEPENDABOT"):
            return ""
        found = {f"{m.group(1)}-{int(m.group(2))}" for m in pat.finditer(value)}
        if len(found) == 1:
            return next(iter(found))
        if len(found) > 1:
            return ""
    return ""


def links_path() -> pathlib.Path:
    from . import config as C
    return pathlib.Path(C.gate_b_prod_env()["ledger_path"]).parent / "pr-card-links.json"


def load_saved_links() -> dict[str, str]:
    def load(p: pathlib.Path) -> dict[str, str]:
        d = json.loads(p.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    return dict(_cached(links_path(), load, {}))


def save_links(pr_cards: Mapping[str, str]) -> None:
    current = load_saved_links()
    merged = {**current, **{k: v for k, v in pr_cards.items() if v}}
    if merged != current:
        write_json(links_path(), merged)


def dispatch_links(records: Iterable[Any]) -> dict[tuple[str, int], set[str]]:
    out: dict[tuple[str, int], set[str]] = {}
    for d in records:
        if not isinstance(d, Mapping):
            continue
        card = str(d.get("card_key") or "").strip().upper()
        result = d.get("result")
        s = result.get("structured_output") if isinstance(result, Mapping) else None
        if not card or not isinstance(s, Mapping):
            continue
        reported = str(s.get("card") or card).strip().upper()
        ref = parse_pr(s.get("pr_url"))
        if ref and reported == card:
            out.setdefault(ref, set()).add(card)
    return out


def _load_dispatch_index(p: pathlib.Path) -> dict[tuple[str, int], set[str]]:
    d = json.loads(p.read_text(encoding="utf-8"))
    return dispatch_links(d.values()) if isinstance(d, dict) else {}


def known_links() -> dict[tuple[str, int], set[str]]:
    """Compact, cached index of which cards own which PRs."""
    from . import test_isolation
    if test_isolation.under_test():
        return {}
    from . import config as C
    from . import vm_dispatch as V

    out: dict[tuple[str, int], set[str]] = {}
    try:
        cfg = C.cfg()
        vm = cfg.get("vm_dispatch") or {}
        p = V._resolve_state_file(str(vm.get("state_file") or "var/vm_dispatch/idempotency.json"))
        for ref, cards in _cached(p, _load_dispatch_index, {}).items():
            out.setdefault(ref, set()).update(cards)
        for key, card in load_saved_links().items():
            ref = parse_pr(key)
            if ref:
                out.setdefault(ref, set()).add(card.upper())
    except Exception:  # explicit order and debt links still apply
        import logging
        logging.getLogger(__name__).warning("could not read card/PR links for debt scoping", exc_info=True)
    return out


class DebtScope:
    """Evaluate debt against one card or order."""

    def __init__(self, *, repo: str = "", card: str = "", order: Mapping[str, Any] | None = None,
                 text: str | None = None, prs: Iterable[int] = ()) -> None:
        o = order or {}
        if text is None:
            text = read_text(o.get("order_path"))
            if not o.get("repo") and not text and o.get("source_order_path"):
                text = read_text(o.get("source_order_path"))
        self.card = str(card or o.get("card_key") or header(text, "Card")).strip().upper()
        self.repo = str(repo or o.get("repo") or o.get("repository") or header(text, "Repository")).strip().lower()
        self.prs: set[tuple[str, int]] = set()
        for n in prs:
            if self.repo:
                self.prs.add((self.repo, int(n)))
        top = _top(text)
        for m in re.finditer(r"(?im)^(?:ReworkPr|PR|PullRequest|PrUrl|PRUrl):[ \t]*(\S+)[ \t]*$", top):
            val = m.group(1)
            if val.isdigit() and self.repo:
                self.prs.add((self.repo, int(val)))
            else:
                ref = parse_pr(val)
                if ref:
                    self.prs.add(ref)
        for k in ("pr_url",):
            ref = parse_pr(o.get(k))
            if ref:
                self.prs.add(ref)
        raw_num = o.get("pr_number")
        if self.repo and str(raw_num or "").isdigit():
            self.prs.add((self.repo, int(raw_num)))
        self._index: dict[tuple[str, int], set[str]] | None = None

    def matches(self, debt: Mapping[str, Any]) -> bool:
        if str(debt.get("gate") or "").strip().lower() != "gate_b":
            return True
        ref = parse_pr(debt.get("src_ref"))
        debt_repo = (ref[0] if ref else str(debt.get("repo") or "").strip().lower())
        legacy = re.fullmatch(r"(?i)PR#([1-9][0-9]*)", str(debt.get("src_ref") or "").strip())
        if ref is None and legacy:
            ref = (debt_repo, int(legacy.group(1)))
        if ref is not None:
            if ref in self.prs:
                return True
            if self.repo and debt_repo != self.repo:
                return False
            if not self.card:
                return False
            if str(debt.get("card_key") or "").strip().upper() == self.card:
                return True
            if self._index is None:
                self._index = known_links()
            return self.card in self._index.get(ref, set())
        if debt_repo:
            return bool(self.repo) and debt_repo == self.repo
        return bool(self.card) and str(debt.get("card_key") or "").strip().upper() == self.card

    def filter(self, debts: Iterable[Any]) -> list[Any]:
        return [d for d in debts if self.matches(d)]
