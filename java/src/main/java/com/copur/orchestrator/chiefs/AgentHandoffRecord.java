package com.copur.orchestrator.chiefs;

import java.time.Instant;
import java.util.List;

public record AgentHandoffRecord(
        String agentId,
        String summary,
        List<String> decisions,
        List<String> finished,
        List<String> remaining,
        List<String> preservedPaths,
        Instant retiredAt,
        String retiredBy,
        String sha256
) {}
