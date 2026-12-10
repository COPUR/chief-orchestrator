package com.copur.orchestrator.api;

import com.copur.orchestrator.chiefs.AgentHandoffGuardService;
import com.copur.orchestrator.chiefs.AgentHandoffRecord;
import com.copur.orchestrator.chiefs.ChiefRecord;
import com.copur.orchestrator.chiefs.ChiefRegistryService;
import com.copur.orchestrator.hermes.DeliveryReceipt;
import com.copur.orchestrator.hermes.HermesBridgeService;
import com.copur.orchestrator.hermes.HermesOrder;
import com.copur.orchestrator.verification.VerificationGateService;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.security.core.Authentication;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

import java.util.List;
import java.util.Map;

@RestController
public class OrchestratorApiController {

    private final HermesBridgeService hermes;
    private final ChiefRegistryService chiefs;
    private final AgentHandoffGuardService handoffs;
    private final VerificationGateService verification;

    public OrchestratorApiController(HermesBridgeService hermes, ChiefRegistryService chiefs,
                                     AgentHandoffGuardService handoffs, VerificationGateService verification) {
        this.hermes = hermes;
        this.chiefs = chiefs;
        this.handoffs = handoffs;
        this.verification = verification;
    }

    public record RegisterChiefRequest(String chiefId, String family, String taskQueue, List<String> capabilities,
                                       String kaneoUser, String identityRef) {}
    public record HeartbeatRequest(String chiefId) {}
    public record ReceiptRequest(String workId, String status, String detail) {}
    public record RetireAgentRequest(String agentId, String summary, List<String> decisions,
                                     List<String> finished, List<String> remaining, List<String> preservedPaths) {}

    @GetMapping("/healthz")
    public Map<String, Object> healthz() {
        return Map.of("ok", true);
    }

    @GetMapping("/api/chiefs/health")
    @PreAuthorize("hasAnyRole('INTAKE_READ', 'INTAKE_ADMIN')")
    public Map<String, List<ChiefRecord>> chiefsHealth() {
        return Map.of("chiefs", chiefs.list());
    }

    @PostMapping("/api/chiefs/register")
    @PreAuthorize("hasAnyRole('INTAKE_SUBMIT', 'INTAKE_ADMIN')")
    public ChiefRecord registerChief(@RequestBody RegisterChiefRequest req, Authentication auth) {
        return chiefs.register(req.chiefId(), req.family(), req.taskQueue(), req.capabilities(),
                req.kaneoUser(), req.identityRef(), auth.getName());
    }

    @PostMapping("/api/chiefs/heartbeat")
    @PreAuthorize("hasAnyRole('INTAKE_SUBMIT', 'INTAKE_ADMIN')")
    public ChiefRecord heartbeat(@RequestBody HeartbeatRequest req, Authentication auth) {
        return chiefs.heartbeat(req.chiefId(), auth.getName());
    }

    @PostMapping("/api/chiefs/sweep-stale")
    @PreAuthorize("hasRole('INTAKE_ADMIN')")
    public ChiefRegistryService.SweepResult sweepStale() {
        return chiefs.sweepStale();
    }

    @PostMapping("/api/hermes/dispatch")
    @PreAuthorize("hasAnyRole('INTAKE_SUBMIT', 'INTAKE_ADMIN')")
    public ResponseEntity<Map<String, Object>> dispatch(@RequestBody HermesOrder order, Authentication auth) {
        HermesBridgeService.OrderRecord rec = hermes.dispatch(order, auth.getName());
        return ResponseEntity.status(HttpStatus.ACCEPTED).body(Map.of("order", rec));
    }

    @GetMapping("/api/hermes/orders")
    @PreAuthorize("hasAnyRole('INTAKE_READ', 'INTAKE_ADMIN')")
    public Map<String, Object> listOrders() {
        return Map.of("orders", hermes.listOrders());
    }

    @GetMapping("/api/hermes/orders/{workId}")
    @PreAuthorize("hasAnyRole('INTAKE_READ', 'INTAKE_ADMIN')")
    public ResponseEntity<Map<String, Object>> getOrder(@PathVariable String workId) {
        return hermes.getOrder(workId)
                .<ResponseEntity<Map<String, Object>>>map(o -> ResponseEntity.ok(Map.of("order", o)))
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "order not found")));
    }

    @PostMapping("/api/hermes/receipts")
    @PreAuthorize("hasAnyRole('INTAKE_SUBMIT', 'INTAKE_ADMIN')")
    public Map<String, Object> recordReceipt(@RequestBody ReceiptRequest req, Authentication auth) {
        DeliveryReceipt receipt = hermes.recordReceipt(req.workId(), req.status(), req.detail(), auth.getName());
        return Map.of("receipt", receipt);
    }

    @GetMapping("/api/verification/summary")
    @PreAuthorize("hasAnyRole('INTAKE_READ', 'INTAKE_ADMIN')")
    public Map<String, Object> verificationSummary() {
        return verification.summary();
    }

    @PostMapping("/api/handoffs/retire")
    @PreAuthorize("hasRole('INTAKE_ADMIN')")
    public AgentHandoffRecord retireAgent(@RequestBody RetireAgentRequest req, Authentication auth) {
        return handoffs.retireAgent(req.agentId(), req.summary(), req.decisions(),
                req.finished(), req.remaining(), req.preservedPaths(), auth.getName());
    }
}
