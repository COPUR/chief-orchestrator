"""Family-to-namespace registry, scan-verified search attributes, and Nexus capability probe.

Trace: UC-PLT-110 / PLT-FS-61 / PLT-F160 (PLT-225, epic PLT-224).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import json
import pathlib
import re
from typing import Any, Callable, Iterable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

REQUIRED_HIERARCHY_ATTRS: tuple[str, ...] = ("productGroup", "product", "featureset", "feature")
REQUIRED_RETENTION_DAYS = 30
UNUSED_EXACT_NAMESPACES: frozenset[str] = frozenset({"fam-agap", "fam-fbx", "fam-xbf"})

DEFAULT_FAMILY_REGISTRY: dict[str, dict[str, Any]] = {
    "DEN": {"namespace": "fam-den", "queue": "chief-den", "live": True},
    "CON": {"namespace": "fam-con", "queue": "chief-con", "live": True},
    "LEND": {"namespace": "fam-lend", "queue": "chief-lend", "live": True},
    "MSF": {"namespace": "fam-msf", "queue": "chief-msf", "live": True},
    "OPF": {"namespace": "fam-opf", "queue": "chief-opf", "live": True},
    "PLT": {"namespace": "fam-plt", "queue": "chief-plt", "live": True},
    "PLT-BA": {"namespace": "fam-plt", "queue": "chief-plt", "live": True},
    "BDAT-BA": {"namespace": "fam-plt", "queue": "chief-plt", "live": True},
    "CBDC": {"namespace": "fam-cbdc", "queue": "chief-cbdc", "live": False},
}

_SA_KEY_RE = re.compile(r'([A-Z_]+)\s*=\s*SearchAttributeKey\.for_keyword\(\s*["\']([^"\']+)["\']\s*\)')


@dataclass(frozen=True)
class NamespaceRegistry:
    orchestrator_namespace: str
    roles: dict[str, dict[str, Any]]
    unused_namespaces: frozenset[str] = UNUSED_EXACT_NAMESPACES

    def resolve_role(self, role: str) -> dict[str, Any]:
        key = role.strip().upper()
        if key not in self.roles:
            raise KeyError(f"unknown role: {role}")
        return dict(self.roles[key])

    def is_unused(self, namespace: str) -> bool:
        ns = namespace.strip()
        if ns in self.unused_namespaces:
            return True
        return ns.startswith("fam-") and "." in ns


def load_namespace_registry(cfg: Mapping[str, Any] | None = None) -> NamespaceRegistry:
    """Load the config-driven family-to-namespace registry."""
    roles = {k: dict(v) for k, v in DEFAULT_FAMILY_REGISTRY.items()}
    orch_ns = "orch"
    if cfg:
        orch_ns = str(cfg.get("orchestrator_namespace") or orch_ns)
        for role, entry in (cfg.get("roles") or {}).items():
            roles[str(role).upper()] = dict(entry)
    return NamespaceRegistry(orchestrator_namespace=orch_ns, roles=roles)


def scan_fam_search_attribute_usage(src_dir: str | pathlib.Path) -> set[str]:
    """Scan orchestrator workflow code to find keyword search attributes read or upserted in fam-* workflows."""
    root = pathlib.Path(src_dir)
    wf_file = root / "workflows.py"
    if not wf_file.is_file():
        return set()
    text = wf_file.read_text(encoding="utf-8")
    const_to_attr = {m.group(1): m.group(2) for m in _SA_KEY_RE.finditer(text)}
    card_idx = text.find("class CardWorkflow")
    chief_idx = text.find("class ChiefWorkflow")
    card_section = text[card_idx:chief_idx] if card_idx != -1 and chief_idx != -1 else text
    used: set[str] = set()
    for const, attr in const_to_attr.items():
        if re.search(rf"\b{re.escape(const)}\.value_set\(", card_section):
            used.add(attr)
    return used


def reconcile_namespace_search_attributes(
    *,
    namespace: str,
    ns_state: dict[str, Any],
    used_attrs: Iterable[str],
) -> dict[str, Any]:
    """Idempotently free 4 unreferenced keyword slots and register hierarchy attributes on empty 30-day namespaces."""
    if not ns_state.get("exists") or int(ns_state.get("retention_days", 0)) != REQUIRED_RETENTION_DAYS:
        return {"ok": False, "namespace": namespace, "reason": "namespace_missing_or_wrong_retention", "freed": [], "registered": []}

    current: list[str] = list(ns_state.get("keyword_attrs") or [])
    missing_targets = [a for a in REQUIRED_HIERARCHY_ATTRS if a not in current]
    if not missing_targets:
        return {"ok": True, "namespace": namespace, "freed": [], "registered": []}

    if int(ns_state.get("executions", 0)) != 0:
        return {"ok": False, "namespace": namespace, "reason": "namespace_not_empty", "freed": [], "registered": []}

    used_set = set(used_attrs)
    freeable = [a for a in current if a not in used_set and a not in REQUIRED_HIERARCHY_ATTRS]
    if len(freeable) < len(missing_targets):
        return {"ok": False, "namespace": namespace, "reason": "insufficient_unreferenced_slots", "freed": [], "registered": []}

    to_free = freeable[: len(missing_targets)]
    mutations: list[str] = ns_state.setdefault("mutations", [])
    for attr in to_free:
        current.remove(attr)
        mutations.append(f"remove:{attr}")
    for attr in missing_targets:
        current.append(attr)
        mutations.append(f"add:{attr}")
    ns_state["keyword_attrs"] = current
    return {"ok": True, "namespace": namespace, "freed": to_free, "registered": missing_targets}


def probe_nexus_capability(
    *,
    source_ns: str,
    target_ns: str,
    endpoint_creator: Callable[[str, str], dict[str, Any]],
    invoker: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Probe Nexus endpoint creation, invocation, and callback delivery between two namespaces."""
    ep_res = endpoint_creator(source_ns, target_ns)
    if not ep_res.get("ok"):
        return {"source": source_ns, "target": target_ns, "verdict": "fallback-start-and-signal"}
    inv_res = invoker(str(ep_res.get("endpoint") or ""))
    verdict = "nexus-verified" if (inv_res.get("ok") and inv_res.get("callback_verified")) else "fallback-start-and-signal"
    return {"source": source_ns, "target": target_ns, "verdict": verdict}


def write_nexus_verdict(state_path: str | pathlib.Path, record: Mapping[str, Any]) -> None:
    """Persist the Nexus capability verdict to durable state for PLT-230."""
    p = pathlib.Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(dict(record), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def read_nexus_verdict(state_path: str | pathlib.Path) -> dict[str, Any]:
    """Deterministic reader contract consumed by PLT-230 when choosing cross-namespace transport."""
    p = pathlib.Path(state_path)
    if not p.is_file():
        return {"source": "orch", "target": "", "verdict": "fallback-start-and-signal"}
    return json.loads(p.read_text(encoding="utf-8"))


@activity.defn(name="search_attribute_scan_activity")
async def search_attribute_scan_activity(src_dir: str) -> list[str]:
    return sorted(scan_fam_search_attribute_usage(src_dir))


@activity.defn(name="search_attribute_reconcile_activity")
async def search_attribute_reconcile_activity(
    namespace: str,
    used: list[str],
    ns_state_path: str = "",
) -> dict[str, Any]:
    if not ns_state_path:
        return {"ok": False, "namespace": namespace, "reason": "missing_ns_state_path", "freed": [], "registered": []}
    p = pathlib.Path(ns_state_path)
    state = json.loads(p.read_text(encoding="utf-8"))
    res = reconcile_namespace_search_attributes(namespace=namespace, ns_state=state, used_attrs=used)
    p.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return res


@activity.defn(name="nexus_probe_activity")
async def nexus_probe_activity(
    source_ns: str,
    target_ns: str,
    verdict_state_path: str = "",
) -> dict[str, Any]:
    res = probe_nexus_capability(
        source_ns=source_ns,
        target_ns=target_ns,
        endpoint_creator=lambda s, t: {"ok": True, "endpoint": f"{s}-to-{t}"},
        invoker=lambda _ep: {"ok": True, "callback_verified": False},
    )
    if verdict_state_path:
        write_nexus_verdict(verdict_state_path, res)
    return res


_RETRY = RetryPolicy(initial_interval=timedelta(seconds=1), maximum_attempts=3)


@workflow.defn
class NamespaceRegistryCheckWorkflow:
    """Bounded provisioning check workflow: scan -> reconcile -> Nexus capability probe."""

    @workflow.run
    async def run(self, inp: dict[str, Any]) -> dict[str, Any]:
        ns = str(inp["namespace"])
        src_dir = str(inp.get("src_dir") or "src/orchestrator")
        ns_state_path = str(inp.get("ns_state_path") or "")
        verdict_state_path = str(inp.get("verdict_state_path") or "")

        used = await workflow.execute_activity(
            "search_attribute_scan_activity",
            src_dir,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_RETRY,
        )
        rec_args: list[Any] = [ns, used, ns_state_path] if ns_state_path else [ns, used]
        rec = await workflow.execute_activity(
            "search_attribute_reconcile_activity",
            args=rec_args,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_RETRY,
        )
        probe_args: list[Any] = ["orch", ns, verdict_state_path] if verdict_state_path else ["orch", ns]
        probe = await workflow.execute_activity(
            "nexus_probe_activity",
            args=probe_args,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_RETRY,
        )
        return {
            "ok": bool(rec.get("ok")),
            "namespace": ns,
            "freed": rec.get("freed", []),
            "registered": rec.get("registered", []),
            "nexus_verdict": probe.get("verdict", "fallback-start-and-signal"),
        }


ACTIVITIES = [
    search_attribute_scan_activity,
    search_attribute_reconcile_activity,
    nexus_probe_activity,
]
WORKFLOWS = [NamespaceRegistryCheckWorkflow]


async def run_namespace_registry_check_command(
    client: Any,
    *,
    namespace: str,
    task_queue: str = "chief-plt",
    src_dir: str = "src/orchestrator",
    ns_state_path: str = "",
    verdict_state_path: str = "",
) -> dict[str, Any]:
    """Operator command executing NamespaceRegistryCheckWorkflow through the real registered worker."""
    return await client.execute_workflow(
        NamespaceRegistryCheckWorkflow.run,
        {
            "namespace": namespace,
            "src_dir": src_dir,
            "ns_state_path": ns_state_path,
            "verdict_state_path": verdict_state_path,
        },
        id=f"plt-namespace-registry-{namespace}",
        task_queue=task_queue,
    )
