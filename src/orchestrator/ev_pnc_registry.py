"""EV PnC bounded-context repository registry for the CON family.

A newly created EV_PnC_<Context>_* repository must be registered in the same
orchestrator change, before any card or order targets it. See
docs/architecture/ev-pnc-context-registry.md.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

OWNER = "COPUR"
DEFAULT_CON_REPO = "COPUR/EV_PnC_Consent_decision"


def _r(*names: str) -> list[str]:
    return [f"{OWNER}/{name}" for name in names]


def _ctx(default: str | None, *others: str) -> dict[str, Any]:
    repos = _r(default, *others) if default else _r(*others)
    return {"default": repos[0] if default else None, "repos": repos}


DEFAULT_CONTEXTS: dict[str, dict[str, Any]] = {
    "Consent": _ctx(
        "EV_PnC_Consent_registry", "EV_PnC_Consent_decision", "EV_PnC_Consent_contracts",
        "EV_PnC_Consent_testkit", "EV_PnC_Consent_infra", "EV_PnC_Consent_docs",
    ),
    "Invoicing": _ctx("EV_PNC_invoicing"),
    "Navigation": _ctx("EV_PNC_planner"),
    "Payments": _ctx("EV_PNC_payments"),
    "Roaming": _ctx("EV_PNC_ocpi-emsp", "EV_PNC_hub-gateway", "EV_PNC_hub-contracts"),
    "Security": _ctx(None),
    "Telemetry": _ctx("EV_PNC_telemetry", "EV_PNC_pilot-analytics"),
    "Products": _ctx(None),
    "Shared": _ctx(
        "EV_PNC_docs", "EV_PNC_infra", "EV_PNC_infra-modules", "EV_PNC_ocpi-model",
        "EV_PNC_simulator", "EV_PNC_loyalty", "EV_PnC_contracts",
    ),
}

SOURCE_CONTEXTS = {
    "INV": "Invoicing",
    "NAV": "Navigation",
    "PAY": "Payments",
    "ROA": "Roaming",
    "SEC": "Security",
    "TEL": "Telemetry",
    "PRD": "Products",
}

NEW_REPO_RE = re.compile(r"^EV_PnC_([A-Za-z][A-Za-z0-9]*)_([A-Za-z0-9][A-Za-z0-9._-]*)$", re.IGNORECASE)
_FIELD = re.compile(
    r"(?im)^[ \t]*(?:[-*][ \t]+)?(?:\*\*)?(Context|BoundedContext|Repository|Hedef repo|Labels|Etiketler)(?:\*\*)?[ \t]*:[ \t]*(.*?)[ \t]*$"
)
_STANDALONE_LABEL = re.compile(r"(?im)^[ \t]*(?:[-*][ \t]+)?\x60?((?:repo|src):[^ \t\r\n\x60]+)\x60?[ \t]*$")


class ContextResolutionError(ValueError):
    """The card's context or repository cannot be resolved; never fall back silently."""


def is_ev_pnc_repo(name: str) -> bool:
    short = str(name or "").strip().split("/")[-1]
    return short.lower().startswith("ev_pnc_")


def contexts(data: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    section = (data or {}).get("ev_pnc")
    if isinstance(section, dict) and isinstance(section.get("contexts"), dict):
        return section["contexts"]
    return copy.deepcopy(DEFAULT_CONTEXTS)


def all_repos(data: dict[str, Any] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in contexts(data).values():
        if isinstance(entry, dict):
            for repo in entry.get("repos") or []:
                out[str(repo).lower()] = str(repo)
    return out


def _unfenced(text: str) -> str:
    lines = []
    fence = False
    for line in str(text or "").splitlines():
        if line.lstrip().startswith("\x60\x60\x60"):
            fence = not fence
            continue
        if not fence:
            lines.append(line)
    return "\n".join(lines)


def _clean(value: str) -> str:
    return value.strip().strip("\x60").strip()


def metadata(text: str) -> dict[str, Any]:
    body = _unfenced(text)
    ctx: list[str] = []
    repos: list[str] = []
    labels: list[str] = []
    for m in _FIELD.finditer(body):
        key = m.group(1).lower()
        value = m.group(2).strip()
        if key in ("context", "boundedcontext"):
            cleaned = _clean(value)
            # Existing orders also use "Context:" for a prose description.
            # BoundedContext is always a routing field and is never treated as prose.
            if (
                key == "context"
                and len(cleaned.split()) >= 4
                and cleaned.split()[0].lower() not in {k.lower() for k in DEFAULT_CONTEXTS}
            ):
                continue
            ctx.append(cleaned)
        elif key in ("repository", "hedef repo"):
            repos.append(value.split("·", 1)[0].strip())
        else:
            for token in re.split(r"[\s,;]+", value):
                token = token.strip("[]\x60\"'")
                if token:
                    labels.append(token)
    labels.extend(m.group(1) for m in _STANDALONE_LABEL.finditer(body))
    repo_labels = [x[5:] for x in labels if x.lower().startswith("repo:")]
    sources = [x[4:].upper() for x in labels if x.lower().startswith("src:")]
    return {"contexts": ctx, "repositories": repos, "repo_labels": repo_labels, "sources": sources}


def _combine(card: dict[str, Any] | None, text: str) -> dict[str, Any]:
    meta = metadata(text)
    card = card or {}
    for key in ("context", "Context"):
        if card.get(key) not in (None, ""):
            meta["contexts"].append(str(card[key]).strip())
    labels = card.get("labels") or []
    if isinstance(labels, str):
        labels = [labels]
    if isinstance(labels, (list, tuple)):
        for label in labels:
            if isinstance(label, dict):
                label = label.get("name") or label.get("title") or ""
            value = str(label).strip()
            if value.lower().startswith("repo:"):
                meta["repo_labels"].append(value[5:])
            elif value.lower().startswith("src:"):
                meta["sources"].append(value[4:].upper())
    return meta


def _normalize_repo(value: str, known: dict[str, str]) -> str:
    v = _clean(value)
    m = re.match(r"^https://github\.com/([^/]+/[^/#?]+)", v)
    if m:
        v = m.group(1)
    if v.endswith(".git"):
        v = v[:-4]
    if v and "/" not in v:
        v = f"{OWNER}/{v}"
    canonical = known.get(v.lower())
    if not canonical:
        raise ContextResolutionError(f"unregistered_ev_pnc_repo: {v or '(empty)'}; register it before targeting it")
    return canonical


def resolve_text(
    text: str,
    data: dict[str, Any] | None = None,
    *,
    card: dict[str, Any] | None = None,
    companion: str = "",
) -> str | None:
    """Return the resolved repository, or None when the card carries no context routing metadata."""
    meta = _combine(card, text)
    other = metadata(companion) if companion else {"contexts": [], "repositories": [], "repo_labels": [], "sources": []}
    mapping = contexts(data)
    by_name = {str(k).lower(): str(k) for k in mapping}
    known = all_repos(data)

    # Only an enabled repository in the orchestrator configuration can be used.
    if isinstance(data, dict) and isinstance(data.get("ev_pnc"), dict):
        configured = {
            str(r.get("repo") or "").lower()
            for r in data.get("repos") or []
            if isinstance(r, dict) and r.get("enabled", True)
        }
        known = {k: v for k, v in known.items() if k in configured}

    names = list(meta["contexts"]) + list(other["contexts"])
    labels = list(meta["repo_labels"]) + list(other["repo_labels"])
    sources = list(meta["sources"]) + list(other["sources"])

    if any(not n for n in names):
        raise ContextResolutionError("unknown_ev_pnc_context: empty Context")
    canonical_contexts: set[str] = set()
    for n in names:
        if n.lower() not in by_name:
            raise ContextResolutionError(f"unknown_ev_pnc_context: {n}")
        canonical_contexts.add(by_name[n.lower()])

    if not canonical_contexts and not labels:
        # Source labels describe provenance. They route only when no repository is named.
        if not meta["repositories"] and not other["repositories"]:
            inferred = {SOURCE_CONTEXTS[s] for s in sources if s in SOURCE_CONTEXTS}
            if len(inferred) > 1:
                raise ContextResolutionError("conflicting_ev_pnc_contexts: " + ", ".join(sorted(inferred)))
            canonical_contexts.update(inferred)
    if not canonical_contexts and not labels:
        return None
    if len(canonical_contexts) > 1:
        raise ContextResolutionError("conflicting_ev_pnc_contexts: " + ", ".join(sorted(canonical_contexts)))

    selected: set[str] = set()
    for label in labels:
        selected.add(_normalize_repo(label, known))

    explicit = list(meta["repositories"]) or list(other["repositories"])
    for value in explicit:
        tokens = re.findall(r"(?:https://github\.com/)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", value)
        for token in tokens or [value]:
            selected.add(_normalize_repo(token, known))

    if len(selected) > 1:
        raise ContextResolutionError("conflicting_ev_pnc_repositories: " + ", ".join(sorted(selected)))

    if not canonical_contexts:
        return next(iter(selected))

    name = next(iter(canonical_contexts))
    entry = mapping[name]
    members = {str(r).lower() for r in (entry.get("repos") or [])}
    if selected:
        target = next(iter(selected))
        if target.lower() in members:
            return target
        hosts = {str(r).lower() for r in (entry.get("modular_hosts") or [])}
        if target.lower() in hosts:
            return target
        if not members and explicit:
            # A small context may run inside an explicitly chosen, registered host.
            return target
        raise ContextResolutionError(f"ev_pnc_context_mismatch: {name} does not own {target}")

    default = entry.get("default")
    if not default:
        raise ContextResolutionError(
            f"ev_pnc_context_without_repo: {name}; create and register EV_PnC_{name}_service "
            "for its first build card, or name an existing registered modular-monolith host in Repository"
        )
    return _normalize_repo(str(default), known)


def companion_text(order: Path) -> str:
    """Read the companion card of an order or of its debt-enriched dispatch copy."""
    candidates = [order.with_suffix(".card.md")]
    if order.parent.name == ".debt-dispatched":
        stem = order.name
        if stem.endswith(".md"):
            stem = stem[:-3]
        original = stem.rsplit("-", 1)[0]
        candidates.append(order.parent.parent / (original + ".card.md"))
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
    return ""


def registry_errors(data: dict[str, Any], canonical: Iterable[str] | None = None) -> list[str]:
    """Check that every EV PnC repository is registered consistently."""
    errors: list[str] = []
    section = data.get("ev_pnc")
    if not isinstance(section, dict) or not isinstance(section.get("contexts"), dict):
        return ["ev_pnc.contexts is missing"]
    configured: dict[str, dict[str, Any]] = {}
    for r in data.get("repos") or []:
        if isinstance(r, dict) and r.get("repo"):
            configured[str(r["repo"]).lower()] = r

    ctxs = section["contexts"]
    known_names = {str(k).lower(): str(k) for k in ctxs}
    seen: dict[str, str] = {}
    for name, entry in ctxs.items():
        if not isinstance(entry, dict):
            errors.append(f"{name}: invalid context entry")
            continue
        repos = [str(r) for r in entry.get("repos") or []]
        default = entry.get("default")
        if default and default not in repos:
            errors.append(f"{name}: default repository {default} is not listed in the context")
        if not default and repos:
            errors.append(f"{name}: context has repositories but no default")
        for repo in repos:
            key = repo.lower()
            if key in seen:
                errors.append(f"{repo}: listed in both {seen[key]} and {name}")
            seen[key] = str(name)
            m = NEW_REPO_RE.match(repo.split("/")[-1])
            if m and m.group(1).lower() in known_names and known_names[m.group(1).lower()] != name:
                errors.append(f"{repo}: name belongs to {known_names[m.group(1).lower()]}, registered under {name}")
            r = configured.get(key)
            if not r:
                errors.append(f"{repo}: missing from repos")
                continue
            if not r.get("enabled", True):
                errors.append(f"{repo}: disabled in repos")
            prefixes = {str(p).upper() for p in (r.get("gate_a_prefixes") or [])}
            if str(r.get("chief") or "").upper() != "CON" and "CON" not in prefixes:
                errors.append(f"{repo}: not available to CON in Gate A")

    for key, r in configured.items():
        if is_ev_pnc_repo(str(r["repo"])) and key not in seen:
            errors.append(f"{r['repo']}: missing from ev_pnc.contexts")

    for name, entry in ctxs.items():
        if isinstance(entry, dict):
            for host in entry.get("modular_hosts") or []:
                if str(host).lower() not in seen:
                    errors.append(f"{name}: modular host {host} is not registered")

    if canonical is not None:
        canon = {str(r).lower(): str(r) for r in canonical}
        for key in seen:
            if key not in canon:
                errors.append(f"{configured.get(key, {}).get('repo', key)}: missing from Gate A CANONICAL_REPO_MAP")
        for key, repo in canon.items():
            if is_ev_pnc_repo(repo) and key not in seen:
                errors.append(f"{repo}: in Gate A CANONICAL_REPO_MAP but missing from ev_pnc.contexts")
    return errors


def check_new_repository(name: str, data: dict[str, Any], canonical: Iterable[str] | None = None) -> list[str]:
    """Validate a new EV_PnC_<Context>_<part> repository and its registration."""
    full = name if "/" in name else f"{OWNER}/{name}"
    owner, short = full.split("/", 1)
    m = re.fullmatch(r"EV_PnC_([A-Z][A-Za-z0-9]*)_([a-z0-9][a-z0-9-]*)", short)
    shared_contracts = full == f"{OWNER}/EV_PnC_contracts"
    if (owner != OWNER or not m) and not shared_contracts:
        return [f"{full}: new repositories must be named {OWNER}/EV_PnC_<Context>_<part>"]
    context = "Shared" if shared_contracts else m.group(1)
    entry = contexts(data).get(context)
    if not isinstance(entry, dict) or (context == "Shared" and not shared_contracts):
        return [f"{full}: unknown bounded context {context}"]
    errors = []
    if full not in (entry.get("repos") or []):
        errors.append(f"{full}: register in config/orchestrator.yaml ev_pnc.contexts.{context} in the same change")
    if full.lower() not in {str(r.get("repo") or "").lower() for r in data.get("repos") or [] if isinstance(r, dict)}:
        errors.append(f"{full}: register in config/orchestrator.yaml repos in the same change")
    if canonical is not None and full not in set(canonical):
        errors.append(f"{full}: register in Gate A CANONICAL_REPO_MAP in the same change")
    return errors


def github_repositories() -> list[str]:
    helper = Path("/opt/agent-host/bin/gh-app")
    base = [str(helper)] if helper.exists() else ["gh"]
    cmd = base + ["api", "--paginate", f"users/{OWNER}/repos?per_page=100", "--jq", ".[].full_name"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if p.returncode:
        raise RuntimeError("could not list GitHub repositories")
    return [line.strip() for line in p.stdout.splitlines() if line.strip()]


def unregistered(found: Iterable[str], data: dict[str, Any]) -> list[str]:
    known = set(all_repos(data))
    configured = {str(r.get("repo") or "").lower() for r in data.get("repos") or [] if isinstance(r, dict)}
    return sorted(r for r in found if is_ev_pnc_repo(r) and (r.lower() not in known or r.lower() not in configured))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the EV PnC context repository registry.")
    parser.add_argument("--config", default="", help="orchestrator configuration file")
    parser.add_argument("--check-github", action="store_true", help="also find unregistered EV PnC repositories on GitHub")
    parser.add_argument("--new-repo", default="", help="check the registration of a newly created repository")
    args = parser.parse_args(argv)
    from . import config

    data = config.load(args.config, env={}) if args.config else config.cfg()
    from .gate_a_automation import CANONICAL_REPO_MAP

    canonical = CANONICAL_REPO_MAP.get("CON", set())
    errors = registry_errors(data, canonical)
    if args.new_repo:
        errors.extend(check_new_repository(args.new_repo, data, canonical))
    if args.check_github:
        errors.extend(f"{r}: create-time registration missing" for r in unregistered(github_repositories(), data))
    print(json.dumps({"ok": not errors, "errors": list(dict.fromkeys(errors))}, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
