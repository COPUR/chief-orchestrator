"""Isolated provider transport adapters for Gate A roles (shell=False, bounded timeout, fail-closed)."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from orchestrator.gate_a_automation import (
    AdapterRegistry,
    CardDraft,
    RepoRegistry,
    RoleModelConfig,
    StubProviderAdapter,
    evaluate_checklist_gaps,
)

CommandRunner = Callable[[list[str], str, int], tuple[int, str, str]]


def _default_subprocess_runner(cmd: list[str], prompt: str, timeout_s: int) -> tuple[int, str, str]:
    try:
        # Never run provider agents in the live orchestrator checkout inherited from systemd.
        with tempfile.TemporaryDirectory(prefix="gate-a-provider-") as scratch:
            proc = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=timeout_s,
                shell=False,
                check=False,
                cwd=scratch,
            )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


class PaceWaitError(RuntimeError):
    """The RED pace bucket cannot afford this provider call yet; retry later (not an infra failure)."""


_TIER_BY_MODEL_WORD = (("xhigh", "T4"), ("high", "T3"), ("medium", "T2"), ("low", "T1"))


def pace_tier_for(role_cfg: RoleModelConfig) -> str:
    """Pace tier of a Gate A role from its configured model/effort (no default: unknown -> T3)."""
    text = f"{role_cfg.model} {role_cfg.effort}".lower()
    for word, tier in _TIER_BY_MODEL_WORD:
        if word in text:
            return tier
    return "T3"


def charge_gate_a_launch(role_cfg: RoleModelConfig, draft: CardDraft) -> None:
    """Charge a Gate A provider call to the RED pace bucket; raise PaceWaitError when it must wait."""
    if str(getattr(role_cfg, "provider", "") or "").lower() != "agy":
        return
    from orchestrator import quota_pace as _qp

    family = str(getattr(draft, "family", "") or str(draft.card_key).split("-", 1)[0]).upper()
    verdict = _qp.charge_launch(
        family=f"GATE-A-{family}",
        card_key=str(draft.card_key),
        tier=pace_tier_for(role_cfg),
        source="gate_a",
    )
    if verdict.get("wait"):
        raise PaceWaitError(str(verdict.get("reason") or "pace_wait"))


def _draft_workspace_context(draft: CardDraft) -> tuple[str, str]:
    """Return the family workspace for Gate A and a guardrail appended to provider prompts."""
    from orchestrator import config as cfg_mod

    family = str(draft.family or draft.card_key.split("-", 1)[0]).upper()
    family = {"ELMS": "LEND"}.get(family, family)
    env = cfg_mod.chief_feed_env()
    root = (env.get("family_repo_roots") or {}).get(family)
    if root and cfg_mod.is_orchestrator_runtime_path(root):
        root = str(cfg_mod.isolated_ba_spec_root(family))
    if not root:
        return "", " Do not modify the orchestrator runtime."
    target = str(Path(root) / draft.feature_path) if draft.feature_path else str(root)
    return target, (
        f" Family workspace: {root}. Target feature: {target}."
        " Do not write to the orchestrator runtime checkout."
    )


class SubprocessProviderAdapter:
    """Executes a configured provider CLI with shell=False and fail-closed JSON verdict parsing."""

    def __init__(
        self,
        *,
        command_template: list[str],
        timeout_s: int = 120,
        runner: CommandRunner | None = None,
        repo_registry: Any = None,
        review_trim_chars: int | None = None,
    ) -> None:
        if not command_template:
            raise ValueError("command_template must be configured")
        self._cmd_template = list(command_template)
        self._timeout_s = min(int(timeout_s), 240)
        self._runner = runner or _default_subprocess_runner
        self._repo_registry = repo_registry
        self._review_trim_chars = review_trim_chars

    def _build_cmd(self, role_cfg: RoleModelConfig) -> list[str]:
        return [
            part.replace("{provider}", role_cfg.provider)
            .replace("{model}", role_cfg.model)
            .replace("{effort}", role_cfg.effort)
            for part in self._cmd_template
        ]

    def run_checklist(self, role_cfg: RoleModelConfig, draft: CardDraft) -> list[str]:
        gaps = evaluate_checklist_gaps(draft, repo_registry=self._repo_registry)
        target_feature, workspace_context = _draft_workspace_context(draft)
        if "missing_gherkin_feature" in gaps and target_feature:
            from orchestrator.gate_a_automation import _is_valid_repo_relative_feature
            if _is_valid_repo_relative_feature(draft.feature_path) and Path(target_feature).is_file():
                gaps.remove("missing_gherkin_feature")
        from orchestrator import gate_a_review_context as RC

        try:
            docs, notices, order = RC.collect_review_documents(draft)
            decision = RC.reviewer_routing(role_cfg, draft, order)
            budget = RC.input_budget(decision)
        except (OSError, ValueError, RuntimeError, KeyError):
            return gaps + ["provider_unavailable: reviewer context or routing decision unavailable"]

        content = RC.render_documents(docs)
        metadata: dict[str, Any] = {
            "context_window": int(decision["context_window"]),
            "input_budget_tokens": budget,
            "routing_source": decision.get("source", ""),
            "documents": [{"name": label, "chars": len(text)} for label, text in docs],
            "sections": 1,
            "trimmed": False,
        }
        unreadable = [n for n in notices if "could not be read" in n]
        if unreadable:
            metadata["unreadable"] = unreadable
        holder = RC.REVIEW_CONTEXT.get()
        if holder is not None:
            holder.clear()
            holder.update(metadata)

        def record(update: dict[str, Any]) -> None:
            metadata.update(update)
            if holder is not None:
                holder.clear()
                holder.update(metadata)

        note_text = ("\n" + "\n".join(notices) + "\n") if notices else ""

        def make_prompt(body: str, section: str = "", disclosure: str = "") -> str:
            return (
                f"Role: gate_a_checker. Evaluate card {draft.card_key} ({draft.target_repo}). "
                f"Context: {body} "
                f"{section}{disclosure}{note_text}"
                'Return strict JSON: {"gaps": ["..."]}.'
            ) + workspace_context

        disclosure = ""
        if self._review_trim_chars is not None and len(content) > self._review_trim_chars:
            content, trimmed = RC.trim_content(content, self._review_trim_chars)
            disclosure = RC.trim_notice(trimmed)
            record({"trimmed": True, "trim": trimmed})

        prompt = make_prompt(content, disclosure=disclosure)
        prompts = [prompt]
        if RC.estimate_tokens(prompt) > budget:
            empty_overhead = RC.estimate_tokens(make_prompt("", section=(
                "\nThis is section 999999 of 999999 of one review. The complete content is divided across "
                "consecutive sections; do not report content as missing merely because this section ends.\n"
            ), disclosure=disclosure))
            part_budget = budget - empty_overhead - 16
            try:
                parts = RC.split_text(content, part_budget)
            except ValueError:
                return gaps + ["provider_unavailable: reviewer context window cannot fit the review prompt"]
            prompts = []
            for i, part in enumerate(parts, 1):
                section = (
                    f"\nThis is section {i} of {len(parts)} of one review. The complete content is divided across "
                    "consecutive sections; do not report content as missing merely because this section ends.\n"
                )
                prompts.append(make_prompt(part, section=section, disclosure=disclosure))
            if any(RC.estimate_tokens(p) > budget for p in prompts):
                return gaps + ["provider_unavailable: reviewer context window cannot fit the review prompt"]
            record({"sections": len(prompts)})

        combined = list(gaps)
        started = time.monotonic()
        for index, current in enumerate(prompts):
            timeout_s = self._timeout_s
            if len(prompts) > 1 and index > 0:
                remaining = int(min(900, self._timeout_s * 2) - (time.monotonic() - started))
                if remaining <= 0:
                    return combined + ["provider_timeout"]
                timeout_s = min(timeout_s, remaining)
            charge_gate_a_launch(role_cfg, draft)
            rc, stdout, _ = self._runner(self._build_cmd(role_cfg), current, timeout_s)
            if rc == 124:
                return (gaps if index == 0 else combined) + ["provider_timeout"]
            if rc != 0:
                return (gaps if index == 0 else combined) + [f"provider_exit_{rc}"]
            try:
                payload: Any = _parse_provider_json_verdict(stdout)
            except ValueError:
                return (gaps if index == 0 else combined) + ["provider_invalid_json"]
            if not isinstance(payload, dict) or not isinstance(payload.get("gaps"), list):
                return (gaps if index == 0 else combined) + ["provider_invalid_json"]
            for item in payload["gaps"]:
                s = str(item).strip()
                if s and s not in combined:
                    combined.append(s)
        return combined

    def remediate_gap(self, role_cfg: RoleModelConfig, draft: CardDraft, gap: str) -> bool:
        prompt = (
            f"Role: subagent_worker. Remediate gap '{gap}' for card {draft.card_key}. "
            'Return strict JSON: {"fixed": true|false}.'
        ) + _draft_workspace_context(draft)[1]
        charge_gate_a_launch(role_cfg, draft)
        rc, stdout, _ = self._runner(self._build_cmd(role_cfg), prompt, self._timeout_s)
        if rc != 0:
            return False
        try:
            payload: Any = _parse_provider_json_verdict(stdout)
        except ValueError:
            return False
        return bool(isinstance(payload, dict) and payload.get("fixed") is True)


def _is_verdict(obj: Any) -> bool:
    return isinstance(obj, dict) and ("gaps" in obj or "fixed" in obj or "verdict" in obj)


def _parse_provider_json_verdict(raw: str) -> dict[str, Any]:
    """Parse provider JSON verdict, unwrapping CLI JSON envelopes and fenced JSON blocks; fail closed otherwise."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("empty provider output")
    allow_embedded = False
    for _ in range(4):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
            if fenced:
                text = fenced.group(1).strip()
                continue
            if allow_embedded:
                # agy may precede its final verdict with explanatory text. Accept exactly one verdict.
                found: list[dict[str, Any]] = []
                dec = json.JSONDecoder()
                idx = 0
                while idx < len(text):
                    pos = text.find("{", idx)
                    if pos < 0:
                        break
                    try:
                        candidate, end = dec.raw_decode(text, pos)
                    except json.JSONDecodeError:
                        idx = pos + 1
                        continue
                    if _is_verdict(candidate):
                        found.append(candidate)
                    idx = end
                if len(found) == 1:
                    return found[0]
            raise ValueError(f"provider_invalid_json: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError("provider_invalid_json: payload must be a JSON object")
        if "result" in obj and isinstance(obj["result"], str) and "verdict" not in obj:
            text = obj["result"].strip()
            continue
        if not _is_verdict(obj) and ("response" in obj or "structured_output" in obj):
            status = obj.get("status")
            if status is not None and str(status).upper() != "SUCCESS":
                raise ValueError(f"provider_invalid_json: provider status {status}")
            structured = obj.get("structured_output")
            if _is_verdict(structured):
                return structured
            response = obj.get("response")
            if isinstance(response, str) and response.strip():
                text = response.strip()
                allow_embedded = True
                continue
            raise ValueError("provider_invalid_json: empty provider response")
        return obj
    raise ValueError("provider_invalid_json: nested envelope depth exceeded")


def build_adapter_registry_from_config(
    cfg_data: dict[str, Any],
    *,
    runner: CommandRunner | None = None,
) -> AdapterRegistry:
    """Build AdapterRegistry strictly from gate_a config; allow 'stub' ONLY when allow_stub is True."""
    gate_a = cfg_data.get("gate_a") or {}
    allow_stub = bool(gate_a.get("allow_stub", False))
    reg = AdapterRegistry(allow_stub=allow_stub)
    providers_cfg = gate_a.get("providers") or {}
    repo_reg = RepoRegistry.from_config_dict(cfg_data if isinstance(cfg_data, dict) else {})
    for name, pcfg in providers_cfg.items():
        if not isinstance(pcfg, dict):
            continue
        cmd = pcfg.get("command")
        if isinstance(cmd, list) and cmd:
            timeout_s = int(pcfg.get("timeout_s", 120))
            reg.register(
                str(name),
                SubprocessProviderAdapter(
                    command_template=[str(x) for x in cmd],
                    timeout_s=timeout_s,
                    runner=runner,
                    repo_registry=repo_reg,
                    review_trim_chars=(
                        int(pcfg["review_trim_chars"]) if pcfg.get("review_trim_chars") is not None else None
                    ),
                ),
            )
    return reg
