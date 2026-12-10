package com.copur.orchestrator.chiefs;

public class ProtectedArtifactException extends RuntimeException {
    public ProtectedArtifactException(String message) {
        super(message);
    }
}
