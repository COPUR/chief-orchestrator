"""PLT-792 (UC-PLT-792 / parent PLT-749): Temporal memory bounds validator and bounded-memory audit streaming.

Validates Temporal server container and history-cache bounds across production (`compose.yml`),
acceptance (`compose.acceptance.yml`), and `config/dynamicconfig/development-sql.yaml`, and provides
O(1)-memory streaming and bounded backward-chunk readers for hash-chained JSONL audit logs.
Zero Redis, zero new runtime dependencies.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any, Callable, Iterator, Mapping

import yaml

from . import container_limits as CL

SUPPORTED_HISTORY_CACHE_KEYS = frozenset(
    {
        "history.cacheInitialSize",
        "history.cacheMaxSize",
        "history.cacheTTL",
        "history.eventsCacheInitialSize",
        "history.eventsCacheMaxSize",
        "history.eventsCacheTTL",
    }
)

_MEM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmg]i?b?|[kmg]|b)?\s*$", re.IGNORECASE)
_MEM_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1000,
    "ki": 1024,
    "kib": 1024,
    "m": 1024 * 1024,
    "mb": 1000 * 1000,
    "mi": 1024 * 1024,
    "mib": 1024 * 1024,
    "g": 1024 * 1024 * 1024,
    "gb": 1000 * 1000 * 1000,
    "gi": 1024 * 1024 * 1024,
    "gib": 1024 * 1024 * 1024,
}
_DUR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)\s*$", re.IGNORECASE)
_DUR_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}

MAX_CONTAINER_MEM_BYTES = 1024 * 1024 * 1024  # 1 GiB upper ceiling per Temporal server container
MAX_GOMEMLIMIT_RATIO = 0.90
MAX_PER_SHARD_CACHE = 512
MAX_TOTAL_HOST_CACHE = 1024
MAX_CACHE_TTL_S = 3600.0


def parse_mem_bytes(value: Any) -> int | None:
    """Parse Docker/Go memory strings (e.g. '448m', '350MiB', '1GiB') into bytes."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    m = _MEM_RE.match(str(value))
    if not m:
        return None
    unit = (m.group(2) or "").lower()
    if unit not in _MEM_UNITS:
        return None
    total = int(float(m.group(1)) * _MEM_UNITS[unit])
    return total if total > 0 else None


def parse_duration_seconds(value: Any) -> float | None:
    """Parse Go duration strings (e.g. '15m', '30s', '1h') into positive seconds."""
    if value is None or isinstance(value, bool):
        return None
    m = _DUR_RE.match(str(value))
    if not m:
        return None
    secs = float(m.group(1)) * _DUR_UNITS[m.group(2).lower()]
    return secs if secs > 0 else None


def _extract_dc_value(entry: Any) -> Any:
    if isinstance(entry, list) and entry and isinstance(entry[0], Mapping):
        return entry[0].get("value")
    return None


def validate_dynamic_config(path: str | pathlib.Path) -> dict[str, Any]:
    """Validate Temporal 1.32.2 history-cache dynamic configuration keys and bounds."""
    p = pathlib.Path(path)
    if not p.is_file():
        return {"ok": False, "path": str(p), "values": {}, "violations": [f"dynamic config missing: {p.name}"]}
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, Mapping):
        return {"ok": False, "path": str(p), "values": {}, "violations": ["dynamic config must be a YAML mapping"]}

    violations: list[str] = []
    values: dict[str, Any] = {}

    for key in sorted(doc.keys()):
        ks = str(key)
        if ks.startswith("history.") and "cache" in ks.lower() and ks not in SUPPORTED_HISTORY_CACHE_KEYS:
            violations.append(f"unsupported or unrecognized history cache key: {ks}")

    for key in sorted(SUPPORTED_HISTORY_CACHE_KEYS):
        if key not in doc:
            violations.append(f"missing required dynamic config key: {key}")
            continue
        val = _extract_dc_value(doc[key])
        if val is None:
            violations.append(f"dynamic config key {key} must define a list entry with 'value'")
            continue
        values[key] = val

    for size_key in (
        "history.cacheInitialSize",
        "history.cacheMaxSize",
        "history.eventsCacheInitialSize",
        "history.eventsCacheMaxSize",
    ):
        if size_key in values:
            val = values[size_key]
            if not isinstance(val, int) or isinstance(val, bool) or val <= 0 or val > MAX_PER_SHARD_CACHE:
                violations.append(f"{size_key} must be an integer in 1..{MAX_PER_SHARD_CACHE}, got {val!r}")

    if (
        isinstance(values.get("history.cacheInitialSize"), int)
        and isinstance(values.get("history.cacheMaxSize"), int)
        and values["history.cacheInitialSize"] > values["history.cacheMaxSize"]
    ):
        violations.append("history.cacheInitialSize must be <= history.cacheMaxSize")

    if (
        isinstance(values.get("history.eventsCacheInitialSize"), int)
        and isinstance(values.get("history.eventsCacheMaxSize"), int)
        and values["history.eventsCacheInitialSize"] > values["history.eventsCacheMaxSize"]
    ):
        violations.append("history.eventsCacheInitialSize must be <= history.eventsCacheMaxSize")

    for ttl_key in ("history.cacheTTL", "history.eventsCacheTTL"):
        if ttl_key in values:
            secs = parse_duration_seconds(values[ttl_key])
            if secs is None or secs > MAX_CACHE_TTL_S:
                violations.append(f"{ttl_key} must be a valid duration <= 1h, got {values[ttl_key]!r}")

    return {"ok": len(violations) == 0, "path": str(p), "values": values, "violations": violations}


def _env_map(svc: Mapping[str, Any]) -> dict[str, str]:
    raw = svc.get("environment") or {}
    if isinstance(raw, Mapping):
        return {str(k): str(v) for k, v in raw.items()}
    out: dict[str, str] = {}
    for item in raw:
        s = str(item)
        if "=" in s:
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def validate_compose_temporal_bounds(
    compose_path: str | pathlib.Path,
    *,
    service_name: str,
    dynamic_config_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Validate container memory, GOMEMLIMIT headroom, shards, and dynamic config wiring for a Temporal service."""
    cp = pathlib.Path(compose_path)
    if not cp.is_file():
        return {"ok": False, "service": service_name, "violations": [f"compose file missing: {cp.name}"]}

    doc = CL.load_compose(cp)
    svc = (doc.get("services") or {}).get(service_name)
    if not isinstance(svc, Mapping):
        return {"ok": False, "service": service_name, "violations": [f"service {service_name!r} missing in {cp.name}"]}

    violations: list[str] = []
    mem_bytes = parse_mem_bytes(svc.get("mem_limit"))
    if mem_bytes is None:
        violations.append(f"{service_name}: missing or invalid mem_limit")
    elif mem_bytes > MAX_CONTAINER_MEM_BYTES:
        violations.append(f"{service_name}: mem_limit exceeds 1 GiB ceiling")

    env = _env_map(svc)
    go_bytes = parse_mem_bytes(env.get("GOMEMLIMIT"))
    if go_bytes is None:
        violations.append(f"{service_name}: missing or invalid GOMEMLIMIT")
    elif mem_bytes is not None:
        if go_bytes >= mem_bytes:
            violations.append(f"{service_name}: GOMEMLIMIT ({go_bytes}) must be strictly less than mem_limit ({mem_bytes})")
        elif go_bytes > int(mem_bytes * MAX_GOMEMLIMIT_RATIO):
            violations.append(f"{service_name}: GOMEMLIMIT leaves less than 10% headroom below mem_limit")

    shards_raw = env.get("NUM_HISTORY_SHARDS", "").strip()
    num_shards: int | None = None
    try:
        num_shards = int(shards_raw)
        if num_shards <= 0:
            raise ValueError("non-positive")
    except ValueError:
        violations.append(f"{service_name}: missing or invalid NUM_HISTORY_SHARDS={shards_raw!r}")
        num_shards = None

    dc_env = env.get("DYNAMIC_CONFIG_FILE_PATH", "").strip()
    if not dc_env:
        violations.append(f"{service_name}: missing DYNAMIC_CONFIG_FILE_PATH")

    vols = [str(v) for v in (svc.get("volumes") or [])]
    if not any("dynamicconfig" in v for v in vols):
        violations.append(f"{service_name}: missing dynamicconfig volume mount")

    if dynamic_config_path is not None:
        dc_res = validate_dynamic_config(dynamic_config_path)
        violations.extend(dc_res["violations"])
        if num_shards is not None:
            for k in ("history.cacheMaxSize", "history.eventsCacheMaxSize"):
                max_sz = dc_res["values"].get(k)
                if isinstance(max_sz, int) and num_shards * max_sz > MAX_TOTAL_HOST_CACHE:
                    violations.append(
                        f"{service_name}: {num_shards} shards * {k}={max_sz} exceeds host cap {MAX_TOTAL_HOST_CACHE}"
                    )

    return {
        "ok": len(violations) == 0,
        "service": service_name,
        "mem_limit_bytes": mem_bytes,
        "gomemlimit_bytes": go_bytes,
        "num_shards": num_shards,
        "violations": violations,
    }


def validate_all_temporal_deployments(root: str | pathlib.Path | None = None) -> dict[str, Any]:
    """Validate production and acceptance Temporal compose deployments plus shared dynamic config."""
    base = pathlib.Path(root) if root is not None else pathlib.Path(__file__).resolve().parents[2]
    dc_path = base / "config" / "dynamicconfig" / "development-sql.yaml"
    dc_res = validate_dynamic_config(dc_path)
    prod_res = validate_compose_temporal_bounds(
        base / "compose.yml",
        service_name="temporal",
        dynamic_config_path=dc_path,
    )
    acc_res = validate_compose_temporal_bounds(
        base / "compose.acceptance.yml",
        service_name="acc-temporal",
        dynamic_config_path=dc_path,
    )
    violations = list(dict.fromkeys([*dc_res["violations"], *prod_res["violations"], *acc_res["violations"]]))
    return {
        "ok": len(violations) == 0,
        "dynamic_config": dc_res,
        "deployments": {"production": prod_res, "acceptance": acc_res},
        "violations": violations,
    }


# ---------------------------------------------------------------------------
# FP2: Bounded-memory JSONL streaming and hash-chain verification helpers
# ---------------------------------------------------------------------------

def iter_jsonl_lines(path: pathlib.Path) -> Iterator[str]:
    """Yield non-empty lines from a JSONL file in O(1) memory."""
    if not path.is_file():
        return
    with path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if line:
                yield line


def read_last_nonempty_line(path: pathlib.Path, *, chunk_size: int = 8192) -> str | None:
    """Read the last non-empty line by seeking backward from EOF in bounded chunks."""
    if not path.is_file():
        return None
    size = path.stat().st_size
    if size == 0:
        return None
    step = max(256, int(chunk_size))
    with path.open("rb") as fh:
        pos = size
        carry = b""
        while pos > 0:
            read_sz = min(step, pos)
            pos -= read_sz
            fh.seek(pos, os.SEEK_SET)
            buf = fh.read(read_sz) + carry
            lines = buf.split(b"\n")
            carry = lines[0]
            for raw in reversed(lines[1:]):
                stripped = raw.strip()
                if stripped:
                    return stripped.decode("utf-8")
        final = carry.strip()
        return final.decode("utf-8") if final else None


def read_recent_jsonl(
    path: pathlib.Path,
    *,
    limit: int = 50,
    chunk_size: int = 8192,
) -> list[dict[str, Any]]:
    """Read up to the last `limit` JSON objects using bounded backward chunks (chronological order)."""
    cap = max(1, int(limit))
    if not path.is_file():
        return []
    size = path.stat().st_size
    if size == 0:
        return []
    step = max(256, int(chunk_size))
    collected: list[dict[str, Any]] = []
    with path.open("rb") as fh:
        pos = size
        carry = b""
        while pos > 0 and len(collected) < cap:
            read_sz = min(step, pos)
            pos -= read_sz
            fh.seek(pos, os.SEEK_SET)
            buf = fh.read(read_sz) + carry
            lines = buf.split(b"\n")
            carry = lines[0]
            for raw in reversed(lines[1:]):
                stripped = raw.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if isinstance(obj, dict):
                    collected.append(obj)
                    if len(collected) >= cap:
                        break
        if len(collected) < cap:
            final = carry.strip()
            if final:
                try:
                    obj = json.loads(final.decode("utf-8"))
                    if isinstance(obj, dict):
                        collected.append(obj)
                except (UnicodeDecodeError, ValueError):
                    pass
    collected.reverse()
    return collected


def verify_hash_chain_stream(
    path: pathlib.Path,
    *,
    prev_field: str,
    hash_field: str,
    hash_fn: Callable[[str, dict[str, Any]], str],
    genesis: str = "0" * 64,
) -> bool:
    """Verify a hash-chained JSONL audit log line-by-line in O(1) memory."""
    if not path.is_file():
        return True
    prev = genesis
    for line in iter_jsonl_lines(path):
        try:
            rec = json.loads(line)
        except ValueError:
            return False
        if not isinstance(rec, dict):
            return False
        if rec.get(prev_field) != prev:
            return False
        expected = hash_fn(prev, rec)
        if rec.get(hash_field) != expected:
            return False
        prev = str(rec[hash_field])
    return True
