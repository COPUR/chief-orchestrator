package com.copur.orchestrator.api;

import com.copur.orchestrator.chiefs.ProtectedArtifactException;
import com.copur.orchestrator.hermes.HermesDomainException;
import com.copur.orchestrator.shared.SecretMasker;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.RestControllerAdvice;

import java.util.Map;

@RestControllerAdvice
public class ApiExceptionHandler {

    @ExceptionHandler({HermesDomainException.class, IllegalArgumentException.class})
    public ResponseEntity<Map<String, String>> badDomainInput(RuntimeException ex) {
        String msg = SecretMasker.mask(ex.getMessage());
        int code = msg.startsWith("unknown workId") ? 404 : 422;
        return ResponseEntity.status(code).body(Map.of("error", msg));
    }

    @ExceptionHandler(ProtectedArtifactException.class)
    public ResponseEntity<Map<String, String>> forbiddenArtifact(ProtectedArtifactException ex) {
        return ResponseEntity.status(HttpStatus.FORBIDDEN).body(Map.of("error", SecretMasker.mask(ex.getMessage())));
    }

    @ExceptionHandler(IllegalStateException.class)
    public ResponseEntity<Map<String, String>> conflict(IllegalStateException ex) {
        return ResponseEntity.status(HttpStatus.CONFLICT).body(Map.of("error", SecretMasker.mask(ex.getMessage())));
    }
}
