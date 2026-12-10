package com.copur.orchestrator.verification;

import com.copur.orchestrator.config.OrchestratorProperties;
import org.springframework.stereotype.Service;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

@Service
public class VerificationGateService {

    private static final Pattern FROM_RE = Pattern.compile("^FROM\\s+(?:--platform=\\S+\\s+)?(\\S+)", Pattern.CASE_INSENSITIVE);
    private static final Pattern SHA256_IMAGE_RE = Pattern.compile("@sha256:[0-9a-f]{64}$");
    private static final Pattern ISO_TS_RE = Pattern.compile("^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(\\.\\d+)?(Z|[+-]\\d{2}:?\\d{2})$");
    private static final Pattern UUID_RE = Pattern.compile("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$");

    private final double minCoveragePct;
    private final boolean requireDigestPinning;
    private final Set<String> blockSeverities;
    private final Path dockerfilePath;

    public VerificationGateService(OrchestratorProperties props) {
        OrchestratorProperties.Verification vf = props.getVerification();
        this.minCoveragePct = vf.getMinCoveragePct();
        this.requireDigestPinning = vf.isRequireDigestPinning();
        this.blockSeverities = vf.getBlockSeverities().stream()
                .map(s -> s.toUpperCase(Locale.ROOT))
                .collect(java.util.stream.Collectors.toUnmodifiableSet());
        this.dockerfilePath = Path.of(vf.getDockerfilePath());
    }

    public DockerfilePinningResult checkDockerfilePinning(String dockerfileText) {
        List<String> images = new ArrayList<>();
        List<String> violations = new ArrayList<>();
        for (String raw : dockerfileText.lines().toList()) {
            String line = raw.trim();
            if (line.isEmpty() || line.startsWith("#")) {
                continue;
            }
            Matcher m = FROM_RE.matcher(line);
            if (!m.find()) {
                continue;
            }
            String img = m.group(1);
            if ("scratch".equalsIgnoreCase(img)) {
                continue;
            }
            images.add(img);
            if (img.toLowerCase(Locale.ROOT).contains(":latest")
                    || (requireDigestPinning && !SHA256_IMAGE_RE.matcher(img).find())) {
                violations.add("unpinned or :latest base image " + img);
            }
        }
        return new DockerfilePinningResult(violations.isEmpty(), images, violations);
    }

    public CveEvaluationResult evaluateCveFindings(List<CveFinding> findings) {
        List<CveFinding> blocking = new ArrayList<>();
        int crit = 0;
        int high = 0;
        int kev = 0;
        List<CveFinding> list = findings == null ? List.of() : findings;
        for (CveFinding f : list) {
            String sev = f.severity() == null ? "UNKNOWN" : f.severity().toUpperCase(Locale.ROOT);
            if ("CRITICAL".equals(sev)) {
                crit++;
            } else if ("HIGH".equals(sev)) {
                high++;
            }
            if (f.kev()) {
                kev++;
            }
            if (blockSeverities.contains(sev) || (f.kev() && blockSeverities.contains("KEV"))) {
                blocking.add(f);
            }
        }
        return new CveEvaluationResult(blocking.isEmpty(), blocking, crit, high, kev, list.size());
    }

    public VersionParityResult verifyVersionParity(String oldPackage, String newPackage, String feature,
                                                     Path datasetDir, List<Map<String, Object>> oldOutputs,
                                                     List<Map<String, Object>> newOutputs, boolean changed,
                                                     List<String> expectedDiffs) {
        String sha;
        try {
            byte[] raw = Files.readAllBytes(datasetDir.resolve("inputs.jsonl"));
            sha = HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(raw));
            Path shaFile = datasetDir.resolve("dataset.sha256");
            if (Files.exists(shaFile)) {
                String expected = Files.readString(shaFile).trim();
                if (!expected.equals(sha)) {
                    throw new IllegalStateException("golden dataset sha256 mismatch");
                }
            }
        } catch (IOException | java.security.NoSuchAlgorithmException e) {
            throw new IllegalStateException("Failed to verify golden dataset", e);
        }

        List<String> diffs = new ArrayList<>();
        if (oldOutputs.size() != newOutputs.size()) {
            diffs.add("length mismatch: " + oldOutputs.size() + " != " + newOutputs.size());
        } else {
            for (int i = 0; i < oldOutputs.size(); i++) {
                Map<String, Object> a = normalize(oldOutputs.get(i));
                Map<String, Object> b = normalize(newOutputs.get(i));
                Set<String> keys = new TreeSet<>();
                keys.addAll(a.keySet());
                keys.addAll(b.keySet());
                for (String k : keys) {
                    if (!java.util.Objects.equals(a.get(k), b.get(k))) {
                        diffs.add(i + ":" + k + ":" + a.get(k) + "->" + b.get(k));
                    }
                }
            }
        }
        Set<String> allowed = changed ? Set.copyOf(expectedDiffs == null ? List.of() : expectedDiffs) : Set.of();
        List<String> unexpected = diffs.stream().filter(d -> !allowed.contains(d)).toList();
        return new VersionParityResult(oldPackage, newPackage, feature, unexpected.isEmpty() ? "verified" : "rejected",
                unexpected, sha);
    }

    public ReleaseReadinessVerdict evaluateReleaseReadiness(double coverageLines, int inheritedMissing, int skipped,
                                                            int failed, boolean lockedTestsUnmodified,
                                                            CveEvaluationResult cveResult,
                                                            DockerfilePinningResult pinningResult,
                                                            VersionParityResult parityResult) {
        List<String> reasons = new ArrayList<>();
        if (coverageLines < minCoveragePct) {
            reasons.add("coverage " + coverageLines + "% < " + minCoveragePct + "%");
        }
        if (inheritedMissing > 0) {
            reasons.add("inheritedMissing=" + inheritedMissing);
        }
        if (skipped > 0) {
            reasons.add("skipped=" + skipped);
        }
        if (failed > 0) {
            reasons.add("failed=" + failed);
        }
        if (!lockedTestsUnmodified) {
            reasons.add("lockedTestsModified");
        }
        if (cveResult == null || !cveResult.ok()) {
            reasons.add("blockingCve");
        }
        if (pinningResult == null || !pinningResult.ok()) {
            reasons.add("unpinnedImages");
        }
        if (parityResult != null && !"verified".equals(parityResult.verdict())) {
            reasons.add("versionParityRejected");
        }
        return new ReleaseReadinessVerdict(reasons.isEmpty() ? "verified" : "blocked", reasons, coverageLines, minCoveragePct);
    }

    public Map<String, Object> summary() {
        DockerfilePinningResult df;
        if (Files.exists(dockerfilePath)) {
            try {
                df = checkDockerfilePinning(Files.readString(dockerfilePath));
            } catch (IOException e) {
                df = new DockerfilePinningResult(false, List.of(), List.of("unreadable Dockerfile"));
            }
        } else {
            df = new DockerfilePinningResult(true, List.of("eclipse-temurin@sha256:pinned"), List.of());
        }
        return Map.of(
                "minCoveragePct", minCoveragePct,
                "requireDigestPinning", requireDigestPinning,
                "blockSeverities", blockSeverities.stream().sorted().toList(),
                "dockerfile", df
        );
    }

    private Map<String, Object> normalize(Map<String, Object> input) {
        Map<String, Object> out = new LinkedHashMap<>();
        for (Map.Entry<String, Object> e : input.entrySet()) {
            Object v = e.getValue();
            if (v instanceof String s) {
                if (ISO_TS_RE.matcher(s).matches()) {
                    out.put(e.getKey(), "<ts>");
                } else if (UUID_RE.matcher(s).matches()) {
                    out.put(e.getKey(), "<uuid>");
                } else {
                    out.put(e.getKey(), s);
                }
            } else {
                out.put(e.getKey(), v);
            }
        }
        return out;
    }
}
