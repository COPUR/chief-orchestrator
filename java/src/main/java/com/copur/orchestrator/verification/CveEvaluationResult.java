package com.copur.orchestrator.verification;

import java.util.List;

public record CveEvaluationResult(
        boolean ok,
        List<CveFinding> blocking,
        int criticalCount,
        int highCount,
        int kevCount,
        int total
) {}
