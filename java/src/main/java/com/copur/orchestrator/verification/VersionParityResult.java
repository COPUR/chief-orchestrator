package com.copur.orchestrator.verification;

import java.util.List;

public record VersionParityResult(
        String oldPackage,
        String newPackage,
        String feature,
        String verdict,
        List<String> unexpectedDiffs,
        String datasetSha256
) {}
