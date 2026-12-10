package com.copur.orchestrator.chiefs;

import com.copur.orchestrator.config.OrchestratorProperties;
import com.copur.orchestrator.shared.HashChainAuditLog;
import com.copur.orchestrator.shared.SecretMasker;
import org.springframework.stereotype.Service;

import java.nio.file.Path;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.ConcurrentHashMap;
import java.util.regex.Pattern;

@Service
public class ChiefRegistryService {

    private static final Pattern CHIEF_ID_RE = Pattern.compile("^[a-z0-9][a-z0-9_.-]{0,40}$");
    private static final Pattern FAMILY_RE = Pattern.compile("^[A-Z][A-Z0-9]{1,15}$");
    private static final Pattern IDENTITY_REF_RE = Pattern.compile("^(keychain|vault|file|env):[A-Za-z0-9][A-Za-z0-9._-]{0,80}$");
    private static final Pattern CARD_RE = Pattern.compile("^[A-Za-z0-9]{1,16}-[0-9]{1,7}$");

    private record StoredChief(
            String chiefId, String family, String taskQueue, List<String> capabilities,
            String kaneoUser, String identityRef, String status, Instant registeredAt,
            Instant lastHeartbeat, int registrations
    ) {}

    public record SweepResult(List<String> staleChiefs, List<ChiefWorkItem> requeued) {}

    private final Path auditPath;
    private final int ttlSeconds;
    private final int requeueWaitSeconds;
    private final Clock clock;
    private final Map<String, StoredChief> chiefs = new ConcurrentHashMap<>();
    private final Map<String, List<ChiefWorkItem>> outbox = new ConcurrentHashMap<>();

    public ChiefRegistryService(OrchestratorProperties props, Clock clock) {
        OrchestratorProperties.Chiefs cfg = props.getChiefs();
        this.auditPath = Path.of(cfg.getStoreDir()).resolve("audit.jsonl");
        this.ttlSeconds = cfg.getHeartbeatTtlSeconds();
        this.requeueWaitSeconds = cfg.getRequeueWaitSeconds();
        this.clock = clock;
    }

    public ChiefRecord register(String chiefId, String family, String taskQueue, List<String> capabilities,
                                String kaneoUser, String identityRef, String by) {
        if (chiefId == null || !CHIEF_ID_RE.matcher(chiefId).matches()) {
            throw new IllegalArgumentException("invalid chiefId: " + chiefId);
        }
        if (family == null || !FAMILY_RE.matcher(family).matches()) {
            throw new IllegalArgumentException("invalid family: " + family);
        }
        String expectedQueue = "chief-" + family.toLowerCase();
        if (!expectedQueue.equals(taskQueue)) {
            throw new IllegalArgumentException("taskQueue must be " + expectedQueue);
        }
        if (identityRef == null || !IDENTITY_REF_RE.matcher(identityRef).matches()) {
            throw new IllegalArgumentException("identityRef must reference vault/keychain/file/env, never a raw token");
        }
        Instant now = clock.instant();
        StoredChief prev = chiefs.get(chiefId);
        List<String> sortedCaps = capabilities == null ? List.of() : capabilities.stream().distinct().sorted().toList();
        StoredChief stored = new StoredChief(
                chiefId, family, taskQueue, sortedCaps,
                kaneoUser == null ? "" : kaneoUser, identityRef, "live",
                prev == null ? now : prev.registeredAt(), now, prev == null ? 1 : prev.registrations() + 1
        );
        chiefs.put(chiefId, stored);
        HashChainAuditLog.append(auditPath, Map.of(
                "event", "register", "by", SecretMasker.mask(by), "at", now.toString(),
                "chief_id", chiefId, "family", family, "task_queue", taskQueue));
        return toView(stored, now);
    }

    public ChiefRecord heartbeat(String chiefId, String by) {
        StoredChief cur = chiefs.get(chiefId);
        if (cur == null || !"live".equals(cur.status())) {
            throw new IllegalStateException("chief is not live: " + chiefId);
        }
        Instant now = clock.instant();
        StoredChief updated = new StoredChief(
                cur.chiefId(), cur.family(), cur.taskQueue(), cur.capabilities(), cur.kaneoUser(),
                cur.identityRef(), cur.status(), cur.registeredAt(), now, cur.registrations());
        chiefs.put(chiefId, updated);
        HashChainAuditLog.append(auditPath, Map.of(
                "event", "heartbeat", "by", SecretMasker.mask(by), "at", now.toString(), "chief_id", chiefId));
        return toView(updated, now);
    }

    public ChiefRecord deregister(String chiefId, String by) {
        StoredChief cur = chiefs.get(chiefId);
        if (cur == null) {
            throw new IllegalStateException("unknown chief: " + chiefId);
        }
        Instant now = clock.instant();
        StoredChief updated = new StoredChief(
                cur.chiefId(), cur.family(), cur.taskQueue(), cur.capabilities(), cur.kaneoUser(),
                cur.identityRef(), "deregistered", cur.registeredAt(), cur.lastHeartbeat(), cur.registrations());
        chiefs.put(chiefId, updated);
        HashChainAuditLog.append(auditPath, Map.of(
                "event", "deregister", "by", SecretMasker.mask(by), "at", now.toString(), "chief_id", chiefId));
        return toView(updated, now);
    }

    public ChiefWorkItem enqueueWork(String chiefId, String cardKey, String workflowId) {
        if (!chiefs.containsKey(chiefId)) {
            throw new IllegalStateException("unknown chief: " + chiefId);
        }
        if (cardKey == null || !CARD_RE.matcher(cardKey).matches() || workflowId == null || workflowId.isBlank()) {
            throw new IllegalArgumentException("work requires valid cardKey and workflowId");
        }
        Instant now = clock.instant();
        ChiefWorkItem item = new ChiefWorkItem(chiefId, cardKey, workflowId, "dispatched", now, null, null, null);
        outbox.compute(chiefId, (k, v) -> {
            List<ChiefWorkItem> next = v == null ? new ArrayList<>() : new ArrayList<>(v.stream()
                    .filter(w -> !cardKey.equals(w.cardKey())).toList());
            next.add(item);
            return next;
        });
        HashChainAuditLog.append(auditPath, Map.of(
                "event", "dispatch", "by", "orchestrator", "at", now.toString(),
                "chief_id", chiefId, "card", cardKey, "workflow_id", workflowId));
        return item;
    }

    public SweepResult sweepStale() {
        Instant now = clock.instant();
        List<String> stale = new ArrayList<>();
        List<ChiefWorkItem> requeued = new ArrayList<>();
        for (StoredChief ch : chiefs.values().stream().sorted(Comparator.comparing(StoredChief::chiefId)).toList()) {
            if (!"live".equals(ch.status())) {
                continue;
            }
            long age = Duration.between(ch.lastHeartbeat(), now).getSeconds();
            if (age <= ttlSeconds) {
                continue;
            }
            stale.add(ch.chiefId());
            HashChainAuditLog.append(auditPath, Map.of(
                    "event", "stale_detected", "by", "orchestrator", "at", now.toString(), "chief_id", ch.chiefId()));
            List<ChiefWorkItem> box = outbox.get(ch.chiefId());
            if (box != null) {
                List<ChiefWorkItem> updatedBox = new ArrayList<>();
                for (ChiefWorkItem w : box) {
                    Instant ref = w.takenAt() != null ? w.takenAt() : w.dispatchedAt();
                    long elapsed = Duration.between(ref, now).getSeconds();
                    if (("dispatched".equals(w.state()) || "taken".equals(w.state())) && elapsed >= requeueWaitSeconds) {
                        ChiefWorkItem rq = new ChiefWorkItem(w.chiefId(), w.cardKey(), w.workflowId(), "requeued",
                                w.dispatchedAt(), w.takenAt(), now, "chief_heartbeat_stale");
                        updatedBox.add(rq);
                        requeued.add(rq);
                        HashChainAuditLog.append(auditPath, Map.of(
                                "event", "work_requeued", "by", "orchestrator", "at", now.toString(),
                                "chief_id", ch.chiefId(), "card", w.cardKey(), "workflow_id", w.workflowId()));
                    } else {
                        updatedBox.add(w);
                    }
                }
                outbox.put(ch.chiefId(), updatedBox);
            }
        }
        return new SweepResult(stale, requeued);
    }

    public Optional<ChiefRecord> get(String chiefId) {
        StoredChief ch = chiefs.get(chiefId);
        return ch == null ? Optional.empty() : Optional.of(toView(ch, clock.instant()));
    }

    public List<ChiefRecord> list() {
        Instant now = clock.instant();
        return chiefs.values().stream()
                .sorted(Comparator.comparing(StoredChief::chiefId))
                .map(c -> toView(c, now))
                .toList();
    }

    public Optional<ChiefWorkItem> workFor(String chiefId, String cardKey) {
        return outbox.getOrDefault(chiefId, List.of()).stream()
                .filter(w -> cardKey.equals(w.cardKey()))
                .findFirst();
    }

    private ChiefRecord toView(StoredChief rec, Instant now) {
        long age = Duration.between(rec.lastHeartbeat(), now).getSeconds();
        boolean healthy = "live".equals(rec.status()) && age <= ttlSeconds;
        ChiefEffectiveStatus eff = "deregistered".equals(rec.status())
                ? ChiefEffectiveStatus.DEREGISTERED
                : (healthy ? ChiefEffectiveStatus.LIVE : ChiefEffectiveStatus.STALE);
        return new ChiefRecord(
                rec.chiefId(), rec.family(), rec.taskQueue(), rec.capabilities(), rec.kaneoUser(),
                rec.identityRef(), rec.status(), eff, healthy, age, rec.lastHeartbeat(),
                rec.registeredAt(), rec.registrations());
    }
}
