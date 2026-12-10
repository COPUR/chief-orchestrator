package com.copur.orchestrator.hermes;

@FunctionalInterface
public interface HermesDeliveryPort {
    DeliveryResult send(HermesOrder order);

    record DeliveryResult(String status, String detail) {}
}
