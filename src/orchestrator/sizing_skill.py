"""Provider-agnostic COSMIC/SP sizing policy module, deterministic generator, role resolver, and Gate A validator."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import pathlib
import re
from typing import Any, Sequence

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_SIZING_MODULE = REPO_ROOT / "policies" / "modules" / "sizing.md"
DEFAULT_SKILL_REL_PATH = "skills/sizing/SKILL.md"

ADAPTERS: tuple[str, ...] = (
    "agents-md",
    "gemini-md",
    "claude",
    "cursor",
    "orchestrator-skill",
)

SUPPORTED_ROLES: frozenset[str] = frozenset(
    {
        "chief",
        "business-architect",
        "drafter",
        "subagent_worker",
        "gate_a_checker",
        "gate_b_reviewer",
    }
)


@dataclass(frozen=True)
class PolicyModule:
    front_matter: dict[str, Any]
    body: str


def load_sizing_module(module_path: str | pathlib.Path = DEFAULT_SIZING_MODULE) -> PolicyModule:
    """Parse a YAML front-matter policy module into structured metadata and verbatim markdown body."""
    text = pathlib.Path(module_path).read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise ValueError("policy module must start with YAML front matter")
    parts = text.split("\n---\n", 1)
    if len(parts) != 2:
        raise ValueError("policy module missing closing YAML front matter delimiter")
    fm = yaml.safe_load(parts[0][4:]) or {}
    if not isinstance(fm, dict):
        raise ValueError("policy module front matter must be a YAML mapping")
    return PolicyModule(front_matter=fm, body=parts[1].lstrip("\n"))


def _matches_repo_paths(patterns: Sequence[str], repo_paths: Sequence[str]) -> bool:
    if not patterns or not repo_paths:
        return True
    for rp in repo_paths:
        for pat in patterns:
            if pat in ("**/*", "*") or fnmatch.fnmatch(rp, pat):
                return True
    return False


def resolve_skill_set(
    role: str,
    repo_paths: Sequence[str],
    provider: str = "",
    *,
    module_path: str | pathlib.Path | None = None,
    modules_dir: str | pathlib.Path | None = None,
) -> list[str]:
    """Resolve ordered skill IDs additively across policy modules for a role and repo paths, ignoring provider."""
    _ = provider  # Explicitly provider-agnostic
    if module_path is not None:
        paths_to_load = [pathlib.Path(module_path)]
    else:
        mdir = pathlib.Path(modules_dir) if modules_dir is not None else (REPO_ROOT / "policies" / "modules")
        paths_to_load = sorted(mdir.glob("*.md")) if mdir.is_dir() else [DEFAULT_SIZING_MODULE]

    resolved: list[str] = []
    seen: set[str] = set()
    for mp in paths_to_load:
        mod = load_sizing_module(mp)
        fm = mod.front_matter
        mod_id = str(fm.get("id") or "").strip()
        roles = {str(r).strip() for r in (fm.get("roles") or []) if str(r).strip()}
        patterns = [str(p) for p in (fm.get("paths") or [])]
        always_apply = bool(fm.get("always_apply", False))
        if mod_id and mod_id not in seen and role in roles and (always_apply or _matches_repo_paths(patterns, repo_paths)):
            resolved.append(mod_id)
            seen.add(mod_id)
    return resolved


def _render_skill_md(mod: PolicyModule) -> str:
    name = str(mod.front_matter.get("name") or mod.front_matter.get("id") or "sizing")
    desc = str(mod.front_matter.get("description") or "")
    header = yaml.safe_dump({"name": name, "description": desc}, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{header}\n---\n{mod.body}"


def generate_skill_artifacts(
    *,
    module_path: str | pathlib.Path = DEFAULT_SIZING_MODULE,
    out_root: str | pathlib.Path = REPO_ROOT,
    adapters: Sequence[str] = ADAPTERS,
) -> dict[str, str]:
    """Deterministically emit skills/<id>/SKILL.md and adapter outputs with zero hard-coded model/provider names."""
    mod = load_sizing_module(module_path)
    mod_id = str(mod.front_matter["id"])
    root = pathlib.Path(out_root)
    skill_md = _render_skill_md(mod)
    emitted: dict[str, str] = {}

    adapter_targets = {
        "orchestrator-skill": root / "skills" / mod_id / "SKILL.md",
        "agents-md": root / "generated" / "agents-md" / f"{mod_id}.md",
        "gemini-md": root / "generated" / "gemini-md" / f"{mod_id}.md",
        "claude": root / "generated" / "claude" / f"{mod_id}.md",
        "cursor": root / "generated" / "cursor" / f"{mod_id}.mdc",
    }

    for adapter in adapters:
        if adapter not in adapter_targets:
            raise ValueError(f"unsupported adapter: {adapter}")
        dest = adapter_targets[adapter]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(skill_md, encoding="utf-8")
        emitted[adapter] = str(dest.relative_to(root))
    return emitted


def assemble_card_sizing_context(
    role: str,
    repo_paths: Sequence[str],
    provider: str = "",
    *,
    module_path: str | pathlib.Path = DEFAULT_SIZING_MODULE,
) -> dict[str, Any]:
    """Assemble active skills and COSMIC/SP recording instructions for card-authoring/sizing roles."""
    skills = resolve_skill_set(role, repo_paths, provider=provider, module_path=module_path)
    instructions = (
        "Load skills/sizing/SKILL.md and record card size per COSMIC / ISO 19761: "
        "state total CFP with functional-process E/X/R/W data-movement counts (>= 2 movements per process), "
        "cite COSMIC / ISO 19761 next to the estimate, and if Story Points (SP) are included, "
        "state SP separately and label it as grooming/velocity-only."
    )
    return {
        "role": role,
        "skills": skills,
        "skill_path": DEFAULT_SKILL_REL_PATH,
        "instructions": instructions,
    }


_CFP_RE = re.compile(r"\b\d+\s*CFP\b", re.IGNORECASE)
_COSMIC_CITE_RE = re.compile(r"\b(?:COSMIC|ISO(?:/IEC)?\s*19761)\b", re.IGNORECASE)
_EXRW_TOKEN_RE = re.compile(r"\b\d+\s*[EXRW]\b|\b(?:Entry\s*\(E\)|Exit\s*\(X\)|Read\s*\(R\)|Write\s*\(W\))\b")
_SP_RE = re.compile(r"\b\d+\s*SP\b|\bStory\s+Points?\b", re.IGNORECASE)
_SP_LABEL_RE = re.compile(r"grooming(?:\s*/\s*|\s+and\s+|\s+or\s+)velocity|velocity[- ]only|single[- ]squad", re.IGNORECASE)


def validate_card_sizing_estimate(card_text: str) -> dict[str, Any]:
    """Validate card size conformance against COSMIC / ISO 19761 and SP grooming/velocity-only rules."""
    text = str(card_text or "")
    findings: list[str] = []

    has_cfp = bool(_CFP_RE.search(text))
    has_cite = bool(_COSMIC_CITE_RE.search(text))
    exrw_hits = _EXRW_TOKEN_RE.findall(text)
    has_sp = bool(_SP_RE.search(text))
    has_sp_label = bool(_SP_LABEL_RE.search(text))

    if not has_cfp:
        findings.append("missing COSMIC CFP total (Story Points alone or missing size estimate is non-conforming)")
    if len(exrw_hits) < 2:
        findings.append("missing functional-process E/X/R/W data-movement breakdown (>= 2 movements required)")
    if not has_cite:
        findings.append("missing COSMIC / ISO 19761 method citation")
    if has_sp and not has_sp_label:
        findings.append("Story Points present without separate grooming/velocity-only label")

    return {"ok": len(findings) == 0, "findings": findings}
