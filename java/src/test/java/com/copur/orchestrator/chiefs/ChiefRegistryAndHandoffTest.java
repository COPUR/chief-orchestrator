package com.copur.orchestrator.chiefs;

import com.copur.orchestrator.config.OrchestratorProperties;
import com.copur.orchestrator.shared.HashChainAuditLog;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.List;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.jupiter.api.Assertions.*;

class ChiefRegistryAndHandoffTest {

    @Test
    void tracksEffectiveStatusStaleTransitionAndRequeuesWork(@TempDir Path tmpDir) {
        AtomicReference<Instant> now = new AtomicReference<>(Instant.parse("2026-12-10T00:32:54Z"));
        Clock clk = new Clock() {
            @Override public java.time.ZoneId getZone() { return ZoneOffset.UTC; }
            @Override public Clock withZone(java.time.ZoneId zone) { return this; }
            @Override public Instant instant() { return now.get(); }
        };
        OrchestratorProperties props = new OrchestratorProperties();
        props.getChiefs().setStoreDir(tmpDir.resolve("chiefs").toString());
        props.getChiefs().setHeartbeatTtlSeconds(900);
        props.getChiefs().setRequeueWaitSeconds(300);

        ChiefRegistryService reg = new ChiefRegistryService(props, clk);
        ChiefRecord registered = reg.register("den-chief", "DEN", "chief-den", List.of("tdd", "java"),
                "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw", "keychain:chief.den.orch-token", "chief:den-chief");
        assertEquals(ChiefEffectiveStatus.LIVE, registered.effectiveStatus());
        reg.enqueueWork("den-chief", "ORCH-5", "card-ORCH-5");

        now.set(now.get().plusSeconds(1200));
        ChiefRecord staleView = reg.get("den-chief").orElseThrow();
        assertEquals("live", staleView.status());
        assertFalse(staleView.healthy());
        assertEquals(ChiefEffectiveStatus.STALE, staleView.effectiveStatus());

        ChiefRegistryService.SweepResult sweep = reg.sweepStale();
        assertEquals(List.of("den-chief"), sweep.staleChiefs());
        assertEquals(1, sweep.requeued().size());
        assertEquals("requeued", reg.workFor("den-chief", "ORCH-5").orElseThrow().state());

        ChiefRecord dereg = reg.deregister("den-chief", "chief:den-chief");
        assertEquals(ChiefEffectiveStatus.DEREGISTERED, dereg.effectiveStatus());
        assertTrue(HashChainAuditLog.verifyChain(tmpDir.resolve("chiefs/audit.jsonl")));
    }

    @Test
    void handoffGuardProtectsMethodologyPathsAndSealsHandoffSha256(@TempDir Path tmpDir) {
        OrchestratorProperties props = new OrchestratorProperties();
        props.getVerification().setHandoffDir(tmpDir.resolve("handoffs").toString());
        AgentHandoffGuardService guard = new AgentHandoffGuardService(props,
                Clock.fixed(Instant.parse("2026-12-10T08:30:00Z"), ZoneOffset.UTC));

        for (String protectedPath : List.of(
                "skills/kaneo-card-protocol/SKILL.md", "orders/rules/RULES-COMMON.md",
                "docs/adr/ADR-019.md", "docs/guardrails/PRD-Details.md",
                "intentions/orch.md", "handoff.md", "logs/transcript.jsonl", "var/orders/brief.md")) {
            assertThrows(ProtectedArtifactException.class, () -> guard.validateDeletionTarget(protectedPath));
        }
        assertTrue(guard.validateDeletionTarget("var/tmp/scratch.log"));

        assertThrows(IllegalArgumentException.class, () -> guard.retireAgent(
                "old-worker", "", List.of("d1"), List.of(), List.of(), List.of(), "orch"));

        AgentHandoffRecord rec = guard.retireAgent(
                "old-worker", "Idle worker retired cleanly",
                List.of("API-first preserved"), List.of("ORCH-1"), List.of("ORCH-5"),
                List.of("docs/guardrails/PRD-Details.md"), "orchestrator");
        assertEquals(64, rec.sha256().length());
        assertTrue(guard.verifyHandoff("old-worker"));
        assertFalse(guard.verifyHandoff("unknown-worker"));

        assertThrows(ProtectedArtifactException.class, () -> guard.validateDeletionTarget(null));
        assertThrows(ProtectedArtifactException.class, () -> guard.validateDeletionTarget("   "));
        assertThrows(ProtectedArtifactException.class, () -> guard.validateDeletionTarget("orders\\rules\\RULES-COMMON.md"));
        assertThrows(IllegalArgumentException.class, () -> guard.retireAgent(null, "s", List.of("d"), null, null, null, null));
        assertThrows(IllegalArgumentException.class, () -> guard.retireAgent("bad id", "s", List.of("d"), null, null, null, null));
        assertThrows(IllegalArgumentException.class, () -> guard.retireAgent("ok", null, List.of("d"), null, null, null, null));
        assertThrows(IllegalArgumentException.class, () -> guard.retireAgent("ok", "s", null, null, null, null, null));
        assertThrows(IllegalArgumentException.class, () -> guard.retireAgent("ok", "s", List.of(), null, null, null, null));
        AgentHandoffRecord defaults = guard.retireAgent("ok-worker", "Summary", List.of("d"), null, null, null, null);
        assertEquals("orchestrator", defaults.retiredBy());
        assertFalse(defaults.preservedPaths().isEmpty());
    }

    @Test
    void exercisesChiefRegistryValidationAndSweepEdgeBranches(@TempDir Path tmpDir) {
        AtomicReference<Instant> now = new AtomicReference<>(Instant.parse("2026-12-10T08:00:00Z"));
        Clock clk = new Clock() {
            @Override public java.time.ZoneId getZone() { return ZoneOffset.UTC; }
            @Override public Clock withZone(java.time.ZoneId zone) { return this; }
            @Override public Instant instant() { return now.get(); }
        };
        OrchestratorProperties props = new OrchestratorProperties();
        props.getChiefs().setStoreDir(tmpDir.resolve("chiefs").toString());
        props.getChiefs().setHeartbeatTtlSeconds(30);
        props.getChiefs().setRequeueWaitSeconds(60);

        ChiefRegistryService reg = new ChiefRegistryService(props, clk);
        assertThrows(IllegalArgumentException.class, () -> reg.register(null, "DEN", "chief-den", null, null, "keychain:d", "a"));
        assertThrows(IllegalArgumentException.class, () -> reg.register("BAD!", "DEN", "chief-den", null, null, "keychain:d", "a"));
        assertThrows(IllegalArgumentException.class, () -> reg.register("den-chief", null, "chief-den", null, null, "keychain:d", "a"));
        assertThrows(IllegalArgumentException.class, () -> reg.register("den-chief", "den", "chief-den", null, null, "keychain:d", "a"));
        assertThrows(IllegalArgumentException.class, () -> reg.register("den-chief", "DEN", "wrong-q", null, null, "keychain:d", "a"));
        assertThrows(IllegalArgumentException.class, () -> reg.register("den-chief", "DEN", "chief-den", null, null, null, "a"));
        assertThrows(IllegalArgumentException.class, () -> reg.register("den-chief", "DEN", "chief-den", null, null, "rawtoken", "a"));

        ChiefRecord r1 = reg.register("den-chief", "DEN", "chief-den", null, null, "keychain:d", "a");
        assertEquals(1, r1.registrations());
        ChiefRecord r2 = reg.register("den-chief", "DEN", "chief-den", List.of("ops", "ops"), "kuser", "vault:d", "a");
        assertEquals(2, r2.registrations());

        reg.register("live-chief", "ORCH", "chief-orch", List.of("go"), "o", "env:O", "a");
        reg.register("no-outbox-chief", "OPF", "chief-opf", List.of("java"), "op", "file:x", "a");
        reg.register("gone-chief", "FBX", "chief-fbx", List.of("java"), "fb", "env:F", "a");
        reg.deregister("gone-chief", "a");
        assertThrows(IllegalStateException.class, () -> reg.heartbeat("gone-chief", "a"));
        assertThrows(IllegalStateException.class, () -> reg.heartbeat("unknown", "a"));
        assertThrows(IllegalStateException.class, () -> reg.deregister("unknown", "a"));
        assertThrows(IllegalStateException.class, () -> reg.enqueueWork("unknown", "ORCH-1", "wf-1"));
        assertThrows(IllegalArgumentException.class, () -> reg.enqueueWork("den-chief", null, "wf-1"));
        assertThrows(IllegalArgumentException.class, () -> reg.enqueueWork("den-chief", "badcard", "wf-1"));
        assertThrows(IllegalArgumentException.class, () -> reg.enqueueWork("den-chief", "ORCH-1", null));
        assertThrows(IllegalArgumentException.class, () -> reg.enqueueWork("den-chief", "ORCH-1", "  "));

        reg.enqueueWork("den-chief", "ORCH-1", "wf-1");
        reg.enqueueWork("den-chief", "ORCH-1", "wf-2");

        now.set(now.get().plusSeconds(40));
        reg.heartbeat("live-chief", "a");
        ChiefRegistryService.SweepResult firstSweep = reg.sweepStale();
        assertTrue(firstSweep.requeued().isEmpty());
        assertEquals(List.of("den-chief", "no-outbox-chief"), firstSweep.staleChiefs());

        now.set(now.get().plusSeconds(40));
        reg.heartbeat("live-chief", "a");
        ChiefRegistryService.SweepResult secondSweep = reg.sweepStale();
        assertEquals(1, secondSweep.requeued().size());

        ChiefRegistryService.SweepResult thirdSweep = reg.sweepStale();
        assertTrue(thirdSweep.requeued().isEmpty());

        assertTrue(reg.get("den-chief").isPresent());
        assertTrue(reg.get("missing").isEmpty());
        assertEquals(4, reg.list().size());
    }
}
