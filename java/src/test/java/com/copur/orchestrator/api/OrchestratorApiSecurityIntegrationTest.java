package com.copur.orchestrator.api;

import com.copur.orchestrator.security.AgentTokenRegistry;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.web.servlet.MockMvc;

import java.nio.file.Files;
import java.nio.file.Path;

import static org.hamcrest.Matchers.containsString;
import static org.hamcrest.Matchers.not;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

@SpringBootTest
@AutoConfigureMockMvc
class OrchestratorApiSecurityIntegrationTest {

    private static final String READ_TOKEN = "cio_read_test_token_1234567890abcdef";
    private static final String SUBMIT_TOKEN = "cio_submit_test_token_1234567890abcd";
    private static final String ADMIN_TOKEN = "cio_admin_test_token_1234567890abcdef";
    private static Path tempRoot;

    @DynamicPropertySource
    static void props(DynamicPropertyRegistry reg) throws Exception {
        tempRoot = Files.createTempDirectory("orch-java-it-");
        String registryJson = String.format(
                "{\"agents\":{\"reader\":{\"sha256\":\"%s\",\"roles\":[\"INTAKE_READ\"]},"
                        + "\"submitter\":{\"sha256\":\"%s\",\"roles\":[\"INTAKE_READ\",\"INTAKE_SUBMIT\"]},"
                        + "\"admin\":{\"sha256\":\"%s\",\"roles\":[\"INTAKE_READ\",\"INTAKE_SUBMIT\",\"INTAKE_ADMIN\"]}}}",
                AgentTokenRegistry.sha256(READ_TOKEN),
                AgentTokenRegistry.sha256(SUBMIT_TOKEN),
                AgentTokenRegistry.sha256(ADMIN_TOKEN)
        );
        reg.add("orchestrator.hermes.store-dir", () -> tempRoot.resolve("hermes").toString());
        reg.add("orchestrator.chiefs.store-dir", () -> tempRoot.resolve("chiefs").toString());
        reg.add("orchestrator.verification.handoff-dir", () -> tempRoot.resolve("handoffs").toString());
        reg.add("orchestrator.security.token-registry-json", () -> registryJson);
    }

    @Autowired
    MockMvc mvc;

    @Test
    void healthzIsOpenAndProtectedEndpointsEnforce401And403Rbac() throws Exception {
        mvc.perform(get("/healthz"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.ok").value(true));

        mvc.perform(get("/api/chiefs/health")).andExpect(status().isUnauthorized());
        mvc.perform(get("/api/verification/summary")).andExpect(status().isUnauthorized());
        mvc.perform(get("/api/hermes/orders")).andExpect(status().isUnauthorized());

        mvc.perform(get("/api/chiefs/health").header("Authorization", "Bearer " + READ_TOKEN))
                .andExpect(status().isOk())
                .andExpect(header().string("Cache-Control", containsString("no-store")))
                .andExpect(header().string("X-Content-Type-Options", "nosniff"));

        mvc.perform(get("/api/verification/summary").header("Authorization", "Bearer " + READ_TOKEN))
                .andExpect(status().isOk());

        String orderJson = """
                {
                  "workId": "ORCH-5",
                  "chief": "den-chief",
                  "family": "DEN",
                  "command": "implement java stack",
                  "context": "token=cio_secret_9876543210abcdefghij",
                  "acceptance": "Feature: Java DDD\\n  Scenario: Dispatch\\n    Given auth\\n    When sent\\n    Then ok\\n",
                  "kpis": [{"measure": "coverage_lines", "op": ">=", "target": 85.0}]
                }
                """;

        mvc.perform(post("/api/hermes/dispatch")
                        .header("Authorization", "Bearer " + READ_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(orderJson))
                .andExpect(status().isForbidden());

        mvc.perform(post("/api/hermes/dispatch")
                        .header("Authorization", "Bearer " + SUBMIT_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(orderJson))
                .andExpect(status().isAccepted())
                .andExpect(jsonPath("$.order.workId").value("ORCH-5"))
                .andExpect(jsonPath("$.order.pathUsed").value("api"))
                .andExpect(content().string(not(containsString("cio_secret_9876543210"))))
                .andExpect(content().string(containsString("***MASKED***")));

        mvc.perform(post("/api/hermes/receipts")
                        .header("Authorization", "Bearer " + SUBMIT_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"workId\":\"ORCH-5\",\"status\":\"delivered\",\"detail\":\"ok\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.receipt.status").value("delivered"));

        mvc.perform(get("/api/hermes/orders")
                        .header("Authorization", "Bearer " + READ_TOKEN))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.orders[0].workId").value("ORCH-5"));

        mvc.perform(get("/api/hermes/orders/ORCH-5")
                        .header("Authorization", "Bearer " + READ_TOKEN))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.order.workId").value("ORCH-5"));

        mvc.perform(get("/api/hermes/orders/UNKNOWN-99")
                        .header("Authorization", "Bearer " + READ_TOKEN))
                .andExpect(status().isNotFound());

        mvc.perform(post("/api/hermes/dispatch")
                        .header("Authorization", "Bearer " + SUBMIT_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"workId\":\"bad\"}"))
                .andExpect(status().isUnprocessableEntity());

        mvc.perform(post("/api/hermes/receipts")
                        .header("Authorization", "Bearer " + SUBMIT_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"workId\":\"MISSING-1\",\"status\":\"delivered\",\"detail\":\"x\"}"))
                .andExpect(status().isNotFound());

        mvc.perform(post("/api/chiefs/register")
                        .header("Authorization", "Bearer " + SUBMIT_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"chiefId\":\"den-chief\",\"family\":\"DEN\",\"taskQueue\":\"chief-den\",\"capabilities\":[\"code\"],\"kaneoUser\":\"den\",\"identityRef\":\"keychain:den\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.chiefId").value("den-chief"));

        mvc.perform(post("/api/chiefs/heartbeat")
                        .header("Authorization", "Bearer " + SUBMIT_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"chiefId\":\"den-chief\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.healthy").value(true));

        mvc.perform(post("/api/chiefs/heartbeat")
                        .header("Authorization", "Bearer " + SUBMIT_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"chiefId\":\"unknown-chief\"}"))
                .andExpect(status().isConflict());

        mvc.perform(post("/api/chiefs/sweep-stale")
                        .header("Authorization", "Bearer " + SUBMIT_TOKEN))
                .andExpect(status().isForbidden());

        mvc.perform(post("/api/chiefs/sweep-stale")
                        .header("Authorization", "Bearer " + ADMIN_TOKEN))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.staleChiefs").isArray());

        mvc.perform(get("/api/chiefs/health")
                        .header("Authorization", "Bearer wrong-token"))
                .andExpect(status().isUnauthorized());

        mvc.perform(get("/api/chiefs/health")
                        .header("Authorization", "Basic dXNlcjpwYXNz"))
                .andExpect(status().isUnauthorized());

        mvc.perform(get("/api/chiefs/health")
                        .header("Authorization", "Bear"))
                .andExpect(status().isUnauthorized());

        mvc.perform(post("/api/handoffs/retire")
                        .header("Authorization", "Bearer " + SUBMIT_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"agentId\":\"old\",\"summary\":\"s\",\"decisions\":[\"d\"],\"finished\":[],\"remaining\":[]}"))
                .andExpect(status().isForbidden());

        mvc.perform(post("/api/handoffs/retire")
                        .header("Authorization", "Bearer " + ADMIN_TOKEN)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"agentId\":\"old\",\"summary\":\"s\",\"decisions\":[\"d\"],\"finished\":[],\"remaining\":[]}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.agentId").value("old"));
    }
}
