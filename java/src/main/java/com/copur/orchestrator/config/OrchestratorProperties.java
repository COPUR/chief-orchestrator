package com.copur.orchestrator.config;

import jakarta.validation.Valid;
import jakarta.validation.constraints.DecimalMax;
import jakarta.validation.constraints.DecimalMin;
import jakarta.validation.constraints.Max;
import jakarta.validation.constraints.Min;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotEmpty;
import org.springframework.boot.context.properties.ConfigurationProperties;
import org.springframework.validation.annotation.Validated;

import java.util.ArrayList;
import java.util.List;

@Validated
@ConfigurationProperties(prefix = "orchestrator")
public class OrchestratorProperties {

    @Valid
    private final Hermes hermes = new Hermes();
    @Valid
    private final Chiefs chiefs = new Chiefs();
    @Valid
    private final Verification verification = new Verification();
    @Valid
    private final Security security = new Security();

    public Hermes getHermes() { return hermes; }
    public Chiefs getChiefs() { return chiefs; }
    public Verification getVerification() { return verification; }
    public Security getSecurity() { return security; }

    public static class Hermes {
        private boolean enabled = true;
        @NotBlank
        private String apiUrl = "http://127.0.0.1:8770";
        private boolean fallbackGuiEnabled = true;
        @Min(1) @Max(86400)
        private int maxAllowlistTtlSeconds = 86400;
        @NotEmpty
        private List<String> allowedApps = new ArrayList<>(List.of("Antigravity", "Antigravity IDE", "Docker Desktop"));
        @NotBlank
        private String storeDir = "var/hermes-java";

        public boolean isEnabled() { return enabled; }
        public void setEnabled(boolean enabled) { this.enabled = enabled; }
        public String getApiUrl() { return apiUrl; }
        public void setApiUrl(String apiUrl) { this.apiUrl = apiUrl; }
        public boolean isFallbackGuiEnabled() { return fallbackGuiEnabled; }
        public void setFallbackGuiEnabled(boolean fallbackGuiEnabled) { this.fallbackGuiEnabled = fallbackGuiEnabled; }
        public int getMaxAllowlistTtlSeconds() { return maxAllowlistTtlSeconds; }
        public void setMaxAllowlistTtlSeconds(int maxAllowlistTtlSeconds) { this.maxAllowlistTtlSeconds = maxAllowlistTtlSeconds; }
        public List<String> getAllowedApps() { return allowedApps; }
        public void setAllowedApps(List<String> allowedApps) { this.allowedApps = allowedApps; }
        public String getStoreDir() { return storeDir; }
        public void setStoreDir(String storeDir) { this.storeDir = storeDir; }
    }

    public static class Chiefs {
        @NotBlank
        private String storeDir = "var/chiefs-java";
        @Min(30)
        private int heartbeatTtlSeconds = 900;
        @Min(1)
        private int requeueWaitSeconds = 300;

        public String getStoreDir() { return storeDir; }
        public void setStoreDir(String storeDir) { this.storeDir = storeDir; }
        public int getHeartbeatTtlSeconds() { return heartbeatTtlSeconds; }
        public void setHeartbeatTtlSeconds(int heartbeatTtlSeconds) { this.heartbeatTtlSeconds = heartbeatTtlSeconds; }
        public int getRequeueWaitSeconds() { return requeueWaitSeconds; }
        public void setRequeueWaitSeconds(int requeueWaitSeconds) { this.requeueWaitSeconds = requeueWaitSeconds; }
    }

    public static class Verification {
        @DecimalMin("85.0") @DecimalMax("100.0")
        private double minCoveragePct = 85.0;
        private boolean requireDigestPinning = true;
        @NotEmpty
        private List<String> blockSeverities = new ArrayList<>(List.of("CRITICAL", "KEV"));
        @NotBlank
        private String handoffDir = "var/handoffs-java";
        @NotBlank
        private String dockerfilePath = "../deploy/intake/Dockerfile";
        @NotEmpty
        private List<String> protectedPaths = new ArrayList<>(List.of(
                "skills", "rules", "briefs", "brief", "orders", "var/orders",
                "adr", "docs/guardrails", "intentions", "handoff.md", "transcript.jsonl"));

        public double getMinCoveragePct() { return minCoveragePct; }
        public void setMinCoveragePct(double minCoveragePct) { this.minCoveragePct = minCoveragePct; }
        public boolean isRequireDigestPinning() { return requireDigestPinning; }
        public void setRequireDigestPinning(boolean requireDigestPinning) { this.requireDigestPinning = requireDigestPinning; }
        public List<String> getBlockSeverities() { return blockSeverities; }
        public void setBlockSeverities(List<String> blockSeverities) { this.blockSeverities = blockSeverities; }
        public String getHandoffDir() { return handoffDir; }
        public void setHandoffDir(String handoffDir) { this.handoffDir = handoffDir; }
        public String getDockerfilePath() { return dockerfilePath; }
        public void setDockerfilePath(String dockerfilePath) { this.dockerfilePath = dockerfilePath; }
        public List<String> getProtectedPaths() { return protectedPaths; }
        public void setProtectedPaths(List<String> protectedPaths) { this.protectedPaths = protectedPaths; }
    }

    public static class Security {
        private String tokenRegistryJson = "";

        public String getTokenRegistryJson() { return tokenRegistryJson; }
        public void setTokenRegistryJson(String tokenRegistryJson) { this.tokenRegistryJson = tokenRegistryJson; }
    }
}
