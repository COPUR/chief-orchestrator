package com.copur.orchestrator.hermes;

import com.copur.orchestrator.config.OrchestratorProperties;
import com.copur.orchestrator.shared.HashChainAuditLog;
import com.copur.orchestrator.shared.SecretMasker;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;

import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.regex.Pattern;

@Service
public class HermesBridgeService {

    private static final Pattern WORK_ID_RE = Pattern.compile("^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$");
    private static final Pattern CHIEF_RE = Pattern.compile("^[a-z0-9][a-z0-9_.-]{0,40}$");
    private static final Pattern FAMILY_RE = Pattern.compile("^[A-Z][A-Z0-9]{1,15}$");
    private static final Set<String> VALID_RECEIPTS = Set.of("delivered", "failed", "blocked", "expired");

    private final Path auditPath;
    private final BoundedDesktopPolicy policy;
    private final HermesDeliveryPort apiPort;
    private final HermesDeliveryPort guiPort;
    private final Clock clock;
    private final Map<String, OrderRecord> orders = new ConcurrentHashMap<>();

    public record OrderRecord(
            String workId,
            String chief,
            String family,
            String command,
            String context,
            String acceptance,
            List<HermesOrder.KpiSpec> kpis,
            List<String> allowedApps,
            int allowlistTtlSeconds,
            String fallbackReason,
            String pathUsed,
            String status,
            String detail,
            Instant createdAt,
            Instant updatedAt,
            Instant expiresAt,
            List<DeliveryReceipt> receipts
    ) {}

    @Autowired
    public HermesBridgeService(OrchestratorProperties props, Clock clock) {
        this(props,
                order -> new HermesDeliveryPort.DeliveryResult("delivered", "accepted via API"),
                null,
                clock);
    }

    public HermesBridgeService(OrchestratorProperties props, HermesDeliveryPort apiPort,
                               HermesDeliveryPort guiPort, Clock clock) {
        OrchestratorProperties.Hermes h = props.getHermes();
        this.auditPath = Path.of(h.getStoreDir()).resolve("audit.jsonl");
        this.policy = new BoundedDesktopPolicy(Set.copyOf(h.getAllowedApps()),
                h.getMaxAllowlistTtlSeconds(), h.isFallbackGuiEnabled());
        this.apiPort = apiPort != null ? apiPort : order -> new HermesDeliveryPort.DeliveryResult("delivered", "accepted");
        this.guiPort = guiPort;
        this.clock = clock;
    }

    public OrderRecord dispatch(HermesOrder raw, String actor) {
        if (raw == null || raw.workId() == null || !WORK_ID_RE.matcher(raw.workId().trim()).matches()) {
            throw new HermesDomainException("invalid workId");
        }
        if (raw.chief() == null || !CHIEF_RE.matcher(raw.chief().trim()).matches()) {
            throw new HermesDomainException("invalid chief");
        }
        if (raw.family() == null || !FAMILY_RE.matcher(raw.family().trim()).matches()) {
            throw new HermesDomainException("invalid family");
        }
        if (raw.command() == null || raw.command().isBlank()) {
            throw new HermesDomainException("command is required");
        }
        GherkinValidator.validate(raw.acceptance());
        if (raw.kpis() == null || raw.kpis().isEmpty()) {
            throw new HermesDomainException("kpis must be non-empty");
        }
        int ttl = raw.allowlistTtlSeconds() != null ? raw.allowlistTtlSeconds() : policy.maxTtlSeconds();
        List<String> apps = policy.validate(
                raw.allowedApps() != null ? raw.allowedApps() : List.copyOf(policy.allowedApps()), ttl);

        HermesOrder clean = new HermesOrder(
                raw.workId().trim(), raw.chief().trim(), raw.family().trim(),
                SecretMasker.mask(raw.command().trim()),
                SecretMasker.mask(raw.context() == null ? "" : raw.context()),
                SecretMasker.mask(raw.acceptance()),
                raw.kpis(), apps, ttl,
                SecretMasker.mask(raw.fallbackReason() == null ? "" : raw.fallbackReason().trim()),
                SecretMasker.mask(raw.deadline() == null ? "" : raw.deadline().trim()),
                raw.guardrails() == null ? List.of() : raw.guardrails().stream().map(SecretMasker::mask).toList()
        );

        Instant now = clock.instant();
        Instant expiresAt = now.plusSeconds(ttl);
        String pathUsed = "api";
        String status;
        String detail;
        try {
            HermesDeliveryPort.DeliveryResult res = apiPort.send(clean);
            status = VALID_RECEIPTS.contains(res.status()) ? res.status() : "delivered";
            detail = SecretMasker.mask(res.detail());
        } catch (RuntimeException apiErr) {
            if (!policy.fallbackGuiEnabled() || guiPort == null) {
                pathUsed = "none";
                status = "failed";
                detail = SecretMasker.mask("api_failed (" + apiErr.getMessage() + "); gui_fallback_disabled");
            } else if (clean.fallbackReason().isBlank()) {
                throw new HermesDomainException("fallbackReason is required when API fails and GUI fallback is attempted");
            } else {
                pathUsed = "gui";
                try {
                    HermesDeliveryPort.DeliveryResult gres = guiPort.send(clean);
                    status = VALID_RECEIPTS.contains(gres.status()) ? gres.status() : "delivered";
                    detail = SecretMasker.mask(gres.detail());
                } catch (RuntimeException guiErr) {
                    status = "blocked";
                    detail = SecretMasker.mask("gui_failed: " + guiErr.getMessage());
                }
            }
        }

        DeliveryReceipt initial = new DeliveryReceipt(clean.workId(), status, detail, SecretMasker.mask(actor), now);
        OrderRecord rec = new OrderRecord(
                clean.workId(), clean.chief(), clean.family(), clean.command(), clean.context(),
                clean.acceptance(), clean.kpis(), clean.allowedApps(), ttl, clean.fallbackReason(),
                pathUsed, status, detail, now, now, expiresAt, new ArrayList<>(List.of(initial))
        );
        orders.put(clean.workId(), rec);
        HashChainAuditLog.append(auditPath, Map.of(
                "event", "hermes_dispatch", "by", SecretMasker.mask(actor), "at", now.toString(),
                "work_id", clean.workId(), "chief", clean.chief(), "path_used", pathUsed, "status", status));
        return rec;
    }

    public DeliveryReceipt recordReceipt(String workId, String status, String detail, String actor) {
        if (!VALID_RECEIPTS.contains(status)) {
            throw new HermesDomainException("invalid receipt status: " + status);
        }
        OrderRecord cur = orders.get(workId);
        if (cur == null) {
            throw new HermesDomainException("unknown workId: " + workId);
        }
        Instant now = clock.instant();
        String maskedDetail = SecretMasker.mask(detail == null ? "" : detail);
        DeliveryReceipt rec = new DeliveryReceipt(workId, status, maskedDetail, SecretMasker.mask(actor), now);
        List<DeliveryReceipt> nextReceipts = new ArrayList<>(cur.receipts());
        nextReceipts.add(rec);
        orders.put(workId, new OrderRecord(
                cur.workId(), cur.chief(), cur.family(), cur.command(), cur.context(),
                cur.acceptance(), cur.kpis(), cur.allowedApps(), cur.allowlistTtlSeconds(), cur.fallbackReason(),
                cur.pathUsed(), status, maskedDetail, cur.createdAt(), now, cur.expiresAt(), nextReceipts));
        HashChainAuditLog.append(auditPath, Map.of(
                "event", "hermes_receipt", "by", SecretMasker.mask(actor), "at", now.toString(),
                "work_id", workId, "status", status));
        return rec;
    }

    public List<String> expireStaleOrders() {
        Instant now = clock.instant();
        List<String> expired = new ArrayList<>();
        for (Map.Entry<String, OrderRecord> e : orders.entrySet()) {
            OrderRecord cur = e.getValue();
            if (("delivered".equals(cur.status()) || "blocked".equals(cur.status())) && now.isAfter(cur.expiresAt())) {
                List<DeliveryReceipt> nextReceipts = new ArrayList<>(cur.receipts());
                nextReceipts.add(new DeliveryReceipt(cur.workId(), "expired", "allowlist ttl elapsed", "orchestrator", now));
                orders.put(cur.workId(), new OrderRecord(
                        cur.workId(), cur.chief(), cur.family(), cur.command(), cur.context(),
                        cur.acceptance(), cur.kpis(), cur.allowedApps(), cur.allowlistTtlSeconds(), cur.fallbackReason(),
                        cur.pathUsed(), "expired", "allowlist ttl elapsed", cur.createdAt(), now, cur.expiresAt(), nextReceipts));
                HashChainAuditLog.append(auditPath, Map.of(
                        "event", "hermes_expired", "by", "orchestrator", "at", now.toString(), "work_id", cur.workId()));
                expired.add(cur.workId());
            }
        }
        expired.sort(String::compareTo);
        return expired;
    }

    public Optional<OrderRecord> getOrder(String workId) {
        return Optional.ofNullable(orders.get(workId));
    }

    public List<OrderRecord> listOrders() {
        return orders.values().stream()
                .sorted(Comparator.comparing(OrderRecord::createdAt).reversed())
                .toList();
    }
}
