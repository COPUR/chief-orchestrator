package com.copur.orchestrator.shared;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;

public final class HashChainAuditLog {

    private static final String GENESIS = "0".repeat(64);

    private HashChainAuditLog() {}

    public static synchronized void append(Path path, Map<String, String> fields) {
        try {
            if (path.getParent() != null) {
                Files.createDirectories(path.getParent());
            }
            String prev = lastHash(path);
            TreeMap<String, String> canonical = new TreeMap<>();
            for (Map.Entry<String, String> e : fields.entrySet()) {
                if (!"hash".equals(e.getKey()) && e.getValue() != null) {
                    canonical.put(e.getKey(), SecretMasker.mask(e.getValue()));
                }
            }
            canonical.put("prev_hash", prev);
            String payload = encodeCanonical(canonical);
            String hash = sha256(prev + payload);
            Map<String, String> record = new LinkedHashMap<>(canonical);
            record.put("hash", hash);
            Files.writeString(path, encodeCanonical(record) + "\n", StandardCharsets.UTF_8,
                    StandardOpenOption.CREATE, StandardOpenOption.APPEND);
        } catch (IOException e) {
            throw new IllegalStateException("Failed to append audit record", e);
        }
    }

    public static boolean verifyChain(Path path) {
        if (!Files.exists(path)) {
            return true;
        }
        try {
            List<String> lines = Files.readAllLines(path, StandardCharsets.UTF_8);
            String prev = GENESIS;
            for (String line : lines) {
                if (line.isBlank()) {
                    continue;
                }
                Map<String, String> rec = decodeFlatJson(line);
                if (!prev.equals(rec.get("prev_hash"))) {
                    return false;
                }
                TreeMap<String, String> body = new TreeMap<>(rec);
                String actualHash = body.remove("hash");
                String expectedHash = sha256(prev + encodeCanonical(body));
                if (!expectedHash.equals(actualHash)) {
                    return false;
                }
                prev = actualHash;
            }
            return true;
        } catch (IOException e) {
            return false;
        }
    }

    private static String lastHash(Path path) throws IOException {
        if (!Files.exists(path)) {
            return GENESIS;
        }
        String last = "";
        for (String line : Files.readAllLines(path, StandardCharsets.UTF_8)) {
            if (!line.isBlank()) {
                last = line;
            }
        }
        if (last.isEmpty()) {
            return GENESIS;
        }
        return decodeFlatJson(last).getOrDefault("hash", GENESIS);
    }

    public static String sha256(String input) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(input.getBytes(StandardCharsets.UTF_8));
            return HexFormat.of().formatHex(digest);
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    private static String encodeCanonical(Map<String, String> map) {
        StringBuilder sb = new StringBuilder("{");
        boolean first = true;
        for (Map.Entry<String, String> e : map.entrySet()) {
            if (!first) {
                sb.append(',');
            }
            first = false;
            sb.append('"').append(escape(e.getKey())).append("\":\"").append(escape(e.getValue())).append('"');
        }
        return sb.append('}').toString();
    }

    private static String escape(String s) {
        return s.replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", "\\n").replace("\r", "\\r");
    }

    private static Map<String, String> decodeFlatJson(String json) {
        Map<String, String> out = new LinkedHashMap<>();
        String trimmed = json.trim();
        if (!trimmed.startsWith("{") || !trimmed.endsWith("}")) {
            return out;
        }
        int i = 1;
        while (i < trimmed.length() - 1) {
            while (i < trimmed.length() - 1 && (trimmed.charAt(i) == ',' || Character.isWhitespace(trimmed.charAt(i)))) {
                i++;
            }
            if (i >= trimmed.length() - 1 || trimmed.charAt(i) != '"') {
                break;
            }
            int[] next = new int[1];
            String key = readString(trimmed, i, next);
            i = next[0];
            while (i < trimmed.length() && trimmed.charAt(i) != ':') {
                i++;
            }
            i++;
            while (i < trimmed.length() && Character.isWhitespace(trimmed.charAt(i))) {
                i++;
            }
            String val = readString(trimmed, i, next);
            i = next[0];
            out.put(key, val);
        }
        return out;
    }

    private static String readString(String s, int start, int[] nextPos) {
        StringBuilder sb = new StringBuilder();
        int i = start + 1;
        while (i < s.length()) {
            char c = s.charAt(i++);
            if (c == '\\' && i < s.length()) {
                char esc = s.charAt(i++);
                switch (esc) {
                    case 'n' -> sb.append('\n');
                    case 'r' -> sb.append('\r');
                    default -> sb.append(esc);
                }
            } else if (c == '"') {
                break;
            } else {
                sb.append(c);
            }
        }
        nextPos[0] = i;
        return sb.toString();
    }
}
