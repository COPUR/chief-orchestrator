"""Collect and size the complete Gate A reviewer input."""
from __future__ import annotations

import hashlib
import math
import re
import tempfile
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import yaml

REVIEW_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar("gate_a_review_context", default=None)

_DOC_SUFFIXES = {".md", ".markdown", ".txt", ".feature", ".yaml", ".yml", ".json"}


def _safe_read(base: Path, relative: str | Path) -> tuple[Path, str] | None:
    """Read a regular document contained in base; refuse traversal and escaping symlinks."""
    rel = Path(str(relative))
    try:
        root = base.expanduser().resolve()
        candidate = (rel if rel.is_absolute() else root / rel).resolve()
        if candidate != root and root not in candidate.parents:
            return None
        if not candidate.is_file():
            return None
        return candidate, candidate.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (ValueError, NotADirectoryError, IsADirectoryError):
        return None


def _find_order(draft: Any, intake_dirs: list[Path]) -> tuple[Path | None, str]:
    wanted = str(draft.order_sha256 or "").lower()
    if not wanted:
        return None, ""
    source = str(getattr(draft, "source_order_path", "") or "")
    if source:
        p = Path(source)
        try:
            data = p.read_bytes()
            if hashlib.sha256(data).hexdigest() == wanted:
                return p, data.decode("utf-8")
        except (OSError, UnicodeError):
            pass
    card_re = re.compile(r"(?im)^Card:\s*" + re.escape(str(draft.card_key)) + r"\s*$")
    for folder in intake_dirs:
        try:
            paths = sorted(folder.glob("*.md")) if folder.is_dir() else []
        except OSError:
            continue
        for p in paths:
            if p.name.endswith(".card.md"):
                continue
            try:
                data = p.read_bytes()
                text = data.decode("utf-8")
            except (OSError, UnicodeError):
                continue
            if card_re.search(text) and hashlib.sha256(data).hexdigest() == wanted:
                return p, text
    return None, ""


def _repo_roots(draft: Any, feed: dict[str, Any]) -> tuple[list[Path], list[Path]]:
    from orchestrator import config as cfg_mod

    family = str(draft.family or draft.card_key.split("-", 1)[0]).upper()
    family = {"ELMS": "LEND"}.get(family, family)
    root = (feed.get("family_repo_roots") or {}).get(family)
    if root and cfg_mod.is_orchestrator_runtime_path(root):
        root = str(cfg_mod.isolated_ba_spec_root(family))
    roots: list[Path] = []
    repo_name = str(draft.target_repo or "").rsplit("/", 1)[-1]
    if root:
        base = Path(root)
        # Satellite repositories live beside the family's main checkout.
        if repo_name and re.fullmatch(r"[A-Za-z0-9_.-]+", repo_name) and repo_name not in (".", ".."):
            sibling = base.parent / repo_name
            if base.name.lower() != repo_name.lower() and sibling.is_dir() and not cfg_mod.is_orchestrator_runtime_path(sibling):
                roots.append(sibling)
        roots.append(base)
    return roots


def collect_review_documents(draft: Any) -> tuple[list[tuple[str, str]], list[str], str]:
    """Return (label, full text) documents, notices, and the source order text."""
    from orchestrator import config as cfg_mod

    feed = cfg_mod.chief_feed_env()
    gate = cfg_mod.gate_a_runtime_env()
    intake_dirs: list[Path] = []
    for value in (gate.get("intake_dir"), feed.get("orders_dir")):
        if value:
            p = Path(value).expanduser()
            if p not in intake_dirs:
                intake_dirs.append(p)

    docs: list[tuple[str, str]] = []
    notices: list[str] = []

    def add(label: str, text: str) -> None:
        if not text:
            return
        for previous_label, previous in docs:
            if text == previous or (len(text.strip()) > 0 and text.strip() in previous):
                # The complete text is already present; point the reviewer to it.
                notices.append(f"{label}: complete content is already included in {previous_label}.")
                return
        docs.append((label, text))

    order_path, order = _find_order(draft, intake_dirs)
    if order_path is not None and order_path.parent not in intake_dirs:
        intake_dirs.insert(0, order_path.parent)
    if order_path is not None:
        intake_dirs.remove(order_path.parent)
        intake_dirs.insert(0, order_path.parent)
    if order:
        add("Order", order)
    elif getattr(draft, "source_order_path", ""):
        notices.append("Order could not be read: the original order revision is unavailable or has changed.")

    card = draft.card_text or ""
    if not card and order_path is not None:
        try:
            found = _safe_read(order_path.parent, order_path.with_suffix(".card.md"))
            if found:
                card = found[1]
        except (OSError, UnicodeError):
            notices.append("Companion card could not be read.")
    if card:
        add("Card", card)

    roots = _repo_roots(draft, feed)

    sources = [order] if order else []
    if card:
        sources.append(card)

    def references(pattern: str, texts: list[str]) -> list[str]:
        out: list[str] = []
        for source in texts:
            for m in re.finditer(pattern, source):
                value = m.group(1).strip()
                if value and value not in out:
                    out.append(value)
        return out

    spec_refs = references(r"(?im)^\s*(?:-\s*)?(?:Spec|Spec file|Specification):\s*(.+)$", sources)
    for value in spec_refs:
        token = value.split()[0].strip("\x60\"' ,;")
        suffix = Path(token).suffix.lower() if len(token) < 512 else ""
        if suffix not in _DOC_SUFFIXES:
            continue
        found_spec = None
        unreadable = False
        for base in [*intake_dirs, *roots]:
            try:
                found_spec = _safe_read(base, token)
            except (OSError, UnicodeError):
                unreadable = True
            if found_spec:
                break
        if found_spec:
            add(f"Specification ({Path(token).name})", found_spec[1])
        else:
            state = "could not be read" if unreadable else "was not found as a separate file"
            notices.append(f"Specification ({Path(token).name}) {state}.")

    features: list[str] = []
    if draft.feature_path:
        features.append(str(draft.feature_path).strip())
    for value in references(r"(?im)^\s*(?:-\s*)?(?:Feature file|Gherkin):\s*(\S+)", sources):
        token = value.strip("\x60\"',;")
        if token and token not in features:
            features.append(token)

    for fp in features:
        found_feature = None
        unreadable = False
        if not fp.endswith(".feature"):
            continue
        for base in roots:
            try:
                found_feature = _safe_read(base, fp)
            except (OSError, UnicodeError):
                unreadable = True
            if found_feature:
                break
        if not found_feature:
            p = Path(fp)
            try:
                if p.is_absolute():
                    # The checklist already accepts absolute feature files.
                    if p.is_file():
                        found_feature = (p, p.read_text(encoding="utf-8"))
                else:
                    for base in intake_dirs:
                        found_feature = _safe_read(base, fp)
                        if found_feature:
                            break
            except (OSError, UnicodeError):
                unreadable = True
            except ValueError:
                found_feature = None
        if found_feature:
            label = fp if not Path(fp).is_absolute() else Path(fp).name
            add(f"Gherkin ({label})", found_feature[1])
        elif unreadable:
            notices.append(f"Gherkin ({Path(fp).name}) could not be read.")
        else:
            label = fp if not Path(fp).is_absolute() else Path(fp).name
            notices.append(
                f"Gherkin ({label}): no separate file exists yet; use any Gherkin included in the order, card or specification."
            )
    return docs, notices, order


def estimate_tokens(text: str) -> int:
    """Conservative token estimate: three ASCII characters per token, one token per non-ASCII byte."""
    data = text.encode("utf-8")
    if data.isascii():
        return math.ceil(len(data) / 3)
    ascii_count = sum(1 for b in data if b < 128)
    return math.ceil(ascii_count / 3) + (len(data) - ascii_count)


_ALIASES = {
    "gemini neon (high)": "gemini-4-neon-high",
    "gemini neon (medium)": "gemini-4-neon-medium",
    "gemini neon (xhigh)": "gemini-4-neon-xhigh",
    "gemini carbon (low)": "gemini-4-carbon-low",
}


def reviewer_routing(role_cfg: Any, draft: Any, order: str = "") -> dict[str, Any]:
    """Obtain a routing decision for the model that will actually review this card."""
    from orchestrator import model_routing as mr

    carried = int(getattr(role_cfg, "context_window", 0) or 0)
    if carried > 0:
        return {
            "context_window": carried,
            "max_output_tokens": int(getattr(role_cfg, "max_output_tokens", 0) or 0),
            "thinking_budget": int(getattr(role_cfg, "thinking_budget", 0) or 0),
            "concrete_model": role_cfg.model,
            "source": "escalated_routing_decision",
        }

    table = mr.load_routing_table()
    bands = list((table.get("band_floors") or {}).keys())
    band = ""
    for source in (order, draft.card_text or ""):
        m = re.search(r"(?im)^\s*(?:-\s*)?Band:\s*(S[1-4])\b", source)
        if m and m.group(1).upper() in bands:
            band = m.group(1).upper()
            break

    model = str(role_cfg.model or "").strip()
    normalized = _ALIASES.get(model.lower(), model)
    matching = [
        p for p in table.get("profiles") or []
        if normalized in (str(p.get("concrete_model") or ""), str(p.get("model") or ""))
        or str(p.get("concrete_model") or "") == model
    ]
    kwargs = dict(
        card_key=draft.card_key,
        family=draft.family,
        role="reviewer",
        prompt_text=draft.card_text or order or draft.card_key,
    )

    ordered = ([band] if band else []) + [b for b in bands if b != band]
    if not ordered:
        raise mr.MissingRoutingDecisionError("routing table has no complexity bands")

    decision = mr.compute_routing_decision(band=ordered[0], **kwargs)
    if not matching:
        # A generic provider configured outside the routing table: use the scored reviewer decision.
        return {**decision, "source": "reviewer_routing_decision"}
    if decision.get("concrete_model") == matching[0].get("concrete_model"):
        return {**decision, "source": "reviewer_routing_decision"}

    profile = matching[0]
    for candidate_band in ordered:
        for failed_rounds in (0, 2):
            if candidate_band == ordered[0] and failed_rounds == 0:
                continue
            candidate = mr.compute_routing_decision(band=candidate_band, failed_rounds=failed_rounds, **kwargs)
            if candidate.get("concrete_model") == profile.get("concrete_model"):
                return {**candidate, "source": "reviewer_routing_decision"}

    # Score a decision restricted to the reviewer model already selected for this review.
    # The effort remains the routed profile's scored effort; no effort default is introduced.
    restricted = {**table, "profiles": [profile]}
    with tempfile.TemporaryDirectory(prefix="gate-a-routing-") as tmp:
        path = Path(tmp) / "routing.yaml"
        path.write_text(yaml.safe_dump(restricted), encoding="utf-8")
        matched_band = band
        if not matched_band:
            tier = str(profile.get("tier") or "")
            idx = mr.tier_rank(tier)
            matched_band = bands[min(max(idx, 0), len(bands) - 1)]
        decision = mr.compute_routing_decision(band=matched_band, routing_table_path=path, **kwargs)
    return {**decision, "source": "reviewer_routing_decision"}


def input_budget(decision: dict[str, Any]) -> int:
    window = int(decision["context_window"])
    if window <= 0:
        raise ValueError("context_window must be > 0")
    reserved = int(decision.get("max_output_tokens") or 0) + int(decision.get("thinking_budget") or 0)
    # Leave room for the provider's own instructions and tool use.
    reserved = max(reserved, window // 5)
    return window - reserved


def render_documents(docs: list[tuple[str, str]]) -> str:
    return "".join(f"\n--- BEGIN {label} ---\n{text}\n--- END {label} ---\n" for label, text in docs)


def split_text(text: str, budget: int) -> list[str]:
    """Losslessly divide text, preferring line boundaries."""
    if budget <= 0:
        raise ValueError("review context budget is too small")
    chunks: list[str] = []
    pos = 0
    while pos < len(text):
        # Binary search for the largest prefix that fits.
        lo, hi = pos + 1, min(len(text), pos + budget * 3 + 3)
        best = pos
        while lo <= hi:
            mid = (lo + hi) // 2
            if estimate_tokens(text[pos:mid]) <= budget:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best == pos:
            raise ValueError("review context budget is too small")
        if best < len(text):
            newline = text.rfind("\n", pos, best)
            if newline >= pos + (best - pos) // 2:
                best = newline + 1
        chunks.append(text[pos:best])
        pos = best
    return chunks


def trim_content(text: str, limit: int) -> tuple[str, dict[str, Any]]:
    """Explicitly trim content; callers must disclose the returned record in prompt and verdict."""
    kept = text[: max(0, limit)]
    return kept, {
        "original_chars": len(text),
        "sent_chars": len(kept),
        "omitted_chars": len(text) - len(kept),
    }


def trim_notice(record: dict[str, Any]) -> str:
    return (
        f"\nNOTICE: REVIEW INPUT TRIMMED. The reviewer received {record['sent_chars']} of "
        f"{record['original_chars']} characters; {record['omitted_chars']} characters were omitted. "
        "Do not treat omitted content as missing from the original card.\n"
    )
