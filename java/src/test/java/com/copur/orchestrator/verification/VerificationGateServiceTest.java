package com.copur.orchestrator.verification;

import com.copur.orchestrator.config.OrchestratorProperties;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.*;

class VerificationGateServiceTest {

    private VerificationGateService gate() {
        return new VerificationGateService(new OrchestratorProperties());
    }

    @Test
    void checksDockerfileDigestPinningAndRejectsLatest() {
        DockerfilePinningResult ok = gate().checkDockerfilePinning(
                "FROM eclipse-temurin@sha256:" + "a".repeat(64) + "\nUSER 10001\n");
        assertTrue(ok.ok());
        assertTrue(ok.violations().isEmpty());

        DockerfilePinningResult bad = gate().checkDockerfilePinning(
                "FROM python:3.13-slim\nFROM eclipse-temurin:latest\n");
        assertFalse(bad.ok());
        assertEquals(2, bad.violations().size());
    }

    @Test
    void blocksCriticalAndKevCvesOnly() {
        CveEvaluationResult highOnly = gate().evaluateCveFindings(List.of(
                new CveFinding("CVE-2026-0001", "HIGH", false, "jackson")));
        assertTrue(highOnly.ok());
        assertEquals(1, highOnly.highCount());

        CveEvaluationResult blocked = gate().evaluateCveFindings(List.of(
                new CveFinding("CVE-2026-0002", "CRITICAL", false, "mongodb"),
                new CveFinding("CVE-2026-0003", "MEDIUM", true, "tar")));
        assertFalse(blocked.ok());
        assertEquals(2, blocked.blocking().size());
    }

    @Test
    void verifiesDifferentialVersionParityAndDetectsDatasetTampering(@TempDir Path tmpDir) throws Exception {
        byte[] raw = "{\"v\":1}\n{\"v\":2}\n".getBytes(StandardCharsets.UTF_8);
        Path ds = tmpDir.resolve("golden");
        Files.createDirectories(ds);
        Files.write(ds.resolve("inputs.jsonl"), raw);
        String sha = HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(raw));
        Files.writeString(ds.resolve("dataset.sha256"), sha);

        List<Map<String, Object>> oldOuts = List.of(
                Map.of("fn", 1, "ts", "2026-12-10T01:00:00Z"),
                Map.of("fn", 2, "id", "550e8400-e29b-41d4-a716-446655440000"));
        List<Map<String, Object>> newOuts = List.of(
                Map.of("fn", 1, "ts", "2026-12-10T02:00:00Z"),
                Map.of("fn", 2, "id", "123e4567-e89b-12d3-a456-426614174000"));

        VersionParityResult parity = gate().verifyVersionParity(
                "pkg-1", "pkg-2", "DEN-S2", ds, oldOuts, newOuts, false, List.of());
        assertEquals("verified", parity.verdict());
        assertTrue(parity.unexpectedDiffs().isEmpty());

        VersionParityResult drift = gate().verifyVersionParity(
                "pkg-1", "pkg-2", "DEN-S2", ds, oldOuts,
                List.of(Map.of("fn", 99), Map.of("fn", 2)), false, List.of());
        assertEquals("rejected", drift.verdict());

        Files.writeString(ds.resolve("dataset.sha256"), "0".repeat(64));
        assertThrows(IllegalStateException.class, () -> gate().verifyVersionParity(
                "pkg-1", "pkg-2", "DEN-S2", ds, oldOuts, newOuts, false, List.of()));
    }

    @Test
    void releaseReadinessEnforces85CoverageManifestAndSecurity() {
        ReleaseReadinessVerdict ok = gate().evaluateReleaseReadiness(
                92.5, 0, 0, 0, true,
                new CveEvaluationResult(true, List.of(), 0, 0, 0, 0),
                new DockerfilePinningResult(true, List.of("img@sha256:" + "a".repeat(64)), List.of()),
                new VersionParityResult("pkg-1", "pkg-2", "F1", "verified", List.of(), "sha"));
        assertEquals("verified", ok.verdict());

        ReleaseReadinessVerdict bad = gate().evaluateReleaseReadiness(
                84.9, 1, 1, 0, false,
                new CveEvaluationResult(false, List.of(new CveFinding("CVE-1", "CRITICAL", false, "x")), 1, 0, 0, 1),
                new DockerfilePinningResult(false, List.of("node:latest"), List.of("unpinned")),
                new VersionParityResult("pkg-1", "pkg-2", "F1", "rejected", List.of("fn mismatch"), "sha"));
        assertEquals("blocked", bad.verdict());
        assertTrue(bad.reasons().size() >= 6);
    }

    @Test
    void exercisesDockerfileParityAndReadinessBranches(@TempDir Path tmpDir) throws Exception {
        DockerfilePinningResult scratchRes = gate().checkDockerfilePinning(
                "\n# comment\nENV FOO=bar\nFROM --platform=linux/arm64 scratch\n");
        assertTrue(scratchRes.ok());
        assertTrue(scratchRes.images().isEmpty());

        OrchestratorProperties relaxed = new OrchestratorProperties();
        relaxed.getVerification().setRequireDigestPinning(false);
        relaxed.getVerification().setBlockSeverities(List.of("CRITICAL"));
        Path missingDf = tmpDir.resolve("missing.Dockerfile");
        relaxed.getVerification().setDockerfilePath(missingDf.toString());
        VerificationGateService relaxedGate = new VerificationGateService(relaxed);

        DockerfilePinningResult tagRes = relaxedGate.checkDockerfilePinning("FROM alpine:3.21\n");
        assertTrue(tagRes.ok());
        assertFalse(relaxedGate.checkDockerfilePinning("FROM alpine:latest\n").ok());
        assertFalse(relaxedGate.summary().isEmpty());

        Path existingDf = tmpDir.resolve("Dockerfile");
        Files.writeString(existingDf, "FROM alpine:3.21\n");
        relaxed.getVerification().setDockerfilePath(existingDf.toString());
        VerificationGateService fileGate = new VerificationGateService(relaxed);
        assertTrue(((DockerfilePinningResult) fileGate.summary().get("dockerfile")).ok());

        CveEvaluationResult nullCve = relaxedGate.evaluateCveFindings(null);
        assertTrue(nullCve.ok());
        assertTrue(relaxedGate.evaluateCveFindings(List.of(new CveFinding("CVE-X", null, true, "p"))).ok());
        assertFalse(gate().evaluateCveFindings(List.of(new CveFinding("CVE-X", null, true, "p"))).ok());

        Path dsNoSha = tmpDir.resolve("no-sha");
        Files.createDirectories(dsNoSha);
        Files.writeString(dsNoSha.resolve("inputs.jsonl"), "{}\n");
        VersionParityResult expectedAllowed = gate().verifyVersionParity(
                "v1", "v2", "F1", dsNoSha,
                List.of(Map.of("v", 1, "ts", "not-iso")),
                List.of(Map.of("v", 2)),
                true, List.of("0:ts:not-iso->null", "0:v:1->2"));
        assertEquals("verified", expectedAllowed.verdict());

        VersionParityResult lenMismatch = gate().verifyVersionParity(
                "v1", "v2", "F1", dsNoSha, List.of(Map.of("a", 1)), List.of(), false, List.of());
        assertEquals("rejected", lenMismatch.verdict());
        assertThrows(IllegalStateException.class, () -> gate().verifyVersionParity(
                "v1", "v2", "F1", tmpDir.resolve("missing-ds"), List.of(), List.of(), false, List.of()));

        ReleaseReadinessVerdict nullInputs = gate().evaluateReleaseReadiness(
                90.0, 0, 0, 2, true, null, null, null);
        assertEquals("blocked", nullInputs.verdict());
        assertEquals(3, nullInputs.reasons().size());
    }
}
