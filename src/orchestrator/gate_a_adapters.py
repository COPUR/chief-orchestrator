"""Isolated provider transport adapters for Gate A roles (shell=False, bounded timeout, fail-closed)."""

from __future__ import annotations

import json
import re
import subprocess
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
        proc = subprocess.run(
            cmd,
            input=prompt,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            shell=False,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


class SubprocessProviderAdapter:
    """Executes a configured provider CLI with shell=False and fail-closed JSON verdict parsing."""

    def __init__(
        self,
        *,
        command_template: list[str],
        timeout_s: int = 120,
        runner: CommandRunner | None = None,
        repo_registry: Any = None,
    ) -> None:
        if not command_template:
            raise ValueError("command_template must be configured")
        self._cmd_template = list(command_template)
        self._timeout_s = min(int(timeout_s), 240)
        self._runner = runner or _default_subprocess_runner
        self._repo_registry = repo_registry

    def _build_cmd(self, role_cfg: RoleModelConfig) -> list[str]:
        return [
            part.replace("{provider}", role_cfg.provider)
            .replace("{model}", role_cfg.model)
            .replace("{effort}", role_cfg.effort)
            for part in self._cmd_template
        ]

    def run_checklist(self, role_cfg: RoleModelConfig, draft: CardDraft) -> list[str]:
        gaps = evaluate_checklist_gaps(draft, repo_registry=self._repo_registry)
        card_ctx = (draft.card_text or "")[:1500]
        prompt = (
            f"Role: gate_a_checker. Evaluate card {draft.card_key} ({draft.target_repo}). "
            f"Context: {card_ctx} "
            'Return strict JSON: {"gaps": ["..."]}.'
        )
        rc, stdout, _ = self._runner(self._build_cmd(role_cfg), prompt, self._timeout_s)
        if rc == 124:
            return gaps + ["provider_timeout"]
        if rc != 0:
            return gaps + [f"provider_exit_{rc}"]
        try:
            payload: Any = _parse_provider_json_verdict(stdout)
        except ValueError:
            return gaps + ["provider_invalid_json"]
        if not isinstance(payload, dict) or not isinstance(payload.get("gaps"), list):
            return gaps + ["provider_invalid_json"]
        combined = list(gaps)
        for item in payload["gaps"]:
            s = str(item).strip()
            if s and s not in combined:
                combined.append(s)
        return combined

    def remediate_gap(self, role_cfg: RoleModelConfig, draft: CardDraft, gap: str) -> bool:
        prompt = (
            f"Role: subagent_worker. Remediate gap '{gap}' for card {draft.card_key}. "
            'Return strict JSON: {"fixed": true|false}.'
        )
        rc, stdout, _ = self._runner(self._build_cmd(role_cfg), prompt, self._timeout_s)
        if rc != 0:
            return False
        try:
            payload: Any = _parse_provider_json_verdict(stdout)
        except ValueError:
            return False
        return bool(isinstance(payload, dict) and payload.get("fixed") is True)


def _parse_provider_json_verdict(raw: str) -> dict[str, Any]:
    """Parse provider JSON verdict, unwrapping CLI JSON envelopes and fenced ```json blocks; fail closed otherwise."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("empty provider output")
    for _ in range(3):
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
        if fenced:
            text = fenced.group(1).strip()
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"provider_invalid_json: {exc}") from exc
        if isinstance(obj, dict) and "result" in obj and isinstance(obj["result"], str) and "verdict" not in obj:
            text = obj["result"].strip()
            continue
        if isinstance(obj, dict):
            return obj
        raise ValueError("provider_invalid_json: payload must be a JSON object")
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
                ),
            )
    return reg
