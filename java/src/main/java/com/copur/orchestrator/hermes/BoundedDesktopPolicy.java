package com.copur.orchestrator.hermes;

import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

public record BoundedDesktopPolicy(Set<String> allowedApps, int maxTtlSeconds, boolean fallbackGuiEnabled) {

    public static final Set<String> CANONICAL_APPS = Set.of("Antigravity", "Antigravity IDE", "Docker Desktop");
    public static final int MAX_TTL_SECONDS = 86400;

    public BoundedDesktopPolicy {
        if (maxTtlSeconds < 1 || maxTtlSeconds > MAX_TTL_SECONDS) {
            throw new HermesDomainException("maxTtlSeconds must be 1.." + MAX_TTL_SECONDS);
        }
        if (allowedApps == null || allowedApps.isEmpty() || !CANONICAL_APPS.containsAll(allowedApps)) {
            throw new HermesDomainException("allowedApps must be a non-empty subset of " + CANONICAL_APPS);
        }
        allowedApps = Set.copyOf(allowedApps);
    }

    public List<String> validate(List<String> requestedApps, int ttlSeconds) {
        if (ttlSeconds < 1 || ttlSeconds > maxTtlSeconds) {
            throw new HermesDomainException("allowlistTtlSeconds must be 1.." + maxTtlSeconds);
        }
        if (requestedApps == null || requestedApps.isEmpty()) {
            throw new HermesDomainException("allowedApps must be non-empty");
        }
        for (String app : requestedApps) {
            if (!allowedApps.contains(app)) {
                throw new HermesDomainException("disallowed desktop app requested: " + app);
            }
        }
        return List.copyOf(new LinkedHashSet<>(requestedApps));
    }
}
