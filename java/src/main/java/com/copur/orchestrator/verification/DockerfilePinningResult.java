package com.copur.orchestrator.verification;

import java.util.List;

public record DockerfilePinningResult(boolean ok, List<String> images, List<String> violations) {}
