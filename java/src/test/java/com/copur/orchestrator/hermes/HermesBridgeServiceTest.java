package com.copur.orchestrator.hermes;

import com.copur.orchestrator.config.OrchestratorProperties;
import com.copur.orchestrator.shared.HashChainAuditLog;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.jupiter.api.Assertions.*;

class HermesBridgeServiceTest {

    private static final String GHERKIN = """
            Feature: Hermes API delivery
              Scenario: Deliver work item via API
                Given the orchestrator API is healthy
                When a work order is dispatched
                Then Hermes accepts and tracks it
            """;

    private static final List<HermesOrder.KpiSpec> KPIS = List.of(
            new HermesOrder.KpiSpec("coverage_lines", ">=", 85.0)
    );

    private OrchestratorProperties defaultProps(Path tmpDir, boolean fallbackGuiEnabled) {
        OrchestratorProperties p = new OrchestratorProperties();
        p.getHermes().setStoreDir(tmpDir.resolve("hermes").toString());
        p.getHermes().setFallbackGuiEnabled(fallbackGuiEnabled);
        return p;
    }

    @Test
    void rejectsInvalidGherkinKpisDisallowedAppsAndTtlOver24h(@TempDir Path tmpDir) {
        HermesBridgeService svc = new HermesBridgeService(
                defaultProps(tmpDir, true),
                order -> new HermesDeliveryPort.DeliveryResult("delivered", "ok"),
                null,
                Clock.fixed(Instant.parse("2026-12-10T08:00:00Z"), ZoneOffset.UTC)
        );

        assertThrows(HermesDomainException.class, () -> svc.dispatch(
                new HermesOrder("ORCH-5", "den-chief", "DEN", "implement", "", "not gherkin", KPIS,
                        List.of("Antigravity"), 3600, "", "", List.of()), "orchestrator"));
        assertThrows(HermesDomainException.class, () -> svc.dispatch(
                new HermesOrder("ORCH-5", "den-chief", "DEN", "implement", "", GHERKIN, List.of(),
                        List.of("Antigravity"), 3600, "", "", List.of()), "orchestrator"));
        assertThrows(HermesDomainException.class, () -> svc.dispatch(
                new HermesOrder("ORCH-5", "den-chief", "DEN", "implement", "", GHERKIN, KPIS,
                        List.of("Terminal"), 3600, "", "", List.of()), "orchestrator"));
        assertThrows(HermesDomainException.class, () -> svc.dispatch(
                new HermesOrder("ORCH-5", "den-chief", "DEN", "implement", "", GHERKIN, KPIS,
                        List.of("Antigravity"), 86401, "", "", List.of()), "orchestrator"));
    }

    @Test
    void deliversViaApiFirstMasksSecretsAndWritesVerifiedAuditChain(@TempDir Path tmpDir) {
        List<HermesOrder> apiCalls = new ArrayList<>();
        List<HermesOrder> guiCalls = new ArrayList<>();
        HermesBridgeService svc = new HermesBridgeService(
                defaultProps(tmpDir, true),
                order -> {
                    apiCalls.add(order);
                    return new HermesDeliveryPort.DeliveryResult("delivered", "accepted");
                },
                order -> {
                    guiCalls.add(order);
                    return new HermesDeliveryPort.DeliveryResult("delivered", "gui");
                },
                Clock.fixed(Instant.parse("2026-12-10T08:00:00Z"), ZoneOffset.UTC)
        );

        HermesBridgeService.OrderRecord rec = svc.dispatch(
                new HermesOrder("ORCH-5", "den-chief", "DEN", "implement bridge",
                        "token=cio_1234567890abcdefghij1234", GHERKIN, KPIS,
                        List.of("Antigravity", "Docker Desktop"), 3600, "", "", List.of("no secrets")),
                "agent:submitter"
        );

        assertEquals("api", rec.pathUsed());
        assertEquals("delivered", rec.status());
        assertEquals(1, apiCalls.size());
        assertTrue(guiCalls.isEmpty());
        assertFalse(rec.context().contains("cio_1234567890"));
        assertTrue(rec.context().contains("***MASKED***"));
        assertTrue(HashChainAuditLog.verifyChain(tmpDir.resolve("hermes/audit.jsonl")));
    }

    @Test
    void boundedGuiFallbackOnlyWhenApiFailsAndReasonProvided(@TempDir Path tmpDir) {
        HermesDeliveryPort failingApi = order -> {
            throw new IllegalStateException("8770 refused");
        };

        HermesBridgeService disabledSvc = new HermesBridgeService(
                defaultProps(tmpDir.resolve("d"), false), failingApi,
                order -> new HermesDeliveryPort.DeliveryResult("delivered", "gui"),
                Clock.fixed(Instant.parse("2026-12-10T08:00:00Z"), ZoneOffset.UTC));
        HermesBridgeService.OrderRecord disRec = disabledSvc.dispatch(
                new HermesOrder("ORCH-5", "den-chief", "DEN", "impl", "", GHERKIN, KPIS,
                        List.of("Antigravity"), 3600, "8770 down", "", List.of()), "orch");
        assertEquals("failed", disRec.status());
        assertEquals("none", disRec.pathUsed());

        HermesBridgeService guiSvc = new HermesBridgeService(
                defaultProps(tmpDir.resolve("g"), true), failingApi,
                order -> new HermesDeliveryPort.DeliveryResult("delivered", "window 1219"),
                Clock.fixed(Instant.parse("2026-12-10T08:00:00Z"), ZoneOffset.UTC));

        assertThrows(HermesDomainException.class, () -> guiSvc.dispatch(
                new HermesOrder("ORCH-5", "den-chief", "DEN", "impl", "", GHERKIN, KPIS,
                        List.of("Antigravity"), 3600, "", "", List.of()), "orch"));

        HermesBridgeService.OrderRecord guiRec = guiSvc.dispatch(
                new HermesOrder("ORCH-5", "den-chief", "DEN", "impl", "", GHERKIN, KPIS,
                        List.of("Antigravity", "Antigravity IDE"), 3600, "8770 down", "", List.of()), "orch");
        assertEquals("gui", guiRec.pathUsed());
        assertEquals("delivered", guiRec.status());
    }

    @Test
    void recordsReceiptsAndExpiresOrdersAfterAllowlistTtl(@TempDir Path tmpDir) {
        AtomicReference<Instant> now = new AtomicReference<>(Instant.parse("2026-12-10T08:00:00Z"));
        Clock clk = new Clock() {
            @Override public java.time.ZoneId getZone() { return ZoneOffset.UTC; }
            @Override public Clock withZone(java.time.ZoneId zone) { return this; }
            @Override public Instant instant() { return now.get(); }
        };
        HermesBridgeService svc = new HermesBridgeService(
                defaultProps(tmpDir, true),
                order -> new HermesDeliveryPort.DeliveryResult("delivered", "ok"),
                null, clk);

        svc.dispatch(new HermesOrder("ORCH-6", "den-chief", "DEN", "test", "", GHERKIN, KPIS,
                List.of("Antigravity"), 60, "", "", List.of()), "orch");
        DeliveryReceipt receipt = svc.recordReceipt("ORCH-6", "blocked", "HTTP 400", "hermes");
        assertEquals("blocked", receipt.status());
        assertEquals("blocked", svc.getOrder("ORCH-6").orElseThrow().status());

        svc.dispatch(new HermesOrder("ORCH-7", "den-chief", "DEN", "deploy", "", GHERKIN, KPIS,
                List.of("Antigravity"), 60, "", "", List.of()), "orch");
        now.set(now.get().plusSeconds(120));
        List<String> expired = svc.expireStaleOrders();
        assertTrue(expired.contains("ORCH-7"));
        assertEquals("expired", svc.getOrder("ORCH-7").orElseThrow().status());
        assertTrue(svc.expireStaleOrders().isEmpty());
        assertEquals(2, svc.listOrders().size());
        assertTrue(svc.getOrder("NO-SUCH").isEmpty());
    }

    @Test
    void exercisesValidationPolicyAndGuiFailureBranches(@TempDir Path tmpDir) {
        assertThrows(HermesDomainException.class, () -> new BoundedDesktopPolicy(Set.of("Antigravity"), 0, false));
        assertThrows(HermesDomainException.class, () -> new BoundedDesktopPolicy(Set.of("Antigravity"), 86401, false));
        assertThrows(HermesDomainException.class, () -> new BoundedDesktopPolicy(null, 60, false));
        assertThrows(HermesDomainException.class, () -> new BoundedDesktopPolicy(Set.of(), 60, false));
        assertThrows(HermesDomainException.class, () -> new BoundedDesktopPolicy(Set.of("Safari"), 60, false));

        BoundedDesktopPolicy policy = new BoundedDesktopPolicy(Set.of("Antigravity"), 120, false);
        assertThrows(HermesDomainException.class, () -> policy.validate(null, 60));
        assertThrows(HermesDomainException.class, () -> policy.validate(List.of(), 60));
        assertThrows(HermesDomainException.class, () -> policy.validate(List.of("Antigravity"), 0));

        assertThrows(HermesDomainException.class, () -> GherkinValidator.validate(null));
        assertThrows(HermesDomainException.class, () -> GherkinValidator.validate("   "));
        assertThrows(HermesDomainException.class, () -> GherkinValidator.validate("Feature: X\n@skip\nScenario: Y\nGiven a\nThen b"));
        assertThrows(HermesDomainException.class, () -> GherkinValidator.validate("Feature: X\nScenario Outline: Y\nWhen a"));
        assertThrows(HermesDomainException.class, () -> GherkinValidator.validate("Scenario: Y\nWhen a\nThen b"));
        assertThrows(HermesDomainException.class, () -> GherkinValidator.validate("Feature: X\nScenario: Y\nThen b"));

        HermesBridgeService guiFailSvc = new HermesBridgeService(
                defaultProps(tmpDir, true),
                order -> { throw new IllegalStateException("api down"); },
                order -> { throw new IllegalStateException("gui crash"); },
                Clock.fixed(Instant.parse("2026-12-10T08:00:00Z"), ZoneOffset.UTC));

        assertThrows(HermesDomainException.class, () -> guiFailSvc.dispatch(null, "a"));
        assertThrows(HermesDomainException.class, () -> guiFailSvc.dispatch(
                new HermesOrder(null, "den-chief", "DEN", "cmd", null, GHERKIN, KPIS, null, null, null, null, null), "a"));
        assertThrows(HermesDomainException.class, () -> guiFailSvc.dispatch(
                new HermesOrder("ORCH-1", "BAD CHIEF", "DEN", "cmd", null, GHERKIN, KPIS, null, null, null, null, null), "a"));
        assertThrows(HermesDomainException.class, () -> guiFailSvc.dispatch(
                new HermesOrder("ORCH-1", "den-chief", "den", "cmd", null, GHERKIN, KPIS, null, null, null, null, null), "a"));
        assertThrows(HermesDomainException.class, () -> guiFailSvc.dispatch(
                new HermesOrder("ORCH-1", "den-chief", "DEN", "  ", null, GHERKIN, KPIS, null, null, null, null, null), "a"));
        assertThrows(HermesDomainException.class, () -> guiFailSvc.dispatch(
                new HermesOrder("ORCH-1", "den-chief", "DEN", "cmd", null, GHERKIN, null, null, null, null, null, null), "a"));

        HermesBridgeService.OrderRecord blockedRec = guiFailSvc.dispatch(
                new HermesOrder("ORCH-8", "den-chief", "DEN", "cmd", null, GHERKIN, KPIS,
                        null, null, "api down", null, null), "a");
        assertEquals("blocked", blockedRec.status());
        assertEquals("gui", blockedRec.pathUsed());

        HermesBridgeService customStatusSvc = new HermesBridgeService(
                defaultProps(tmpDir.resolve("c"), true),
                null,
                null,
                Clock.fixed(Instant.parse("2026-12-10T08:00:00Z"), ZoneOffset.UTC));
        HermesBridgeService.OrderRecord defRec = customStatusSvc.dispatch(
                new HermesOrder("ORCH-9", "den-chief", "DEN", "cmd", null, GHERKIN, KPIS,
                        null, null, null, null, null), "a");
        assertEquals("delivered", defRec.status());
        assertThrows(HermesDomainException.class, () -> customStatusSvc.recordReceipt("ORCH-9", "bogus", "d", "a"));
        assertThrows(HermesDomainException.class, () -> customStatusSvc.recordReceipt("MISSING", "delivered", null, "a"));
        DeliveryReceipt nullDetail = customStatusSvc.recordReceipt("ORCH-9", "delivered", null, "a");
        assertEquals("", nullDetail.detail());
    }
}
