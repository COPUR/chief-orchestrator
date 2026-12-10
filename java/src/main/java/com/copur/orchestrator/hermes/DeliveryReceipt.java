package com.copur.orchestrator.hermes;

import java.time.Instant;

public record DeliveryReceipt(String workId, String status, String detail, String by, Instant at) {}
