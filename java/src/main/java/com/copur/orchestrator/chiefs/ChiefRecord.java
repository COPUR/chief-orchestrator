package com.copur.orchestrator.chiefs;

import java.time.Instant;
import java.util.List;

public record ChiefRecord(
        String chiefId,
        String family,
        String taskQueue,
        List<String> capabilities,
        String kaneoUser,
        String identityRef,
        String status,
        ChiefEffectiveStatus effectiveStatus,
        boolean healthy,
        long heartbeatAgeSeconds,
        Instant lastHeartbeatAt,
        Instant registeredAt,
        int registrations
) {}
