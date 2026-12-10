package com.copur.orchestrator.chiefs;

import com.copur.orchestrator.config.OrchestratorProperties;
import com.copur.orchestrator.shared.HashChainAuditLog;
import com.copur.orchestrator.shared.SecretMasker;
import org.springframework.stereotype.Service;

import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.regex.Pattern;

@Service
public class AgentHandoffGuardService {

    private static final Pattern AGENT_ID_RE = Pattern.compile("^[a-z0-9][a-z0-9_.-]{0,63}$");

    private final Path auditPath;
    private final List<String> protectedPaths;
    private final Clock clock;
    private final Map<String, AgentHandoffRecord> handoffs = new ConcurrentHashMap<>();

    public AgentHandoffGuardService(OrchestratorProperties props, Clock clock) {
        OrchestratorProperties.Verification vf = props.getVerification();
        this.auditPath = Path.of(vf.getHandoffDir()).resolve("audit.jsonl");
        this.protectedPaths = vf.getProtectedPaths().stream()
                .map(s -> s.trim().toLowerCase(Locale.ROOT))
                .filter(s -> !s.isEmpty())
                .toList();
        this.clock = clock;
    }

    public boolean validateDeletionTarget(String targetPath) {
        if (targetPath == null || targetPath.isBlank()) {
            throw new ProtectedArtifactException("empty deletion target refused");
        }
        String norm = targetPath.replace('\\', '/').trim().toLowerCase(Locale.ROOT);
        List<String> parts = Arrays.asList(norm.split("/"));
        for (String prot : protectedPaths) {
            if (norm.equals(prot) || parts.contains(prot) || norm.endsWith("/" + prot)
                    || ("/" + norm + "/").contains("/" + prot + "/")) {
                throw new ProtectedArtifactException(
                        "refusing deletion of protected methodology/history artifact: " + targetPath);
            }
        }
        return true;
    }

    public AgentHandoffRecord retireAgent(String agentId, String summary, List<String> decisions,
                                            List<String> finished, List<String> remaining,
                                            List<String> preservedPaths, String by) {
        if (agentId == null || !AGENT_ID_RE.matcher(agentId.trim()).matches()) {
            throw new IllegalArgumentException("invalid agentId");
        }
        if (summary == null || summary.isBlank()) {
            throw new IllegalArgumentException("handoff summary is required");
        }
        if (decisions == null || decisions.isEmpty()) {
            throw new IllegalArgumentException("handoff decisions list must be non-empty");
        }
        Instant now = clock.instant();
        String aid = agentId.trim();
        String cleanSummary = SecretMasker.mask(summary.trim());
        List<String> cleanDecisions = decisions.stream().map(SecretMasker::mask).toList();
        List<String> cleanFinished = finished == null ? List.of() : finished.stream().map(SecretMasker::mask).toList();
        List<String> cleanRemaining = remaining == null ? List.of() : remaining.stream().map(SecretMasker::mask).toList();
        List<String> cleanPreserved = (preservedPaths == null || preservedPaths.isEmpty()) ? protectedPaths : preservedPaths;
        String cleanBy = SecretMasker.mask(by == null ? "orchestrator" : by);

        String sha = computeSha(aid, cleanSummary, cleanDecisions, cleanFinished, cleanRemaining, cleanPreserved, now, cleanBy);
        AgentHandoffRecord rec = new AgentHandoffRecord(
                aid, cleanSummary, cleanDecisions, cleanFinished, cleanRemaining, cleanPreserved, now, cleanBy, sha);
        handoffs.put(aid, rec);
        HashChainAuditLog.append(auditPath, Map.of(
                "event", "agent_retired", "by", cleanBy, "at", now.toString(), "agent_id", aid, "sha256", sha));
        return rec;
    }

    public boolean verifyHandoff(String agentId) {
        AgentHandoffRecord rec = handoffs.get(agentId);
        if (rec == null) {
            return false;
        }
        String expected = computeSha(rec.agentId(), rec.summary(), rec.decisions(), rec.finished(),
                rec.remaining(), rec.preservedPaths(), rec.retiredAt(), rec.retiredBy());
        return expected.equals(rec.sha256());
    }

    private String computeSha(String aid, String summary, List<String> decisions, List<String> finished,
                              List<String> remaining, List<String> preserved, Instant retiredAt, String by) {
        String canonical = String.join("|", aid, summary, String.join(",", decisions),
                String.join(",", finished), String.join(",", remaining), String.join(",", preserved),
                retiredAt.toString(), by);
        return HashChainAuditLog.sha256(canonical);
    }
}
