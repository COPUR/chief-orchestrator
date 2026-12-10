package com.copur.orchestrator.hermes;

import java.util.List;

public record HermesOrder(
        String workId,
        String chief,
        String family,
        String command,
        String context,
        String acceptance,
        List<KpiSpec> kpis,
        List<String> allowedApps,
        Integer allowlistTtlSeconds,
        String fallbackReason,
        String deadline,
        List<String> guardrails
) {
    public record KpiSpec(String measure, String op, Object target) {}
}
