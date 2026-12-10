package com.copur.orchestrator.config;

import org.junit.jupiter.api.Test;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.stream.Stream;

import static org.junit.jupiter.api.Assertions.assertTrue;

class SingleConfigLoaderArchTest {

    @Test
    void noProductionClassReadsSystemGetenvDirectly() throws Exception {
        Path mainSrc = Path.of("src/main/java").toAbsolutePath();
        assertTrue(Files.isDirectory(mainSrc), "expected java/src/main/java");
        List<String> offenders;
        try (Stream<Path> s = Files.walk(mainSrc)) {
            offenders = s.filter(p -> p.toString().endsWith(".java"))
                    .filter(p -> {
                        try {
                            String txt = Files.readString(p);
                            return txt.contains("System.getenv") || txt.contains("System.getProperty");
                        } catch (Exception e) {
                            throw new RuntimeException(e);
                        }
                    })
                    .map(p -> mainSrc.relativize(p).toString())
                    .toList();
        }
        assertTrue(offenders.isEmpty(), "Direct env reads outside Spring config loader: " + offenders);
    }
}
