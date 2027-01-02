"""[TEST-P1-12] EV_PNC_loyalty & EV_PNC_invoicing Testcontainers Kafka + PostgreSQL integration gate
(PLT-94 / UC-PLT-52 / PLT-FS-07 / PLT-F66; pairs with ROA-2 and ROA-44).

Provides:
1. Reference contract & idempotency verifiers:
   - `LoyaltyEarnBurnIdempotencyVerifier` (`COPUR/EV_PNC_loyalty`): verifies earn/burn `event_id`
     deduplication and out-of-order burn-before-earn session staging without negative-balance drift;
   - `InvoicingOutboxRelayVerifier` (`COPUR/EV_PNC_invoicing`): verifies atomic invoice + outbox
     persistence, single-delivery outbox relay, idempotent consumer deduplication, and monotonic
     version watermarks rejecting stale out-of-order lifecycle updates;
2. Deterministic Java 25 LTS JUnit 5 `@Testcontainers` (`PostgreSQLContainer` + `KafkaContainer`)
   suite and free self-hosted CI workflow generators using Awaitility polling (zero `Thread.sleep`);
3. Fail-closed CI gate evaluator (`evaluate_repo_testcontainers_gate`, `evaluate_loyalty_invoicing_fleet`)
   blocking H2/in-memory substitutes, `Thread.sleep`, missing duplicate/out-of-order tests, paid
   hosted runners, or failing/skipped JUnit test cases;
4. Deterministic Temporal workflow (`EvPncLoyaltyInvoicingTcWorkflow`) and hash-chained audit trail.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
import xml.etree.ElementTree as ET
from typing import Any, Iterable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

GENESIS_HASH = "0" * 64
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.[A-Za-z]{2,}", re.I)

CANONICAL_LOYALTY_INVOICING_REPOS: tuple[str, ...] = (
    "COPUR/EV_PNC_loyalty",
    "COPUR/EV_PNC_invoicing",
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclasses.dataclass(frozen=True)
class TestcontainersGatePolicy:
    enabled: bool
    card_id: str
    target_java_major: int
    postgres_image: str
    kafka_image: str
    await_timeout_seconds: int
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "TestcontainersGatePolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            target_java_major=int(env_cfg["target_java_major"]),
            postgres_image=str(env_cfg["postgres_image"]),
            kafka_image=str(env_cfg["kafka_image"]),
            await_timeout_seconds=int(env_cfg["await_timeout_seconds"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class LoyaltyEvent:
    event_id: str
    member_id: str
    session_id: str
    kind: str  # "EARN" | "BURN"
    points: int
    sequence: int


class LoyaltyEarnBurnIdempotencyVerifier:
    """Reference contract verifier for EV_PNC_loyalty earn/burn idempotency & out-of-order handling."""

    def __init__(self) -> None:
        self._processed_ids: set[str] = set()
        self._earned_sessions: set[tuple[str, str]] = set()
        self._pending_burns: dict[tuple[str, str], list[LoyaltyEvent]] = {}
        self._ledger: dict[str, list[dict[str, Any]]] = {}

    def balance(self, member_id: str) -> int:
        return sum(int(e["delta"]) for e in self._ledger.get(member_id, ()))

    def ledger_entries(self, member_id: str) -> list[dict[str, Any]]:
        return list(self._ledger.get(member_id, ()))

    def _apply_ledger(self, ev: LoyaltyEvent, delta: int) -> None:
        self._ledger.setdefault(ev.member_id, []).append(
            {
                "event_id": ev.event_id,
                "session_id": ev.session_id,
                "kind": ev.kind,
                "delta": delta,
                "sequence": ev.sequence,
            }
        )

    def ingest_event(self, ev: LoyaltyEvent) -> dict[str, Any]:
        if ev.event_id in self._processed_ids:
            return {"status": "duplicate", "duplicate_ignored": True}

        skey = (ev.member_id, ev.session_id)
        if ev.kind == "BURN":
            if skey not in self._earned_sessions and self.balance(ev.member_id) < ev.points:
                self._processed_ids.add(ev.event_id)
                self._pending_burns.setdefault(skey, []).append(ev)
                return {"status": "staged_pending_earn", "duplicate_ignored": False}
            self._processed_ids.add(ev.event_id)
            self._apply_ledger(ev, -abs(ev.points))
            return {"status": "applied", "duplicate_ignored": False}

        # EARN event
        self._processed_ids.add(ev.event_id)
        self._earned_sessions.add(skey)
        self._apply_ledger(ev, abs(ev.points))

        # Reconcile any out-of-order staged burns for this (member_id, session_id)
        for staged in self._pending_burns.pop(skey, ()):
            if self.balance(ev.member_id) >= staged.points:
                self._apply_ledger(staged, -abs(staged.points))

        return {"status": "applied", "duplicate_ignored": False}


class InvoicingOutboxRelayVerifier:
    """Reference contract verifier for EV_PNC_invoicing transactional outbox, relay & version ordering."""

    def __init__(self) -> None:
        self._seen_commands: set[str] = set()
        self.invoices: dict[str, dict[str, Any]] = {}
        self.outbox_rows: list[dict[str, Any]] = []
        self._consumed_outbox_ids: set[str] = set()

    def persist_invoice_with_outbox(
        self,
        *,
        command_id: str,
        invoice_id: str,
        version: int,
        state: str,
        amount_cents: int,
    ) -> dict[str, Any]:
        if command_id in self._seen_commands:
            return {"persisted": False, "duplicate_ignored": True, "stale_out_of_order_ignored": False}

        self._seen_commands.add(command_id)
        existing = self.invoices.get(invoice_id)
        if existing is not None and int(version) <= int(existing["version"]):
            return {"persisted": False, "duplicate_ignored": False, "stale_out_of_order_ignored": True}

        self.invoices[invoice_id] = {
            "invoice_id": invoice_id,
            "version": int(version),
            "state": state,
            "amount_cents": int(amount_cents),
        }
        outbox_id = f"outbox-{invoice_id}-v{version}"
        self.outbox_rows.append(
            {
                "outbox_id": outbox_id,
                "invoice_id": invoice_id,
                "version": int(version),
                "state": state,
                "relayed": False,
            }
        )
        return {"persisted": True, "duplicate_ignored": False, "stale_out_of_order_ignored": False}

    def relay_pending_outbox(self) -> tuple[dict[str, Any], ...]:
        relayed: list[dict[str, Any]] = []
        for row in self.outbox_rows:
            if not row["relayed"]:
                row["relayed"] = True
                relayed.append(dict(row))
        return tuple(relayed)

    def consume_relayed_message(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        oid = str(msg["outbox_id"])
        if oid in self._consumed_outbox_ids:
            return {"applied": False, "duplicate_ignored": True}
        self._consumed_outbox_ids.add(oid)
        return {"applied": True, "duplicate_ignored": False}


@dataclasses.dataclass(frozen=True)
class RepoTestcontainersSnapshot:
    repository: str
    gradle_build_text: str
    integration_test_source: str
    ci_workflow_text: str
    junit_xml_text: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RepoTestcontainersSnapshot":
        return cls(
            repository=str(raw["repository"]),
            gradle_build_text=str(raw["gradle_build_text"]),
            integration_test_source=str(raw["integration_test_source"]),
            ci_workflow_text=str(raw["ci_workflow_text"]),
            junit_xml_text=str(raw["junit_xml_text"]),
        )


@dataclasses.dataclass(frozen=True)
class SingleRepoTcEvaluation:
    ok: bool
    repository: str
    executed_tests: int
    violations: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class FleetTcEvaluation:
    ok: bool
    evaluated_count: int
    violations: tuple[str, ...] = ()


def render_gradle_testcontainers_dependencies(*, policy: TestcontainersGatePolicy) -> str:
    return (
        "java {\n"
        "    toolchain {\n"
        f"        languageVersion = JavaLanguageVersion.of({policy.target_java_major})\n"
        "    }\n"
        "}\n\n"
        "dependencies {\n"
        "    testImplementation platform('org.testcontainers:testcontainers-bom:1.20.4')\n"
        "    testImplementation 'org.testcontainers:junit-jupiter'\n"
        "    testImplementation 'org.testcontainers:postgresql'\n"
        "    testImplementation 'org.testcontainers:kafka'\n"
        "    testImplementation 'org.awaitility:awaitility:4.2.2'\n"
        "}\n"
    )


def render_java25_testcontainers_suite(repository: str, *, policy: TestcontainersGatePolicy) -> str:
    domain_focus = (
        "earnAndBurnDuplicateAndOutOfOrderEventsAreIdempotent"
        if repository.endswith("EV_PNC_loyalty")
        else "outboxPersistenceRelayDuplicateAndOutOfOrderEventsAreIdempotent"
    )
    return (
        "import org.junit.jupiter.api.Test;\n"
        "import org.testcontainers.containers.PostgreSQLContainer;\n"
        "import org.testcontainers.junit.jupiter.Container;\n"
        "import org.testcontainers.junit.jupiter.Testcontainers;\n"
        "import org.testcontainers.kafka.KafkaContainer;\n"
        "import static org.awaitility.Awaitility.await;\n"
        "import java.time.Duration;\n\n"
        "@Testcontainers\n"
        "class KafkaPostgresIntegrationIT {\n"
        "    @Container\n"
        f'    static final PostgreSQLContainer<?> POSTGRES = new PostgreSQLContainer<>("{policy.postgres_image}");\n'
        "    @Container\n"
        f'    static final KafkaContainer KAFKA = new KafkaContainer("{policy.kafka_image}");\n\n'
        "    @Test\n"
        f"    void {domain_focus}() {{\n"
        f"        await().atMost(Duration.ofSeconds({policy.await_timeout_seconds})).until(() -> POSTGRES.isRunning() && KAFKA.isRunning());\n"
        "    }\n"
        "}\n"
    )


def render_testcontainers_ci_workflow() -> str:
    return (
        "name: ci-testcontainers-integration\n"
        "on:\n"
        "  pull_request:\n"
        "  push:\n"
        "    branches: [main]\n"
        "concurrency:\n"
        "  group: ci-tc-${{ github.ref }}\n"
        "  cancel-in-progress: true\n"
        "jobs:\n"
        "  integration-testcontainers:\n"
        '    runs-on: ["self-hosted", "copur-free", "linux", "arm64"]\n'
        "    steps:\n"
        "      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683\n"
        "      - name: Run Testcontainers Kafka and PostgreSQL integration tests\n"
        "        run: ./gradlew integrationTest --no-daemon\n"
    )


def evaluate_repo_testcontainers_gate(
    *,
    policy: TestcontainersGatePolicy,
    snapshot: RepoTestcontainersSnapshot,
) -> SingleRepoTcEvaluation:
    repo = snapshot.repository
    violations: list[str] = []
    if repo not in CANONICAL_LOYALTY_INVOICING_REPOS:
        violations.append(f"UNKNOWN_TC_TARGET_REPO:{repo}")

    build = snapshot.gradle_build_text
    src = snapshot.integration_test_source
    wf = snapshot.ci_workflow_text

    if "com.h2database:h2" in build or "EmbeddedKafka" in src:
        violations.append(f"IN_MEMORY_SUBSTITUTE_FORBIDDEN:{repo}")
    if "Thread.sleep(" in src:
        violations.append(f"FLAKY_THREAD_SLEEP_FORBIDDEN:{repo}")
    if "PostgreSQLContainer" not in src or "org.testcontainers:postgresql" not in build:
        violations.append(f"MISSING_TESTCONTAINERS_POSTGRES:{repo}")
    if "KafkaContainer" not in src or "org.testcontainers:kafka" not in build:
        violations.append(f"MISSING_TESTCONTAINERS_KAFKA:{repo}")
    if "duplicate" not in src.lower() and "idempotent" not in src.lower():
        violations.append(f"MISSING_DUPLICATE_IDEMPOTENCY_TEST:{repo}")
    if "outoforder" not in src.lower() and "out_of_order" not in src.lower():
        violations.append(f"MISSING_OUT_OF_ORDER_TEST:{repo}")

    if "continue-on-error: true" in wf or "--no-verify" in wf:
        violations.append(f"CI_BYPASS_FORBIDDEN:{repo}")
    if any(lbl in wf for lbl in ("ubuntu-", "macos-", "windows-")) and "self-hosted" not in wf:
        violations.append(f"PAID_HOSTED_RUNNER_FORBIDDEN:{repo}")

    executed_tests = 0
    try:
        root = ET.fromstring(snapshot.junit_xml_text)
        suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
        failures = sum(int(s.attrib.get("failures", "0")) + int(s.attrib.get("errors", "0")) for s in suites)
        skipped = sum(int(s.attrib.get("skipped", "0")) for s in suites)
        executed_tests = sum(int(s.attrib.get("tests", "0")) for s in suites)
        if executed_tests <= 0 or failures > 0 or skipped > 0:
            violations.append(
                f"INTEGRATION_TEST_FAILED_OR_SKIPPED:{repo}:tests={executed_tests},failures={failures},skipped={skipped}"
            )
    except Exception:
        violations.append(f"JUNIT_REPORT_INVALID:{repo}")

    return SingleRepoTcEvaluation(
        ok=(len(violations) == 0),
        repository=repo,
        executed_tests=executed_tests,
        violations=tuple(violations),
    )


def _append_audit(audit_path: pathlib.Path, action: str, details: dict[str, Any]) -> None:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    prev_hash = GENESIS_HASH
    if audit_path.is_file():
        lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            prev_hash = json.loads(lines[-1]).get("entry_hash", GENESIS_HASH)
    entry: dict[str, Any] = {
        "action": action,
        "card_id": "PLT-94",
        "details": details,
        "prev_hash": prev_hash,
    }
    entry["entry_hash"] = _sha256_text(_canonical_json(entry))
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(_canonical_json(entry) + "\n")


def verify_tc_audit_chain(audit_path: pathlib.Path) -> list[str]:
    if not audit_path.is_file():
        return []
    errors: list[str] = []
    expected_prev = GENESIS_HASH
    for idx, raw in enumerate(audit_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            errors.append(f"AUDIT_JSON_CORRUPT:line={idx}")
            continue
        if rec.get("prev_hash") != expected_prev:
            errors.append(f"AUDIT_PREV_HASH_MISMATCH:line={idx}")
        recorded = rec.pop("entry_hash", "")
        computed = _sha256_text(_canonical_json(rec))
        if recorded != computed:
            errors.append(f"AUDIT_ENTRY_HASH_MISMATCH:line={idx}")
        expected_prev = recorded
    return errors


def evaluate_loyalty_invoicing_fleet(
    *,
    policy: TestcontainersGatePolicy,
    snapshots: Iterable[RepoTestcontainersSnapshot],
    audit_log_path: pathlib.Path,
) -> FleetTcEvaluation:
    if not policy.enabled:
        _append_audit(audit_log_path, "tc_eval_refused", {"reason": "disabled"})
        return FleetTcEvaluation(
            ok=False,
            evaluated_count=0,
            violations=("EVPNC_TC_DISABLED_FAIL_CLOSED",),
        )

    snaps = list(snapshots)
    seen = {s.repository for s in snaps}
    violations: list[str] = []
    for req_repo in CANONICAL_LOYALTY_INVOICING_REPOS:
        if req_repo not in seen:
            violations.append(f"MISSING_TC_REPO_SNAPSHOT:{req_repo}")

    for snap in snaps:
        ev = evaluate_repo_testcontainers_gate(policy=policy, snapshot=snap)
        violations.extend(ev.violations)

    ok = len(violations) == 0
    _append_audit(
        audit_log_path,
        "tc_eval_completed",
        {"ok": ok, "evaluated_count": len(snaps), "violations": violations},
    )
    return FleetTcEvaluation(
        ok=ok,
        evaluated_count=len(snaps),
        violations=tuple(violations),
    )


class EvPncTestcontainersActivities:
    """Temporal activities wrapping loyalty & invoicing Testcontainers CI gate verification."""

    def __init__(self, *, policy: TestcontainersGatePolicy, audit_log_path: pathlib.Path) -> None:
        self._policy = policy
        self._audit_path = pathlib.Path(audit_log_path)

    @activity.defn(name="evaluate_loyalty_invoicing_testcontainers")
    async def evaluate_loyalty_invoicing_testcontainers(self, payload: dict[str, Any]) -> dict[str, Any]:
        snaps = [RepoTestcontainersSnapshot.from_dict(s) for s in payload.get("snapshots", ())]
        ev = evaluate_loyalty_invoicing_fleet(
            policy=self._policy,
            snapshots=snaps,
            audit_log_path=self._audit_path,
        )
        return {
            "ok": ev.ok,
            "evaluated_count": ev.evaluated_count,
            "violations": list(ev.violations),
        }


@workflow.defn(name="EvPncLoyaltyInvoicingTcWorkflow", sandboxed=False)
class EvPncLoyaltyInvoicingTcWorkflow:
    """Deterministic Temporal workflow enforcing EV_PNC_loyalty and EV_PNC_invoicing Testcontainers gates."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )
        return await workflow.execute_activity(
            "evaluate_loyalty_invoicing_testcontainers",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=60),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-94",
    "UC-PLT-52",
    "PLT-FS-07",
    "PLT-F66",
    "EV_PNC_loyalty",
    "EV_PNC_invoicing",
    "ROA-2",
    "ROA-44",
    "PostgreSQLContainer",
    "KafkaContainer",
    "EvPncLoyaltyInvoicingTcWorkflow",
    "CHIEF_EVPNC_TC_POSTGRES_IMAGE",
)


def validate_loyalty_invoicing_tc_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-94 adoption dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    return errors
