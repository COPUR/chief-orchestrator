"""Local host Docker / MCP Toolkit / tooling inventory and Kai-mediated [DOCKER-REQ] safety gates (PLT-66).

Codifies the [LOCAL-ENV] local installation inventory and enforces the [DOCKER-REQ] mediated
Docker request protocol across agents:

1. Protected infrastructure (`agent-squads*`, `kaneo*`, `ah-kaneo*`, `ah-postgres`, `ah-temporal*`,
   `ah-acc-*`) can NEVER be mutated or inspected for environment/secret dumps.
2. Permanent bans (`system prune`, `volume prune`, `volume rm`, `--privileged`, `docker.sock`,
   host bind mounts, secret/env reading, CPU/memory daemon setting changes, Docker Desktop plugin
   containers) always fail closed.
3. Every `run` container name MUST start with `req-` and receives bounded defaults (`512m` / `1` CPU).
4. Requests carry a `[DOCKER-REQ] <summary>` header, at most 5 `CMD:` lines (executed sequentially,
   fail-fast on first error), and optional `FILE: <stack>/<file>` blocks restricted to relative
   two-segment stack paths without `..` traversal.
5. Destructive commands (`rm <name>`, `rmi <image>`, `compose <stack> down`, `mcp remove <profile> <name>`)
   require an `Accepted` `DEC-<n>` owner decision card (`requires_dec_approval=True`).
6. `DockerAuditLedger` records validated requests idempotently with zero leaked secrets.

Configuration is injected exclusively from `orchestrator.config.local_env_inventory_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import pathlib
import re
from typing import Any, Mapping

_PROTECTED_PREFIXES: tuple[str, ...] = (
    "agent-squads",
    "kaneo-",
    "ah-kaneo",
    "ah-postgres",
    "ah-temporal",
    "ah-acc-",
)

_PRIVILEGED_OR_MOUNT_RE = re.compile(
    r"(?i)(--privileged\b|docker\.sock\b|--pid\s*=?\s*host\b|--network\s*=?\s*host\b|(?:^|\s)(?:-v|--volume|--mount)\s+\S*)"
)
_SECRET_OR_RES_MUTATION_RE = re.compile(
    r"(?i)(\.Config\.Env\b|printenv\b|--dump-secrets\b|docker\s+update\b|desktop\s+settings)"
)
_STACK_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)
_SECRET_ASSIGN_RE = re.compile(
    r"(?im)^\s*(?:export\s+)?[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY)\s*=\s*\S{12,}"
)

_DIRECT_VERBS = frozenset(
    {"ps", "inspect", "logs", "stats", "images", "start", "stop", "restart", "pull", "run"}
)
_COMPOSE_DIRECT_SUBS = frozenset({"up", "stop", "restart", "ps", "logs", "build"})

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-66 traceability", re.compile(r"\bPLT-66\b")),
    ("Section 1 protected Kaneo & MCP", re.compile(r"agent-squads")),
    ("Section 2 running containers", re.compile(r"\bah-kaneo\b.*\bah-temporal\b", re.DOTALL)),
    ("Section 3 Docker MCP Toolkit", re.compile(r"Docker MCP Toolkit.*dev_workflow", re.DOTALL)),
    ("Section 4 read-only Docker resources", re.compile(r"7\.7 GiB")),
    ("Section 5 installed tool versions", re.compile(r"Docker Compose", re.IGNORECASE)),
    ("Section 6 [DOCKER-REQ] protocol", re.compile(r"\[DOCKER-REQ\]")),
    ("req- container prefix rule", re.compile(r"req-")),
    ("DEC destructive approval gate", re.compile(r"\bDEC\b")),
)


@dataclass(frozen=True)
class LocalEnvSnapshot:
    captured_at_utc3: str
    protected_containers: tuple[str, ...]
    running_containers: tuple[str, ...]
    mcp_toolkit_version: str
    mcp_profiles: Mapping[str, tuple[str, ...]]
    host_cpus: int
    host_memory_gib: float


BASELINE_LOCAL_ENV_SNAPSHOT = LocalEnvSnapshot(
    captured_at_utc3="2026-12-25 06:19 (UTC+3)",
    protected_containers=(
        "ah-acc-db",
        "ah-acc-temporal",
        "ah-kaneo",
        "ah-kaneo-tailnet",
        "ah-postgres",
        "ah-temporal",
        "ah-temporal-ui",
    ),
    running_containers=(
        "ah-acc-db",
        "ah-acc-temporal",
        "ah-kaneo",
        "ah-kaneo-tailnet",
        "ah-postgres",
        "ah-temporal",
        "ah-temporal-ui",
    ),
    mcp_toolkit_version="v0.44.3",
    mcp_profiles={
        "default": ("github-official", "kong", "openapi-schema"),
        "dev_workflow": ("atlassian-remote", "github-official"),
    },
    host_cpus=4,
    host_memory_gib=7.7,
)


@dataclass(frozen=True)
class LocalEnvPolicy:
    enabled: bool
    card_id: str
    max_commands: int
    default_mem_limit: str
    default_cpus: int
    dec_board: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "LocalEnvPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            max_commands=int(cfg["max_commands"]),
            default_mem_limit=str(cfg["default_mem_limit"]),
            default_cpus=int(cfg["default_cpus"]),
            dec_board=str(cfg["dec_board"]),
        )


@dataclass(frozen=True)
class DockerRequestVerdict:
    allowed: bool
    requires_dec_approval: bool
    violations: tuple[str, ...]
    commands: tuple[str, ...]
    files: tuple[str, ...]
    default_mem_limit: str
    default_cpus: int


def _touches_protected(tokens: list[str]) -> bool:
    for tok in tokens:
        low = tok.strip().lower()
        if any(low.startswith(pref) for pref in _PROTECTED_PREFIXES):
            return True
    return False


def evaluate_docker_request(
    request_text: str,
    policy: LocalEnvPolicy,
    *,
    dec_card_id: str = "",
    dec_status: str = "Proposed",
) -> DockerRequestVerdict:
    """Parse and validate a Kai-mediated [DOCKER-REQ] request against all PLT-66 safety rules."""
    if not policy.enabled:
        return DockerRequestVerdict(
            allowed=False,
            requires_dec_approval=False,
            violations=("LOCAL_ENV_POLICY_DISABLED_FAIL_CLOSED",),
            commands=(),
            files=(),
            default_mem_limit=policy.default_mem_limit,
            default_cpus=policy.default_cpus,
        )

    violations: list[str] = []
    cmds: list[str] = []
    files: list[str] = []
    has_header = False
    in_fence = False
    needs_dec = False

    for raw_line in request_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped:
            continue
        if not has_header and stripped.startswith("[DOCKER-REQ]"):
            summary = stripped[len("[DOCKER-REQ]") :].strip()
            if summary:
                has_header = True
            continue
        if stripped.startswith("FILE:"):
            rel = stripped[len("FILE:") :].strip()
            if ".." in rel or not _STACK_FILE_RE.fullmatch(rel):
                violations.append("DOCKER_REQ_INVALID_STACK_FILE_PATH")
            else:
                files.append(rel)
            continue
        if stripped.startswith("CMD:"):
            cmd_body = stripped[len("CMD:") :].strip()
            if cmd_body:
                cmds.append(cmd_body)

    if not has_header:
        violations.append("DOCKER_REQ_HEADER_MISSING")
    if not cmds:
        violations.append("DOCKER_REQ_NO_COMMANDS")
    elif len(cmds) > policy.max_commands:
        violations.append("DOCKER_REQ_MAX_COMMANDS_EXCEEDED")

    for cmd in cmds:
        tokens = cmd.split()
        low_tokens = [t.lower() for t in tokens]

        if (
            (len(low_tokens) >= 2 and low_tokens[0] in ("system", "volume") and low_tokens[1] == "prune")
            or (len(low_tokens) >= 2 and low_tokens[0] == "volume" and low_tokens[1] == "rm")
            or "prune" in low_tokens
        ):
            violations.append("DOCKER_REQ_PRUNE_OR_VOLUME_RM_FORBIDDEN")
            continue

        if _touches_protected(tokens[1:]):
            violations.append("DOCKER_REQ_PROTECTED_TARGET_FORBIDDEN")
            continue

        if _PRIVILEGED_OR_MOUNT_RE.search(cmd):
            violations.append("DOCKER_REQ_PRIVILEGED_OR_HOST_MOUNT_FORBIDDEN")
            continue

        if _SECRET_OR_RES_MUTATION_RE.search(cmd):
            violations.append("DOCKER_REQ_SECRET_OR_RESOURCE_MUTATION_FORBIDDEN")
            continue

        verb = low_tokens[0]
        if verb == "run":
            if len(tokens) < 3 or not tokens[1].startswith("req-"):
                violations.append("DOCKER_REQ_RUN_NAME_MUST_START_WITH_REQ_PREFIX")
        elif verb in ("rm", "rmi"):
            if len(tokens) < 2:
                violations.append("DOCKER_REQ_UNSUPPORTED_COMMAND")
            else:
                needs_dec = True
        elif verb == "compose":
            if len(low_tokens) < 3:
                violations.append("DOCKER_REQ_UNSUPPORTED_COMMAND")
            elif low_tokens[2] == "down":
                needs_dec = True
            elif low_tokens[2] not in _COMPOSE_DIRECT_SUBS:
                violations.append("DOCKER_REQ_UNSUPPORTED_COMMAND")
        elif verb == "mcp":
            if len(low_tokens) >= 2 and low_tokens[1] in ("ls", "add"):
                pass
            elif len(low_tokens) >= 4 and low_tokens[1] == "remove":
                needs_dec = True
            else:
                violations.append("DOCKER_REQ_UNSUPPORTED_COMMAND")
        elif verb in _DIRECT_VERBS:
            pass
        else:
            violations.append("DOCKER_REQ_UNSUPPORTED_COMMAND")

    if needs_dec:
        dec_re = re.compile(rf"^{re.escape(policy.dec_board)}-[1-9][0-9]*$")
        if not (dec_re.fullmatch(dec_card_id.strip().upper()) and dec_status.strip().lower() == "accepted"):
            violations.append("DOCKER_REQ_DESTRUCTIVE_REQUIRES_DEC_ACCEPTED")

    dedup_violations = tuple(dict.fromkeys(violations))
    return DockerRequestVerdict(
        allowed=len(dedup_violations) == 0,
        requires_dec_approval=needs_dec,
        violations=dedup_violations,
        commands=tuple(cmds),
        files=tuple(files),
        default_mem_limit=policy.default_mem_limit,
        default_cpus=policy.default_cpus,
    )


class DockerAuditLedger:
    """Idempotent JSON audit ledger recording validated [DOCKER-REQ] requests without secrets."""

    def __init__(self, path: pathlib.Path, *, policy: LocalEnvPolicy) -> None:
        self._path = pathlib.Path(path)
        self._policy = policy

    def entries(self) -> list[dict[str, Any]]:
        if not self._path.is_file():
            return []
        data = json.loads(self._path.read_text(encoding="utf-8"))
        return list(data.get("entries") or [])

    def record(
        self,
        request_text: str,
        *,
        actor_squad: str,
        dec_card_id: str = "",
        dec_status: str = "Proposed",
    ) -> dict[str, Any]:
        verdict = evaluate_docker_request(
            request_text,
            self._policy,
            dec_card_id=dec_card_id,
            dec_status=dec_status,
        )
        if not verdict.allowed:
            return {"recorded": False, "duplicate": False, "violations": list(verdict.violations)}

        squad = actor_squad.strip().upper()
        idem_key = hashlib.sha256(
            f"{squad}|{'|'.join(verdict.files)}|{'|'.join(verdict.commands)}".encode("utf-8")
        ).hexdigest()

        current = self.entries()
        if any(item.get("idempotency_key") == idem_key for item in current):
            return {"recorded": False, "duplicate": True, "violations": [], "idempotency_key": idem_key}

        current.append(
            {
                "idempotency_key": idem_key,
                "card_id": self._policy.card_id,
                "actor_squad": squad,
                "commands": list(verdict.commands),
                "files": list(verdict.files),
                "requires_dec_approval": verdict.requires_dec_approval,
                "dec_card_id": dec_card_id.strip().upper(),
                "default_mem_limit": verdict.default_mem_limit,
                "default_cpus": verdict.default_cpus,
            }
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"card_id": self._policy.card_id, "entries": current}
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"recorded": True, "duplicate": False, "violations": [], "idempotency_key": idem_key}


def validate_local_env_markdown(markdown_text: str) -> list[str]:
    """Validate completeness, zero secret values, and strict anonymity of plt-66-local-env-inventory.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required LOCAL-ENV section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    if _SECRET_ASSIGN_RE.search(markdown_text):
        errors.append("secret hygiene violation: literal token/secret assignment detected")
    return errors
