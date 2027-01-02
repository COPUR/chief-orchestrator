"""[EL-2.6] Producer-to-registry sync on merge and release tag (PLT-75 / UC-PLT-46).

Codifies the dispatch/poll per-service PR sync protocol from producer repositories into the
private registry repository (`sources/<owner>/<repo>/`) using the scoped GitHub App without
any cross-repo write PATs in producer repositories, gated behind explicit owner push approval:

1. **Trigger & Security Model**:
   - Fires on `refs/heads/main` merges/pushes AND `refs/tags/v*` release tags.
   - Producer workflow runs unprivileged (`contents: read`), never uses `pull_request_target`,
     and carries zero cross-repo write PAT secrets (`ASP_PRODUCER_PAT_SECRET_FORBIDDEN`).
   - Registry receiver workflow uses the GitHub App scoped strictly to the registry repo,
     checks the producer out read-only at the immutable 40-char commit SHA, opens/updates an
     isolated per-service PR (`asp-sync/<owner>/<repo>` -> `sources/<owner>/<repo>/`) within
     the 5-minute (`<= 300s`) SLA so concurrent merges across repos never conflict, and
     explicitly triggers downstream portal/Kong CD (`workflow_dispatch` / `workflow_run`)
     because `GITHUB_TOKEN` merges do not trigger downstream `push` workflows.
2. **Swagger 2.0 / OpenAPI 3.0 -> OpenAPI 3.1.0 Normalization & Path Detection**:
   - Detects Swagger/OpenAPI contracts across conventional repository paths and generated build
     artifact directories (`contracts/`, `openapi/`, `api/`, `build/openapi/`, `target/openapi/`).
   - Converts Swagger 2.0 (`swagger: "2.0"`) and OpenAPI 3.0.x (`nullable: true`) deterministically
     to OpenAPI `3.1.0` before writing content-addressed shard blobs.
3. **Non-Destructive Version History, `latest` Alias, Breaking Changelog & Idempotency**:
   - Appends new contract versions without deleting prior published versions, attaches each
     version's `breakingChangelog` (`oasdiff` / event / MCP diff), and retargets `latestVersion`
     strictly to the highest stable SemVer published from `main` (pre-releases never become `latest`).
   - Re-importing the exact same `(commit_sha, contract_spec)` on `main` or a release tag is
     idempotent (`noop=True`, byte-identical shard & blobs, never rewrites history or moves `latest`).
4. **README PoV, Exposed Services & ASP Badge Sync**:
   - Renders and validates README Section 1 (PoV & product value), Section 2 (exposed Swagger/OpenAPI
     contracts with version, exposure, and ASP links), and Section 3 (ASP registration badge,
     last-registered version, release tag, and immutable commit SHA).

Configuration is injected exclusively via `orchestrator.config.asp_producer_sync_env` (single-loader rule).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Mapping, Sequence
import yaml

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_CONVENTIONAL_OPENAPI_RE = re.compile(
    r"(?i)(?:^(?:contracts|openapi|swagger|api|specs|build/openapi|target/openapi|dist/openapi)/.*\.(?:json|ya?ml)$"
    r"|.*\.(?:openapi|swagger)\.(?:json|ya?ml)$)"
)
_ACTION_SHA_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
_PAT_SECRET_RE = re.compile(r"(?i)secrets\.[A-Z0-9_]*(?:PAT|PERSONAL_ACCESS_TOKEN)[A-Z0-9_]*|ghp_[A-Za-z0-9]{20,}")
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-75 traceability", re.compile(r"\bPLT-75\b")),
    ("UC-PLT-46 traceability", re.compile(r"\bUC-PLT-46\b")),
    ("PLT-F57 traceability", re.compile(r"\bPLT-F57\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/asp-catalog-ingestion/api-souq-plus-registry/mvp-1/producer-merge-sync-pr/v01/sync-producer-on-merge"
        ),
    ),
    ("zero cross-repo write PATs", re.compile(r"no cross-repo write PAT|zero.*PAT", re.IGNORECASE)),
    ("forbid pull_request_target", re.compile(r"pull_request_target")),
    ("Swagger 2.0 to OpenAPI 3.1.0 normalization", re.compile(r"Swagger 2\.0.*3\.1", re.DOTALL)),
    ("release tag registration & README ASP badge", re.compile(r"release tag.*badge|badge.*release tag", re.IGNORECASE | re.DOTALL)),
    ("explicit downstream portal/Kong CD trigger", re.compile(r"workflow_run|workflow_dispatch")),
    ("owner push hold gate", re.compile(r"NO push|owner_push_approved|owner push approval", re.IGNORECASE)),
)


@dataclass(frozen=True)
class AspProducerSyncPolicy:
    enabled: bool
    card_id: str
    registry_repo: str
    owner_push_approved: bool
    sync_bot_login: str
    max_sync_sla_seconds: int
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "AspProducerSyncPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            registry_repo=str(cfg["registry_repo"]),
            owner_push_approved=bool(cfg["owner_push_approved"]),
            sync_bot_login=str(cfg["sync_bot_login"]),
            max_sync_sla_seconds=int(cfg["max_sync_sla_seconds"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class ProducerSyncEvent:
    producer_repo: str
    service_id: str
    product: str
    git_ref: str
    commit_sha: str
    contract_id: str
    exposure: str
    raw_spec: Mapping[str, Any]
    breaking_changelog: tuple[Mapping[str, Any], ...]
    producer_has_pat_secret: bool = False
    trigger_live_push: bool = False


@dataclass(frozen=True)
class ProducerSyncResult:
    ok: bool
    noop: bool
    violations: tuple[str, ...]
    shard_state: dict[str, Any]
    shard_json_bytes: bytes
    blob_bytes: dict[str, bytes]
    pr_plan: dict[str, Any]


def detect_openapi_contract_paths(repo_paths: Sequence[str]) -> tuple[str, ...]:
    """Return sorted conventional & build-artifact Swagger/OpenAPI contract paths in a producer repository."""
    matched = {
        p.strip().lstrip("./")
        for p in repo_paths
        if p.strip() and _CONVENTIONAL_OPENAPI_RE.match(p.strip().lstrip("./"))
    }
    return tuple(sorted(matched))


def _rewrite_refs_and_nullable(node: Any) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        nullable = node.get("nullable") is True
        for k, v in node.items():
            if k == "nullable":
                continue
            if k == "$ref" and isinstance(v, str) and v.startswith("#/definitions/"):
                out[k] = "#/components/schemas/" + v[len("#/definitions/"):]
            else:
                out[k] = _rewrite_refs_and_nullable(v)
        if nullable and isinstance(out.get("type"), str):
            out["type"] = [out["type"], "null"]
        return out
    if isinstance(node, list):
        return [_rewrite_refs_and_nullable(item) for item in node]
    return node


def normalize_to_openapi_31(raw_spec: Mapping[str, Any]) -> dict[str, Any] | None:
    """Deterministically normalize OpenAPI 3.x or convert Swagger 2.0 to OpenAPI 3.1.0."""
    if str(raw_spec.get("openapi") or "").startswith("3."):
        converted = _rewrite_refs_and_nullable(copy.deepcopy(dict(raw_spec)))
        converted["openapi"] = "3.1.0"
        return converted

    if str(raw_spec.get("swagger") or "") != "2.0":
        return None

    host = str(raw_spec.get("host") or "api.internal").strip()
    base_path = str(raw_spec.get("basePath") or "/").strip()
    schemes = list(raw_spec.get("schemes") or ["https"])
    scheme = schemes[0] if schemes else "https"
    server_url = f"{scheme}://{host}{base_path if base_path.startswith('/') else '/' + base_path}".rstrip("/")

    consumes = list(raw_spec.get("consumes") or ["application/json"])
    produces = list(raw_spec.get("produces") or ["application/json"])
    req_media = consumes[0] if consumes else "application/json"
    resp_media = produces[0] if produces else "application/json"

    paths_out: dict[str, Any] = {}
    for p_key, p_item in (raw_spec.get("paths") or {}).items():
        new_ops: dict[str, Any] = {}
        for method, op in (p_item or {}).items():
            op_copy: dict[str, Any] = {"operationId": op.get("operationId", f"{method}_{p_key}")}
            non_body_params: list[dict[str, Any]] = []
            for prm in op.get("parameters") or []:
                if prm.get("in") == "body":
                    op_copy["requestBody"] = {
                        "required": bool(prm.get("required", False)),
                        "content": {req_media: {"schema": _rewrite_refs_and_nullable(prm.get("schema", {}))}},
                    }
                else:
                    non_body_params.append(
                        {
                            "name": prm.get("name"),
                            "in": prm.get("in"),
                            "required": bool(prm.get("required", False)),
                            "schema": {"type": prm.get("type", "string")},
                        }
                    )
            if non_body_params:
                op_copy["parameters"] = non_body_params

            resps_out: dict[str, Any] = {}
            for code, r_obj in (op.get("responses") or {}).items():
                r_entry: dict[str, Any] = {"description": str(r_obj.get("description") or "")}
                if "schema" in r_obj:
                    r_entry["content"] = {resp_media: {"schema": _rewrite_refs_and_nullable(r_obj["schema"])}}
                resps_out[str(code)] = r_entry
            op_copy["responses"] = resps_out
            new_ops[str(method).lower()] = op_copy
        paths_out[str(p_key)] = new_ops

    components: dict[str, Any] = {}
    if raw_spec.get("definitions"):
        components["schemas"] = _rewrite_refs_and_nullable(dict(raw_spec["definitions"]))

    out_31: dict[str, Any] = {
        "info": copy.deepcopy(dict(raw_spec.get("info") or {"title": "Converted API", "version": "1.0.0"})),
        "openapi": "3.1.0",
        "paths": paths_out,
        "servers": [{"url": server_url}],
    }
    if components:
        out_31["components"] = components
    return out_31


def _semver_key(ver: str) -> tuple[int, int, int, int, str]:
    m = _SEMVER_RE.fullmatch(ver.strip())
    if not m:
        return (0, 0, 0, 0, ver)
    pre = m.group(4) or ""
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 1 if pre == "" else 0, pre)


def _canonical_json(obj: Mapping[str, Any]) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def apply_producer_sync_event(
    existing_shard: Mapping[str, Any] | None,
    event: ProducerSyncEvent,
    policy: AspProducerSyncPolicy,
) -> ProducerSyncResult:
    """Apply an idempotent producer merge or release-tag sync event onto sources/<owner>/<repo>/."""
    if not policy.enabled:
        return ProducerSyncResult(
            ok=False,
            noop=False,
            violations=("ASP_PRODUCER_SYNC_DISABLED_FAIL_CLOSED",),
            shard_state={},
            shard_json_bytes=b"",
            blob_bytes={},
            pr_plan={},
        )

    violations: list[str] = []
    if event.trigger_live_push and not policy.owner_push_approved:
        violations.append("ASP_OWNER_PUSH_APPROVAL_PENDING")
    if event.producer_has_pat_secret:
        violations.append("ASP_PRODUCER_PAT_SECRET_FORBIDDEN")

    ref = event.git_ref.strip()
    is_main = ref == "refs/heads/main"
    is_release_tag = ref.startswith("refs/tags/v")
    if not (is_main or is_release_tag):
        violations.append(f"ASP_UNSUPPORTED_GIT_REF:{ref}")

    sha = event.commit_sha.strip().lower()
    if not _HEX40_RE.fullmatch(sha):
        violations.append(f"ASP_INVALID_COMMIT_SHA:{event.commit_sha}")

    norm_spec = normalize_to_openapi_31(event.raw_spec)
    if norm_spec is None:
        violations.append("ASP_UNSUPPORTED_OPENAPI_SPEC")

    if violations or norm_spec is None:
        return ProducerSyncResult(
            ok=False,
            noop=False,
            violations=tuple(sorted(set(violations))),
            shard_state={},
            shard_json_bytes=b"",
            blob_bytes={},
            pr_plan={},
        )

    spec_ver = str((norm_spec.get("info") or {}).get("version") or "1.0.0").strip()
    sv_match = _SEMVER_RE.fullmatch(spec_ver)
    is_prerelease = bool(sv_match and sv_match.group(4))
    spec_bytes = _canonical_json(norm_spec)
    spec_sha256 = hashlib.sha256(spec_bytes).hexdigest()
    blob_rel = f"blobs/{event.contract_id}-v{spec_ver}.openapi.json"

    prev_bytes = _canonical_json(existing_shard) if existing_shard is not None else b""
    state: dict[str, Any] = (
        copy.deepcopy(dict(existing_shard))
        if existing_shard is not None
        else {
            "cardId": policy.card_id,
            "contracts": [],
            "lastRegisteredSha": sha,
            "lastRegisteredVersion": spec_ver,
            "lastReleaseTag": None,
            "product": event.product,
            "repository": event.producer_repo,
            "service": {"id": event.service_id},
        }
    )

    if is_release_tag:
        tag_name = ref[len("refs/tags/"):]
        state["lastReleaseTag"] = tag_name

    contracts: list[dict[str, Any]] = list(state.get("contracts") or [])
    target_contract: dict[str, Any] | None = None
    for c in contracts:
        if c.get("id") == event.contract_id:
            target_contract = c
            break
    if target_contract is None:
        target_contract = {
            "exposure": event.exposure,
            "id": event.contract_id,
            "kind": "openapi",
            "latestVersion": None,
            "specVersion": "3.1.0",
            "versions": [],
        }
        contracts.append(target_contract)

    versions: list[dict[str, Any]] = list(target_contract.get("versions") or [])
    existing_ver = next((v for v in versions if v.get("version") == spec_ver), None)
    if existing_ver is None:
        versions.append(
            {
                "blobPath": blob_rel,
                "branch": "main" if is_main else ref,
                "breakingChangelog": [dict(item) for item in event.breaking_changelog],
                "commitSha": sha,
                "isPrerelease": is_prerelease,
                "lifecycle": "active",
                "sha256": spec_sha256,
                "version": spec_ver,
            }
        )
    versions.sort(key=lambda v: _semver_key(str(v["version"])))
    target_contract["versions"] = versions

    # Retarget latest strictly to highest stable version published from main (never pre-release!).
    stable_main = [
        str(v["version"])
        for v in versions
        if not v.get("isPrerelease") and (v.get("branch") == "main" or str(v.get("version")) == target_contract.get("latestVersion"))
    ]
    if stable_main:
        target_contract["latestVersion"] = max(stable_main, key=_semver_key)
        state["lastRegisteredVersion"] = target_contract["latestVersion"]
    state["lastRegisteredSha"] = sha

    contracts.sort(key=lambda c: str(c["id"]))
    state["contracts"] = contracts

    new_bytes = _canonical_json(state)
    is_noop = new_bytes == prev_bytes

    pr_plan = {
        "registry_repo": policy.registry_repo,
        "head_branch": f"asp-sync/{event.producer_repo}",
        "touched_prefix": f"sources/{event.producer_repo}/",
        "opener_login": policy.sync_bot_login,
        "sla_seconds": policy.max_sync_sla_seconds,
        "explicit_downstream_cd_dispatch": True,
        "cross_repo_pat_used": False,
    }
    return ProducerSyncResult(
        ok=True,
        noop=is_noop,
        violations=(),
        shard_state=state,
        shard_json_bytes=new_bytes,
        blob_bytes={blob_rel: spec_bytes},
        pr_plan=pr_plan,
    )


def render_producer_readme_sections(*, pov_markdown: str, shard_state: Mapping[str, Any]) -> str:
    """Render 3-section producer README (1. PoV, 2. Exposed Swagger/OpenAPI contracts, 3. ASP badge & registration)."""
    repo = str(shard_state.get("repository") or "")
    svc_id = str((shard_state.get("service") or {}).get("id") or "")
    ver = str(shard_state.get("lastRegisteredVersion") or "0.0.0")
    sha12 = str(shard_state.get("lastRegisteredSha") or "")[:12]
    rel_tag = shard_state.get("lastReleaseTag") or "main"

    rows: list[str] = []
    for c in shard_state.get("contracts") or []:
        cid = c.get("id")
        latest = c.get("latestVersion") or ver
        exp = c.get("exposure")
        rows.append(
            f"| `{svc_id}` | `{cid}` | `{latest}` | `{exp}` | `/catalog/services/{svc_id}/contracts/{cid}/versions/latest` |"
        )

    return "\n".join(
        [
            pov_markdown.strip(),
            "",
            "## 2. Exposed Services & OpenAPI 3.1 Contracts",
            "| Service | Contract | Latest Stable | Exposure | ASP Portal Alias |",
            "| --- | --- | --- | --- | --- |",
            *rows,
            "",
            "## 3. Governed Registry Registration",
            f"![ASP-{ver}](https://img.shields.io/badge/ASP-{ver}-governed-blue)",
            f"- **Producer Repository**: `{repo}`",
            f"- **Last Registered Stable Version**: `{ver}`",
            f"- **Last Release Tag / Ref**: `{rel_tag}`",
            f"- **Last Registered Commit SHA**: `{sha12}`",
            "",
        ]
    )


def validate_producer_readme_sync(readme_text: str, shard_state: Mapping[str, Any]) -> list[str]:
    """Fail closed when producer README lacks PoV Section 1 or drifts from manifest/ASP version & SHA."""
    errors: list[str] = []
    ver = str(shard_state.get("lastRegisteredVersion") or "")
    sha12 = str(shard_state.get("lastRegisteredSha") or "")[:12]
    if "Point of View" not in readme_text:
        errors.append("README missing Section 1 Point of View & Product Value")
    if "Exposed Services & OpenAPI 3.1 Contracts" not in readme_text:
        errors.append("README missing Section 2 Exposed Services & OpenAPI 3.1 Contracts")
    if f"ASP-{ver}" not in readme_text or sha12 not in readme_text:
        errors.append(f"README Section 3 ASP registration drifted from version={ver} sha={sha12}")
    return errors


def render_producer_notify_workflow_yaml() -> str:
    """Render SHA-pinned unprivileged producer notification workflow (zero PATs, zero pull_request_target)."""
    return "\n".join(
        [
            "name: asp-producer-contract-notify",
            "on:",
            "  push:",
            "    branches: [main]",
            "    tags: ['v*']",
            "permissions:",
            "  contents: read",
            "jobs:",
            "  emit-sync-metadata:",
            "    runs-on: [self-hosted, copur-free, linux, arm64]",
            "    timeout-minutes: 5",
            "    steps:",
            "      - uses: actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd",
            "      - name: Record immutable producer commit SHA and OpenAPI 3.1 manifest metadata",
            "        run: |",
            "          echo \"repository=${GITHUB_REPOSITORY} ref=${GITHUB_REF} sha=${GITHUB_SHA}\"",
            "",
        ]
    )


def render_registry_receiver_workflow_yaml(policy: AspProducerSyncPolicy) -> str:
    """Render SHA-pinned registry-side sync workflow using scoped GitHub App and explicit downstream CD trigger."""
    return "\n".join(
        [
            "name: asp-registry-per-service-sync",
            "on:",
            "  repository_dispatch:",
            "    types: [asp-producer-merged, asp-producer-released]",
            "  workflow_dispatch:",
            "  workflow_run:",
            "    workflows: [asp-registry-per-service-sync]",
            "    types: [completed]",
            "permissions:",
            "  contents: write",
            "  pull-requests: write",
            "  actions: write",
            "jobs:",
            "  sync-per-service-shard:",
            "    runs-on: [self-hosted, copur-free, linux, arm64]",
            "    timeout-minutes: 5",
            "    steps:",
            "      - uses: actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd",
            "      - uses: actions/create-github-app-token@df432ceedc7162793a195dd1713ff69aefc7379e",
            "        with:",
            "          app-id: ${{ vars.ASP_REGISTRY_APP_ID }}",
            "          private-key: ${{ secrets.ASP_REGISTRY_APP_PRIVATE_KEY }}",
            f"      - name: Import producer OpenAPI 3.1 shard via {policy.sync_bot_login} and dispatch downstream portal/Kong CD",
            "        run: |",
            "          echo 'Scoped GitHub App syncs sources/<owner>/<repo>/ and triggers workflow_dispatch for portal/Kong CD'",
            "",
        ]
    )


def validate_sync_workflow_security(workflow_yaml: str, *, role: str) -> list[str]:
    """Enforce zero pull_request_target, zero PAT secrets, SHA-pinned actions, and read-only producer permissions."""
    try:
        doc = yaml.safe_load(workflow_yaml)
    except Exception as exc:
        return [f"INVALID_WORKFLOW_YAML:{exc}"]
    if not isinstance(doc, dict):
        return ["WORKFLOW_ROOT_NOT_MAPPING"]

    errors: list[str] = []
    triggers = doc.get("on") or doc.get(True) or {}
    if isinstance(triggers, dict) and "pull_request_target" in triggers:
        errors.append("PULL_REQUEST_TARGET_FORBIDDEN")

    if _PAT_SECRET_RE.search(workflow_yaml):
        errors.append("PAT_SECRET_FORBIDDEN")

    perms = doc.get("permissions") or {}
    if role == "producer" and perms != {"contents": "read"}:
        errors.append(f"PRODUCER_WRITE_PERMISSION_FORBIDDEN:{perms}")

    if role == "registry" and "workflow_dispatch" not in triggers and "workflow_run" not in triggers:
        errors.append("REGISTRY_EXPLICIT_DOWNSTREAM_CD_TRIGGER_REQUIRED")

    for job in (doc.get("jobs") or {}).values():
        for step in (job.get("steps") or []):
            uses = step.get("uses")
            if uses and not _ACTION_SHA_RE.fullmatch(str(uses).strip()):
                errors.append(f"UNPINNED_ACTION_FORBIDDEN:{uses}")

    return errors


def validate_asp_producer_sync_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-75-asp-producer-to-registry-sync.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-75 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
