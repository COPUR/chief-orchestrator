package com.copur.orchestrator.hermes;

import java.util.List;
import java.util.Locale;

public final class GherkinValidator {

    private static final List<String> SKIP_TAGS = List.of("@skip", "@ignore", "@wip", "@pending", "@disabled");

    private GherkinValidator() {}

    public static void validate(String acceptance) {
        if (acceptance == null || acceptance.isBlank()) {
            throw new HermesDomainException("acceptance must be a non-empty Gherkin feature");
        }
        String lower = acceptance.toLowerCase(Locale.ROOT);
        for (String tag : SKIP_TAGS) {
            if (lower.contains(tag)) {
                throw new HermesDomainException("acceptance contains forbidden skip tag: " + tag);
            }
        }
        boolean hasFeature = false;
        boolean hasScenario = false;
        boolean hasContextOrAction = false;
        boolean hasThen = false;
        for (String raw : acceptance.lines().toList()) {
            String t = raw.trim().toLowerCase(Locale.ROOT);
            if (t.startsWith("feature:")) {
                hasFeature = true;
            } else if (t.startsWith("scenario:") || t.startsWith("scenario outline:")) {
                hasScenario = true;
            } else if (t.startsWith("given ") || t.startsWith("when ")) {
                hasContextOrAction = true;
            } else if (t.startsWith("then ")) {
                hasThen = true;
            }
        }
        if (!hasFeature || !hasScenario || !hasContextOrAction || !hasThen) {
            throw new HermesDomainException("acceptance must be a valid Gherkin Feature with Scenario and Given/When/Then steps");
        }
    }
}
