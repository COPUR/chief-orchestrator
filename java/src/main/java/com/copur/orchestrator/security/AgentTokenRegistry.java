package com.copur.orchestrator.security;

import com.copur.orchestrator.config.OrchestratorProperties;
import org.springframework.stereotype.Component;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

@Component
public class AgentTokenRegistry {

    public static final Set<String> ALLOWED_ROLES = Set.of("INTAKE_READ", "INTAKE_SUBMIT", "INTAKE_ADMIN");
    private static final Pattern ENTRY_RE = Pattern.compile(
            "\"([A-Za-z0-9_.-]+)\"\\s*:\\s*\\{\\s*\"sha256\"\\s*:\\s*\"([0-9a-f]{64})\"\\s*,\\s*\"roles\"\\s*:\\s*\\[([^\\]]*)\\]\\s*}");
    private static final Pattern ROLE_RE = Pattern.compile("\"([A-Z0-9_]+)\"");

    public record AgentIdentity(String username, List<String> roles) {}

    private record Entry(byte[] sha256Bytes, List<String> roles) {}

    private final Map<String, Entry> agents;

    public AgentTokenRegistry(OrchestratorProperties props) {
        this.agents = parseRegistry(props.getSecurity().getTokenRegistryJson());
    }

    public Optional<AgentIdentity> authenticate(String token) {
        if (token == null || token.isBlank()) {
            return Optional.empty();
        }
        byte[] presented = sha256Bytes(token);
        AgentIdentity matched = null;
        for (Map.Entry<String, Entry> e : agents.entrySet()) {
            if (MessageDigest.isEqual(presented, e.getValue().sha256Bytes())) {
                matched = new AgentIdentity("agent:" + e.getKey(), e.getValue().roles());
            }
        }
        return Optional.ofNullable(matched);
    }

    public static String sha256(String raw) {
        return HexFormat.of().formatHex(sha256Bytes(raw));
    }

    private static byte[] sha256Bytes(String raw) {
        try {
            return MessageDigest.getInstance("SHA-256").digest(raw.getBytes(StandardCharsets.UTF_8));
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    private static Map<String, Entry> parseRegistry(String json) {
        Map<String, Entry> map = new LinkedHashMap<>();
        if (json == null || json.isBlank()) {
            return map;
        }
        Matcher m = ENTRY_RE.matcher(json);
        while (m.find()) {
            String name = m.group(1);
            byte[] hashBytes = HexFormat.of().parseHex(m.group(2));
            List<String> roles = new ArrayList<>();
            Matcher rm = ROLE_RE.matcher(m.group(3));
            while (rm.find()) {
                String r = rm.group(1);
                if (ALLOWED_ROLES.contains(r)) {
                    roles.add(r);
                }
            }
            map.put(name, new Entry(hashBytes, List.copyOf(roles)));
        }
        return map;
    }
}
