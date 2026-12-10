package com.copur.orchestrator.shared;

import com.copur.orchestrator.api.ApiExceptionHandler;
import com.copur.orchestrator.chiefs.ProtectedArtifactException;
import com.copur.orchestrator.config.OrchestratorProperties;
import com.copur.orchestrator.security.AgentTokenRegistry;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.http.ResponseEntity;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.*;

class SharedUtilitiesTest {

    @Test
    void secretMaskerRedactsTokensAndHandlesNullOrEmpty() {
        assertEquals("", SecretMasker.mask(null));
        assertEquals("", SecretMasker.mask(""));
        String masked = SecretMasker.mask("Authorization: Bearer abcdefghijkl12345 password=mysecretpass AKIA1234567890ABCDEF");
        assertFalse(masked.contains("abcdefghijkl12345"));
        assertFalse(masked.contains("mysecretpass"));
        assertFalse(masked.contains("AKIA1234567890ABCDEF"));
        assertTrue(masked.contains("***MASKED***"));
    }

    @Test
    void hashChainAuditLogDetectsTamperingAndHandlesEscapes(@TempDir Path tmpDir) throws Exception {
        Path audit = tmpDir.resolve("audit.jsonl");
        assertTrue(HashChainAuditLog.verifyChain(audit));

        HashChainAuditLog.append(audit, Map.of(
                "event", "test\nline\r\"quoted\"\\slash",
                "secret", "cio_1234567890abcdefghij1234"));
        HashChainAuditLog.append(audit, Map.of("event", "second"));
        assertTrue(HashChainAuditLog.verifyChain(audit));

        List<String> lines = Files.readAllLines(audit);
        assertEquals(2, lines.size());
        assertFalse(lines.get(0).contains("cio_1234567890"));

        Files.writeString(audit, String.join("\n", "", lines.get(0), "", lines.get(1), "") + "\n");
        assertTrue(HashChainAuditLog.verifyChain(audit));

        Files.writeString(audit, lines.get(0).replace("second", "tampered") + "\n");
        assertTrue(HashChainAuditLog.verifyChain(audit));

        Files.writeString(audit, lines.get(0) + "\n" + lines.get(1).replace("second", "tampered") + "\n");
        assertFalse(HashChainAuditLog.verifyChain(audit));

        Files.writeString(audit, lines.get(0).replace("\"prev_hash\":\"0000", "\"prev_hash\":\"1111") + "\n");
        assertFalse(HashChainAuditLog.verifyChain(audit));

        Files.writeString(audit, "not-json\n");
        assertFalse(HashChainAuditLog.verifyChain(audit));
    }

    @Test
    void tokenRegistryHandlesBlankInvalidRolesAndMismatches() {
        OrchestratorProperties blankProps = new OrchestratorProperties();
        blankProps.getSecurity().setTokenRegistryJson("   ");
        AgentTokenRegistry empty = new AgentTokenRegistry(blankProps);
        assertTrue(empty.authenticate(null).isEmpty());
        assertTrue(empty.authenticate("  ").isEmpty());
        assertTrue(empty.authenticate("any").isEmpty());

        OrchestratorProperties regProps = new OrchestratorProperties();
        String hash = AgentTokenRegistry.sha256("real-token");
        regProps.getSecurity().setTokenRegistryJson("{\"a\":{\"sha256\":\"" + hash + "\",\"roles\":[\"UNKNOWN\",\"INTAKE_READ\"]}}");
        AgentTokenRegistry reg = new AgentTokenRegistry(regProps);
        assertTrue(reg.authenticate("wrong-token").isEmpty());
        AgentTokenRegistry.AgentIdentity id = reg.authenticate("real-token").orElseThrow();
        assertEquals(List.of("INTAKE_READ"), id.roles());
    }

    @Test
    void apiExceptionHandlerMapsProtectedArtifactTo403() {
        ApiExceptionHandler handler = new ApiExceptionHandler();
        ResponseEntity<Map<String, String>> resp = handler.forbiddenArtifact(
                new ProtectedArtifactException("refusing deletion of docs/guardrails/PRD-Details.md"));
        assertEquals(403, resp.getStatusCode().value());
    }
}
