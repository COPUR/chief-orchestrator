package com.copur.orchestrator.verification;

import java.util.List;

public record ReleaseReadinessVerdict(
        String verdict,
        List<String> reasons,
        double coverageLines,
        double minCoveragePct
) {}
