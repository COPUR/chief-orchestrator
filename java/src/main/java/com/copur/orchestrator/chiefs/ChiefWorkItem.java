package com.copur.orchestrator.chiefs;

import java.time.Instant;

public record ChiefWorkItem(
        String chiefId,
        String cardKey,
        String workflowId,
        String state,
        Instant dispatchedAt,
        Instant takenAt,
        Instant requeuedAt,
        String requeueReason
) {}
