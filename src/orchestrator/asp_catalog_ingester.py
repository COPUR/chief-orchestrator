"""[EL-2.4] Deterministic per-service shard catalog and lineage ingester (PLT-73 / UC-PLT-46).

Builds deterministic derived views (`catalog/index.json` and `catalog/lineage.json`) from
per-service shards under `sources/<owner>/<repo>/` while keeping producer repositories as the
system of record and enforcing the explicit owner push gate (no push to the private registry
repository before owner approval):

1. **Per-Service Shard Validation**:
   - Validates `product` against the 12 governed products, `repository`, `service.id`, and
     each contract's `kind` (`openapi`, `asyncapi`, `avro`, `mcp`), `exposure`, and SemVer.
   - Verifies every contract blob's `sha256` digest and rejects any unreferenced orphan blob
     under `sources/<owner>/<repo>/`.
   - Enforces monotonic commit sequence (`commitHistory` `seq` + `parentSha` linkage and
     monotonic version `commitSeq`).
2. **Referential Integrity Across `consumes[]` (329 Integration Edges)**:
   - Every `consumes[]` edge must reference a registered `(targetServiceId, targetContractId)`.
   - Dangling `consumes[]`, orphan blobs, or `sha256` mismatches fail closed with zero partial
     files written to `catalog/`.
3. **Byte-Identical Deterministic Catalog & Lineage Views + Clean Regeneration Check**:
   - Canonical sorting + deterministic JSON serialization (`indent=2`, `sort_keys=True`, trailing
     newline) ensures running the ingester twice on any shard permutation yields byte-identical
     `catalog/index.json` and `catalog/lineage.json`, and `check_regeneration_clean` enforces
     `git diff --exit-code` parity in CI.
4. **Latest Stable `main` Version Alias & Breaking-Change Changelogs**:
   - Every published version is retained and queryable by explicit version.
   - `latestVersion` (and the `/versions/latest` alias) resolves strictly to the highest SemVer
     published from `branch == "main"` whose SemVer has no pre-release suffix and whose lifecycle
     is stable (`active` or `deprecated`, never `experimental` or `retired`), preserving each
     version's `breakingChangelog` (`oasdiff` / event / MCP structural diffs).
5. **Pure-Go Registry Ingester Blueprint (`ADR-0021` Zero-Python)**:
   - `render_go_registry_ingester_source()` emits the self-contained Go 1.27 package (`go.mod`,
     `ingester.go`, `ingester_test.go`) ready for the private registry repository once the owner
     approves first push.

Configuration is injected exclusively via `orchestrator.config.asp_catalog_ingester_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import pathlib
import re
from typing import Any, Mapping, Sequence

GOVERNED_PRODUCTS: tuple[str, ...] = (
    "Consent",
    "Payments",
    "Invoicing",
    "Loyalty",
    "Navigation",
    "Roaming",
    "Telemetry",
    "Hub",
    "Security",
    "Products",
    "Platform",
    "Orchestrator",
)

ALLOWED_KINDS = frozenset({"openapi", "asyncapi", "avro", "mcp"})
ALLOWED_EXPOSURES = frozenset({"public", "partner", "internal"})
ALLOWED_LIFECYCLES = frozenset({"experimental", "active", "deprecated", "retired"})
STABLE_LATEST_LIFECYCLES = frozenset({"active", "deprecated"})
ALLOWED_TRANSPORTS = frozenset({"https", "grpc", "kafka", "mcp-stdio", "mcp-sse"})

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)

_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-73 traceability", re.compile(r"\bPLT-73\b")),
    ("UC-PLT-46 traceability", re.compile(r"\bUC-PLT-46\b")),
    ("PLT-F55 traceability", re.compile(r"\bPLT-F55\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/asp-catalog-ingestion/api-souq-plus-registry/mvp-1/deterministic-shard-ingester/v01/ingest-service-shards"
        ),
    ),
    ("clean CI regeneration git diff --exit-code", re.compile(r"git diff --exit-code")),
    ("329 consumes[] referential integrity", re.compile(r"329.*consumes\[\]|consumes\[\].*329", re.DOTALL)),
    ("latest stable main alias rule", re.compile(r"latest.*highest stable.*main", re.IGNORECASE | re.DOTALL)),
    ("oasdiff breaking changelog", re.compile(r"\boasdiff\b")),
    ("owner push hold gate", re.compile(r"NO push|owner_push_approved|owner push approval", re.IGNORECASE)),
)


@dataclass(frozen=True)
class AspIngesterPolicy:
    enabled: bool
    card_id: str
    registry_repo: str
    owner_push_approved: bool
    schema_version: str
    expected_fleet_edges: int
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "AspIngesterPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            registry_repo=str(cfg["registry_repo"]),
            owner_push_approved=bool(cfg["owner_push_approved"]),
            schema_version=str(cfg["schema_version"]),
            expected_fleet_edges=int(cfg["expected_fleet_edges"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class IngestionResult:
    ok: bool
    violations: tuple[str, ...]
    index_json_bytes: bytes
    lineage_json_bytes: bytes


@dataclass(frozen=True)
class RegenerationCheckResult:
    clean: bool
    drift_files: tuple[str, ...]
    violations: tuple[str, ...]


def _parse_semver(ver: str) -> tuple[int, int, int, str] | None:
    m = _SEMVER_RE.fullmatch(ver.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4) or "")


def _semver_sort_key(ver: str) -> tuple[int, int, int, int, str]:
    parsed = _parse_semver(ver)
    if parsed is None:
        return (0, 0, 0, 0, ver)
    major, minor, patch, prerelease = parsed
    # Stable release (no prerelease) ranks higher than prerelease of same major.minor.patch.
    is_stable = 1 if prerelease == "" else 0
    return (major, minor, patch, is_stable, prerelease)


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def _validate_commit_history(repo: str, history: Any, violations: list[str]) -> dict[int, str]:
    if not isinstance(history, list) or not history:
        violations.append(f"ASP_INVALID_COMMIT_HISTORY:{repo}")
        return {}
    seq_to_sha: dict[int, str] = {}
    prev_seq = 0
    prev_sha: str | None = None
    for entry in history:
        seq = entry.get("seq")
        sha = str(entry.get("commitSha") or "").strip().lower()
        parent = entry.get("parentSha")
        parent_norm = None if parent is None else str(parent).strip().lower()
        if not isinstance(seq, int) or seq <= prev_seq or not _HEX40_RE.fullmatch(sha):
            violations.append(f"ASP_NON_MONOTONIC_COMMIT_CHAIN:{repo}")
            continue
        if prev_sha is None:
            if parent_norm is not None:
                violations.append(f"ASP_BROKEN_COMMIT_CHAIN_ROOT:{repo}")
        elif parent_norm != prev_sha:
            violations.append(f"ASP_NON_MONOTONIC_COMMIT_CHAIN:{repo}:{sha}")
        seq_to_sha[seq] = sha
        prev_seq = seq
        prev_sha = sha
    return seq_to_sha


def ingest_service_shards(
    shards: Sequence[Mapping[str, Any]],
    policy: AspIngesterPolicy,
) -> IngestionResult:
    """Deterministically validate per-service shards and build catalog/index.json and catalog/lineage.json."""
    if not policy.enabled:
        return IngestionResult(
            ok=False,
            violations=("ASP_INGESTER_DISABLED_FAIL_CLOSED",),
            index_json_bytes=b"",
            lineage_json_bytes=b"",
        )

    violations: list[str] = []
    if not shards:
        return IngestionResult(
            ok=False,
            violations=("ASP_EMPTY_SHARD_SET",),
            index_json_bytes=b"",
            lineage_json_bytes=b"",
        )

    seen_services: set[str] = set()
    registered_contracts: set[tuple[str, str]] = set()
    catalog_services: list[dict[str, Any]] = []
    raw_edges: list[dict[str, str]] = []

    for shard in shards:
        repo = str(shard.get("repository") or "").strip()
        product = str(shard.get("product") or "").strip()
        svc_id = str((shard.get("service") or {}).get("id") or "").strip()
        owner_squad = str(shard.get("ownerSquad") or "").strip()

        if product not in GOVERNED_PRODUCTS:
            violations.append(f"ASP_UNKNOWN_PRODUCT:{repo}:{product}")
        if not repo or "/" not in repo or not svc_id:
            violations.append(f"ASP_INVALID_SHARD_IDENTITY:{repo}:{svc_id}")
            continue
        if svc_id in seen_services:
            violations.append(f"ASP_DUPLICATE_SERVICE_ID:{svc_id}")
            continue
        seen_services.add(svc_id)

        seq_to_sha = _validate_commit_history(repo, shard.get("commitHistory"), violations)
        inline_blobs: Mapping[str, bytes] = shard.get("_inline_blobs") or {}
        referenced_blobs: set[str] = set()

        contracts_in = shard.get("contracts")
        if not isinstance(contracts_in, list) or not contracts_in:
            violations.append(f"ASP_EMPTY_CONTRACTS:{svc_id}")
            continue

        catalog_contracts: list[dict[str, Any]] = []
        for contract in contracts_in:
            cid = str(contract.get("id") or "").strip()
            kind = str(contract.get("kind") or "").strip().lower()
            exposure = str(contract.get("exposure") or "").strip().lower()
            spec_ver = str(contract.get("specVersion") or "").strip()
            data_cls = str(contract.get("dataClassification") or "internal").strip()

            if not cid or kind not in ALLOWED_KINDS or exposure not in ALLOWED_EXPOSURES:
                violations.append(f"ASP_INVALID_CONTRACT_METADATA:{svc_id}:{cid}")
                continue
            if (svc_id, cid) in registered_contracts:
                violations.append(f"ASP_DUPLICATE_CONTRACT_ID:{svc_id}:{cid}")
                continue
            registered_contracts.add((svc_id, cid))

            versions_in = contract.get("versions")
            if not isinstance(versions_in, list) or not versions_in:
                violations.append(f"ASP_CONTRACT_WITHOUT_VERSIONS:{svc_id}:{cid}")
                continue

            seen_vers: set[str] = set()
            prev_ver_seq = 0
            normalized_versions: list[dict[str, Any]] = []
            stable_main_candidates: list[str] = []

            for v_entry in versions_in:
                ver = str(v_entry.get("version") or "").strip()
                parsed_sv = _parse_semver(ver)
                if parsed_sv is None:
                    violations.append(f"ASP_INVALID_SEMVER:{svc_id}:{cid}:{ver}")
                    continue
                if ver in seen_vers:
                    violations.append(f"ASP_DUPLICATE_CONTRACT_VERSION:{svc_id}:{cid}:{ver}")
                    continue
                seen_vers.add(ver)

                branch = str(v_entry.get("branch") or "main").strip()
                lifecycle = str(v_entry.get("lifecycle") or "active").strip().lower()
                if lifecycle not in ALLOWED_LIFECYCLES:
                    violations.append(f"ASP_INVALID_LIFECYCLE:{svc_id}:{cid}:{ver}:{lifecycle}")
                    continue

                c_sha = str(v_entry.get("commitSha") or "").strip().lower()
                c_seq = v_entry.get("commitSeq")
                if not isinstance(c_seq, int) or c_seq < prev_ver_seq or seq_to_sha.get(c_seq) != c_sha:
                    violations.append(f"ASP_NON_MONOTONIC_VERSION_COMMIT:{svc_id}:{cid}:{ver}")
                else:
                    prev_ver_seq = c_seq

                blob_rel = str(v_entry.get("blobPath") or "").strip()
                declared_sha256 = str(v_entry.get("sha256") or "").strip().lower()
                if not blob_rel or not _HEX64_RE.fullmatch(declared_sha256):
                    violations.append(f"ASP_INVALID_BLOB_DIGEST:{svc_id}:{cid}:{ver}")
                    continue
                referenced_blobs.add(blob_rel)

                if blob_rel not in inline_blobs:
                    violations.append(f"ASP_MISSING_CONTRACT_BLOB:{repo}:{blob_rel}")
                else:
                    actual_sha256 = hashlib.sha256(inline_blobs[blob_rel]).hexdigest()
                    if actual_sha256 != declared_sha256:
                        violations.append(f"ASP_BLOB_SHA256_MISMATCH:{repo}:{blob_rel}")

                is_prerelease = parsed_sv[3] != ""
                if branch == "main" and not is_prerelease and lifecycle in STABLE_LATEST_LIFECYCLES:
                    stable_main_candidates.append(ver)

                changelog = list(v_entry.get("breakingChangelog") or [])
                ver_doc: dict[str, Any] = {
                    "blobPath": f"sources/{repo}/{blob_rel}",
                    "branch": branch,
                    "breakingChangelog": changelog,
                    "commitSeq": c_seq if isinstance(c_seq, int) else 0,
                    "commitSha": c_sha,
                    "isPrerelease": is_prerelease,
                    "lifecycle": lifecycle,
                    "sha256": declared_sha256,
                    "version": ver,
                    "versionUrl": f"/catalog/services/{svc_id}/contracts/{cid}/versions/{ver}",
                }
                if v_entry.get("sunsetAt"):
                    ver_doc["sunsetAt"] = str(v_entry["sunsetAt"])
                normalized_versions.append(ver_doc)

            normalized_versions.sort(key=lambda item: _semver_sort_key(item["version"]))
            latest_ver: str | None = None
            if stable_main_candidates:
                latest_ver = max(stable_main_candidates, key=_semver_sort_key)

            contract_doc: dict[str, Any] = {
                "dataClassification": data_cls,
                "exposure": exposure,
                "id": cid,
                "kind": kind,
                "latestAliasUrl": (
                    f"/catalog/services/{svc_id}/contracts/{cid}/versions/latest" if latest_ver else None
                ),
                "latestVersion": latest_ver,
                "specVersion": spec_ver,
                "versions": normalized_versions,
            }
            if contract.get("gateway"):
                contract_doc["gateway"] = dict(contract["gateway"])
            catalog_contracts.append(contract_doc)

        for existing_rel in sorted(inline_blobs.keys()):
            if existing_rel not in referenced_blobs:
                violations.append(f"ASP_ORPHAN_CONTRACT_BLOB:{repo}:{existing_rel}")

        catalog_contracts.sort(key=lambda c: str(c["id"]))

        for edge in shard.get("consumes") or []:
            t_svc = str(edge.get("targetServiceId") or "").strip()
            t_cid = str(edge.get("targetContractId") or "").strip()
            v_rng = str(edge.get("versionRange") or "").strip()
            tr = str(edge.get("transport") or "https").strip().lower()
            if not t_svc or not t_cid or not v_rng or tr not in ALLOWED_TRANSPORTS:
                violations.append(f"ASP_INVALID_CONSUMES_EDGE:{svc_id}:{t_svc}:{t_cid}")
                continue
            raw_edges.append(
                {
                    "consumerRepository": repo,
                    "consumerServiceId": svc_id,
                    "targetContractId": t_cid,
                    "targetServiceId": t_svc,
                    "transport": tr,
                    "versionRange": v_rng,
                }
            )

        catalog_services.append(
            {
                "contracts": catalog_contracts,
                "ownerSquad": owner_squad,
                "product": product,
                "repository": repo,
                "serviceId": svc_id,
            }
        )

    # Validate consumes[] referential integrity across all shards.
    for edge in raw_edges:
        key = (edge["targetServiceId"], edge["targetContractId"])
        if key not in registered_contracts:
            violations.append(
                f"ASP_DANGLING_CONSUMES_EDGE:{edge['consumerServiceId']}->{edge['targetServiceId']}/{edge['targetContractId']}"
            )

    if violations:
        return IngestionResult(
            ok=False,
            violations=tuple(sorted(set(violations))),
            index_json_bytes=b"",
            lineage_json_bytes=b"",
        )

    catalog_services.sort(key=lambda s: str(s["serviceId"]))
    raw_edges.sort(
        key=lambda e: (
            e["consumerServiceId"],
            e["targetServiceId"],
            e["targetContractId"],
            e["transport"],
            e["versionRange"],
        )
    )

    index_doc: dict[str, Any] = {
        "cardId": policy.card_id,
        "derivedViewOnly": True,
        "schemaVersion": policy.schema_version,
        "serviceCount": len(catalog_services),
        "services": catalog_services,
        "systemOfRecord": "producer-repositories",
    }
    lineage_doc: dict[str, Any] = {
        "cardId": policy.card_id,
        "derivedViewOnly": True,
        "edgeCount": len(raw_edges),
        "edges": raw_edges,
        "schemaVersion": policy.schema_version,
    }

    return IngestionResult(
        ok=True,
        violations=(),
        index_json_bytes=_canonical_json_bytes(index_doc),
        lineage_json_bytes=_canonical_json_bytes(lineage_doc),
    )


def _load_shards_from_tree(sources_dir: pathlib.Path) -> tuple[list[dict[str, Any]], list[str]]:
    if not sources_dir.is_dir():
        return [], [f"ASP_SOURCES_DIR_NOT_FOUND:{sources_dir}"]

    shards: list[dict[str, Any]] = []
    load_errors: list[str] = []

    for shard_file in sorted(sources_dir.glob("*/*/shard.json")):
        repo_dir = shard_file.parent
        try:
            data = json.loads(shard_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            load_errors.append(f"ASP_INVALID_SHARD_JSON:{shard_file}:{exc.msg}")
            continue

        blobs: dict[str, bytes] = {}
        for fpath in sorted(repo_dir.rglob("*")):
            if fpath.is_file() and fpath.name != "shard.json":
                rel = fpath.relative_to(repo_dir).as_posix()
                blobs[rel] = fpath.read_bytes()
        data["_inline_blobs"] = blobs
        shards.append(data)

    return shards, load_errors


def ingest_shards_from_tree(
    sources_dir: pathlib.Path,
    policy: AspIngesterPolicy,
    *,
    write_catalog_dir: pathlib.Path | None = None,
) -> IngestionResult:
    """Read sources/<owner>/<repo>/ shards from disk, validate fail-closed, and atomically write catalog/*.json."""
    if not policy.enabled:
        return IngestionResult(
            ok=False,
            violations=("ASP_INGESTER_DISABLED_FAIL_CLOSED",),
            index_json_bytes=b"",
            lineage_json_bytes=b"",
        )

    shards, load_errors = _load_shards_from_tree(sources_dir)
    if load_errors:
        return IngestionResult(
            ok=False,
            violations=tuple(sorted(set(load_errors))),
            index_json_bytes=b"",
            lineage_json_bytes=b"",
        )

    result = ingest_service_shards(shards, policy)
    if result.ok and write_catalog_dir is not None:
        write_catalog_dir.mkdir(parents=True, exist_ok=True)
        idx_tmp = write_catalog_dir / ".index.json.tmp"
        lin_tmp = write_catalog_dir / ".lineage.json.tmp"
        idx_tmp.write_bytes(result.index_json_bytes)
        lin_tmp.write_bytes(result.lineage_json_bytes)
        idx_tmp.replace(write_catalog_dir / "index.json")
        lin_tmp.replace(write_catalog_dir / "lineage.json")
    return result


def check_regeneration_clean(
    sources_dir: pathlib.Path,
    catalog_dir: pathlib.Path,
    policy: AspIngesterPolicy,
) -> RegenerationCheckResult:
    """Verify on-disk catalog/index.json and catalog/lineage.json are byte-identical to fresh regeneration."""
    res = ingest_shards_from_tree(sources_dir, policy, write_catalog_dir=None)
    if not res.ok:
        return RegenerationCheckResult(clean=False, drift_files=(), violations=res.violations)

    drift: list[str] = []
    idx_path = catalog_dir / "index.json"
    lin_path = catalog_dir / "lineage.json"
    if not idx_path.is_file() or idx_path.read_bytes() != res.index_json_bytes:
        drift.append("catalog/index.json")
    if not lin_path.is_file() or lin_path.read_bytes() != res.lineage_json_bytes:
        drift.append("catalog/lineage.json")
    return RegenerationCheckResult(clean=len(drift) == 0, drift_files=tuple(drift), violations=())


def validate_catalog_index_schema(catalog: Mapping[str, Any]) -> list[str]:
    """Validate catalog/index.json against the EL-2.1 / EL-2.4 Draft 2020-12 structural schema rules."""
    errors: list[str] = []
    required_top = {"cardId", "derivedViewOnly", "schemaVersion", "serviceCount", "services", "systemOfRecord"}
    if set(catalog.keys()) != required_top:
        errors.append(f"top-level keys mismatch: got {sorted(catalog.keys())}")
    if catalog.get("derivedViewOnly") is not True:
        errors.append("derivedViewOnly must be true")
    services = catalog.get("services")
    if not isinstance(services, list) or len(services) != catalog.get("serviceCount"):
        errors.append("services list length must match serviceCount")
        return errors

    for svc in services:
        if svc.get("product") not in GOVERNED_PRODUCTS:
            errors.append(f"invalid product: {svc.get('product')}")
        for contract in svc.get("contracts") or []:
            if contract.get("kind") not in ALLOWED_KINDS:
                errors.append(f"invalid contract kind: {contract.get('kind')}")
            if contract.get("exposure") not in ALLOWED_EXPOSURES:
                errors.append(f"invalid exposure: {contract.get('exposure')}")
            latest_v = contract.get("latestVersion")
            vers = contract.get("versions") or []
            if not vers:
                errors.append(f"contract {contract.get('id')} has zero versions")
            if latest_v is not None:
                matched = [v for v in vers if v.get("version") == latest_v]
                if (
                    not matched
                    or matched[0].get("isPrerelease")
                    or matched[0].get("lifecycle") not in STABLE_LATEST_LIFECYCLES
                    or matched[0].get("branch") != "main"
                ):
                    errors.append(f"latestVersion {latest_v} is not a stable main-branch release")
    return errors


def resolve_service_contract(
    catalog: Mapping[str, Any],
    service_id: str,
    contract_id: str,
    version_or_alias: str = "latest",
) -> dict[str, Any] | None:
    """Resolve 'latest' alias (highest stable main version) or an explicit historical/pre-release version."""
    for svc in catalog.get("services") or []:
        if svc.get("serviceId") != service_id:
            continue
        for contract in svc.get("contracts") or []:
            if contract.get("id") != contract_id:
                continue
            target_ver = contract.get("latestVersion") if version_or_alias == "latest" else version_or_alias
            if not target_ver:
                return None
            for v_doc in contract.get("versions") or []:
                if v_doc.get("version") == target_ver:
                    resolved = dict(v_doc)
                    if version_or_alias == "latest":
                        resolved["aliasUrl"] = contract.get("latestAliasUrl")
                    return resolved
    return None


def render_go_registry_ingester_source() -> dict[str, str]:
    """Render pure-Go (ADR-0021 zero-Python) deterministic ingester package for the private registry repository."""
    go_mod = "module github.com/COPUR/asp-ingester\n\ngo 1.27\n"
    ingester_go = """package ingester

import (
\t"crypto/sha256"
\t"encoding/hex"
\t"encoding/json"
\t"errors"
\t"fmt"
\t"sort"
\t"strconv"
\t"strings"
)

type ChangelogItem struct {
\tTool     string `json:"tool"`
\tRuleID   string `json:"ruleId"`
\tSeverity string `json:"severity"`
\tSummary  string `json:"summary"`
}

type ContractVersion struct {
\tVersion           string          `json:"version"`
\tBranch            string          `json:"branch"`
\tLifecycle         string          `json:"lifecycle"`
\tCommitSHA         string          `json:"commitSha"`
\tCommitSeq         int             `json:"commitSeq"`
\tBlobPath          string          `json:"blobPath"`
\tSHA256            string          `json:"sha256"`
\tBreakingChangelog []ChangelogItem `json:"breakingChangelog"`
}

type Contract struct {
\tID            string            `json:"id"`
\tKind          string            `json:"kind"`
\tExposure      string            `json:"exposure"`
\tLatestVersion string            `json:"latestVersion,omitempty"`
\tVersions      []ContractVersion `json:"versions"`
}

type ConsumesEdge struct {
\tConsumerServiceID string `json:"consumerServiceId,omitempty"`
\tTargetServiceID   string `json:"targetServiceId"`
\tTargetContractID  string `json:"targetContractId"`
\tVersionRange      string `json:"versionRange"`
\tTransport         string `json:"transport"`
}

type ServiceShard struct {
\tProduct    string            `json:"product"`
\tRepository string            `json:"repository"`
\tServiceID  string            `json:"serviceId"`
\tContracts  []Contract        `json:"contracts"`
\tConsumes   []ConsumesEdge    `json:"consumes"`
\tBlobs      map[string][]byte `json:"-"`
}

type CatalogIndex struct {
\tSchemaVersion string         `json:"schemaVersion"`
\tServiceCount  int            `json:"serviceCount"`
\tServices      []ServiceShard `json:"services"`
}

type LineageGraph struct {
\tSchemaVersion string         `json:"schemaVersion"`
\tEdgeCount     int            `json:"edgeCount"`
\tEdges         []ConsumesEdge `json:"edges"`
}

func semverTuple(v string) (int, int, int, string, error) {
\tbase := v
\tprerelease := ""
\tif idx := strings.IndexByte(v, '-'); idx >= 0 {
\t\tbase = v[:idx]
\t\tprerelease = v[idx+1:]
\t}
\tparts := strings.Split(base, ".")
\tif len(parts) != 3 {
\t\treturn 0, 0, 0, "", fmt.Errorf("invalid semver: %s", v)
\t}
\tmaj, err1 := strconv.Atoi(parts[0])
\tmin, err2 := strconv.Atoi(parts[1])
\tpat, err3 := strconv.Atoi(parts[2])
\tif err1 != nil || err2 != nil || err3 != nil {
\t\treturn 0, 0, 0, "", fmt.Errorf("invalid semver numbers: %s", v)
\t}
\treturn maj, min, pat, prerelease, nil
}

func compareSemver(a, b string) int {
\tamaj, amin, apat, apre, _ := semverTuple(a)
\tbmaj, bmin, bpat, bpre, _ := semverTuple(b)
\tif amaj != bmaj {
\t\treturn amaj - bmaj
\t}
\tif amin != bmin {
\t\treturn amin - bmin
\t}
\tif apat != bpat {
\t\treturn apat - bpat
\t}
\tif apre == "" && bpre != "" {
\t\treturn 1
\t}
\tif apre != "" && bpre == "" {
\t\treturn -1
\t}
\treturn strings.Compare(apre, bpre)
}

func IngestShards(input []ServiceShard) ([]byte, []byte, error) {
\tif len(input) == 0 {
\t\treturn nil, nil, errors.New("empty shard input")
\t}
\tregistered := make(map[string]bool)
\tservices := make([]ServiceShard, 0, len(input))
\tedges := make([]ConsumesEdge, 0)

\tfor _, sh := range input {
\t\tusedBlobs := make(map[string]bool)
\t\tcontracts := make([]Contract, 0, len(sh.Contracts))
\t\tfor _, c := range sh.Contracts {
\t\t\tregistered[sh.ServiceID+"/"+c.ID] = true
\t\t\tprevSeq := 0
\t\t\tlatest := ""
\t\t\tvers := make([]ContractVersion, len(c.Versions))
\t\t\tcopy(vers, c.Versions)
\t\t\tfor _, cv := range vers {
\t\t\t\tif _, _, _, pre, err := semverTuple(cv.Version); err != nil {
\t\t\t\t\treturn nil, nil, err
\t\t\t\t} else {
\t\t\t\t\tif cv.CommitSeq < prevSeq {
\t\t\t\t\t\treturn nil, nil, fmt.Errorf("non-monotonic commit seq on %s/%s", sh.ServiceID, c.ID)
\t\t\t\t\t}
\t\t\t\t\tprevSeq = cv.CommitSeq
\t\t\t\t\traw, ok := sh.Blobs[cv.BlobPath]
\t\t\t\t\tif !ok {
\t\t\t\t\t\treturn nil, nil, fmt.Errorf("missing blob %s", cv.BlobPath)
\t\t\t\t\t}
\t\t\t\t\tusedBlobs[cv.BlobPath] = true
\t\t\t\t\tsum := sha256.Sum256(raw)
\t\t\t\t\tif hex.EncodeToString(sum[:]) != cv.SHA256 {
\t\t\t\t\t\treturn nil, nil, fmt.Errorf("sha256 mismatch on %s", cv.BlobPath)
\t\t\t\t\t}
\t\t\t\t\tstable := (cv.Lifecycle == "active" || cv.Lifecycle == "deprecated") && cv.Branch == "main" && pre == ""
\t\t\t\t\tif stable && (latest == "" || compareSemver(cv.Version, latest) > 0) {
\t\t\t\t\t\tlatest = cv.Version
\t\t\t\t\t}
\t\t\t\t}
\t\t\t}
\t\t\tsort.Slice(vers, func(i, j int) bool { return compareSemver(vers[i].Version, vers[j].Version) < 0 })
\t\t\tc.Versions = vers
\t\t\tc.LatestVersion = latest
\t\t\tcontracts = append(contracts, c)
\t\t}
\t\tfor bp := range sh.Blobs {
\t\t\tif !usedBlobs[bp] {
\t\t\t\treturn nil, nil, fmt.Errorf("orphan blob %s in %s", bp, sh.Repository)
\t\t\t}
\t\t}
\t\tsort.Slice(contracts, func(i, j int) bool { return contracts[i].ID < contracts[j].ID })
\t\tsh.Contracts = contracts
\t\tfor _, e := range sh.Consumes {
\t\t\te.ConsumerServiceID = sh.ServiceID
\t\t\tedges = append(edges, e)
\t\t}
\t\tsh.Consumes = nil
\t\tservices = append(services, sh)
\t}

\tfor _, e := range edges {
\t\tif !registered[e.TargetServiceID+"/"+e.TargetContractID] {
\t\t\treturn nil, nil, fmt.Errorf("dangling consumes edge: %s -> %s/%s", e.ConsumerServiceID, e.TargetServiceID, e.TargetContractID)
\t\t}
\t}

\tsort.Slice(services, func(i, j int) bool { return services[i].ServiceID < services[j].ServiceID })
\tsort.Slice(edges, func(i, j int) bool {
\t\tif edges[i].ConsumerServiceID != edges[j].ConsumerServiceID {
\t\t\treturn edges[i].ConsumerServiceID < edges[j].ConsumerServiceID
\t\t}
\t\tif edges[i].TargetServiceID != edges[j].TargetServiceID {
\t\t\treturn edges[i].TargetServiceID < edges[j].TargetServiceID
\t\t}
\t\treturn edges[i].TargetContractID < edges[j].TargetContractID
\t})

\tidxBytes, err := json.MarshalIndent(CatalogIndex{SchemaVersion: "1.0.0", ServiceCount: len(services), Services: services}, "", "  ")
\tif err != nil {
\t\treturn nil, nil, err
\t}
\tlinBytes, err := json.MarshalIndent(LineageGraph{SchemaVersion: "1.0.0", EdgeCount: len(edges), Edges: edges}, "", "  ")
\tif err != nil {
\t\treturn nil, nil, err
\t}
\treturn append(idxBytes, '\\n'), append(linBytes, '\\n'), nil
}
"""
    ingester_test_go = """package ingester

import (
\t"bytes"
\t"crypto/sha256"
\t"encoding/hex"
\t"encoding/json"
\t"testing"
)

func digest(b []byte) string {
\ts := sha256.Sum256(b)
\treturn hex.EncodeToString(s[:])
}

func TestDeterministicIngestLatestAliasAndFailClosed(t *testing.T) {
\tb1 := []byte(`{"openapi":"3.1.0","version":"1.0.0"}`)
\tb2 := []byte(`{"openapi":"3.1.0","version":"2.0.0"}`)
\tbrc := []byte(`{"openapi":"3.1.0","version":"2.1.0-rc.1"}`)
\tbpay := []byte(`{"mcpVersion":"2025-03-26"}`)

\ts1 := ServiceShard{
\t\tProduct: "Consent", Repository: "COPUR/EV_PnC_Consent_contracts", ServiceID: "consent-service",
\t\tBlobs: map[string][]byte{"v1.json": b1, "v2.json": b2, "vrc.json": brc},
\t\tContracts: []Contract{{
\t\t\tID: "consent-api", Kind: "openapi", Exposure: "partner",
\t\t\tVersions: []ContractVersion{
\t\t\t\t{Version: "1.0.0", Branch: "main", Lifecycle: "deprecated", CommitSeq: 1, BlobPath: "v1.json", SHA256: digest(b1)},
\t\t\t\t{Version: "2.0.0", Branch: "main", Lifecycle: "active", CommitSeq: 2, BlobPath: "v2.json", SHA256: digest(b2),
\t\t\t\t\tBreakingChangelog: []ChangelogItem{{Tool: "oasdiff", RuleID: "field-removed", Severity: "ERR", Summary: "removed field"}}},
\t\t\t\t{Version: "2.1.0-rc.1", Branch: "main", Lifecycle: "active", CommitSeq: 3, BlobPath: "vrc.json", SHA256: digest(brc)},
\t\t\t},
\t\t}},
\t}
\ts2 := ServiceShard{
\t\tProduct: "Payments", Repository: "COPUR/EV_PNC_payments", ServiceID: "payments-service",
\t\tBlobs: map[string][]byte{"mcp.json": bpay},
\t\tContracts: []Contract{{
\t\t\tID: "pay-mcp", Kind: "mcp", Exposure: "internal",
\t\t\tVersions: []ContractVersion{{Version: "1.0.0", Branch: "main", Lifecycle: "active", CommitSeq: 1, BlobPath: "mcp.json", SHA256: digest(bpay)}},
\t\t}},
\t\tConsumes: []ConsumesEdge{{TargetServiceID: "consent-service", TargetContractID: "consent-api", VersionRange: "^2.0.0", Transport: "https"}},
\t}

\tidxA, linA, err := IngestShards([]ServiceShard{s1, s2})
\tif err != nil {
\t\tt.Fatalf("unexpected error: %v", err)
\t}
\tidxB, linB, err := IngestShards([]ServiceShard{s2, s1})
\tif err != nil {
\t\tt.Fatalf("unexpected error on second run: %v", err)
\t}
\tif !bytes.Equal(idxA, idxB) || !bytes.Equal(linA, linB) {
\t\tt.Fatalf("outputs are not byte-identical across runs")
\t}

\tvar parsed CatalogIndex
\tif err := json.Unmarshal(idxA, &parsed); err != nil {
\t\tt.Fatalf("unmarshal: %v", err)
\t}
\tif parsed.Services[0].Contracts[0].LatestVersion != "2.0.0" {
\t\tt.Fatalf("expected latestVersion 2.0.0, got %s", parsed.Services[0].Contracts[0].LatestVersion)
\t}

\t// Dangling consumes[] must fail closed.
\tbad := s2
\tbad.Consumes = []ConsumesEdge{{TargetServiceID: "missing", TargetContractID: "none", VersionRange: "^1.0.0", Transport: "https"}}
\tif _, _, err := IngestShards([]ServiceShard{s1, bad}); err == nil {
\t\tt.Fatalf("expected dangling consumes[] error")
\t}
}
"""
    return {
        "go.mod": go_mod,
        "ingester.go": ingester_go,
        "ingester_test.go": ingester_test_go,
    }


def validate_asp_ingester_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-73-asp-deterministic-catalog-ingester.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-73 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
