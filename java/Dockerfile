# Chief Orchestrator Java 26 + Spring Boot 4.1.2 runtime image.
# Base image pinned by SHA-256 digest (Alpine 3.24 + eclipse-temurin jdk-26.0.2.1+1), non-root uid 10001, no secrets baked in.
FROM eclipse-temurin@sha256:158186ab168dc35e5a8e799f6195eef61d57a86a73348fc3a1188317fc40f01c
RUN apk upgrade --no-cache && addgroup -g 10001 -S chief && adduser -u 10001 -S -G chief -h /app -D chief
WORKDIR /app
COPY build/libs/chief-orchestrator-1.0.0.jar /app/app.jar
COPY Dockerfile /app/Dockerfile
RUN mkdir -p /app/var && chown -R chief:chief /app
ENV SERVER_ADDRESS=0.0.0.0 \
    SERVER_PORT=8780 \
    ORCHESTRATOR_HERMES_STORE_DIR=/app/var/hermes \
    ORCHESTRATOR_CHIEFS_STORE_DIR=/app/var/chiefs \
    ORCHESTRATOR_VERIFICATION_HANDOFF_DIR=/app/var/handoffs \
    ORCHESTRATOR_VERIFICATION_DOCKERFILE_PATH=/app/Dockerfile
USER 10001:10001
EXPOSE 8780
HEALTHCHECK NONE
ENTRYPOINT ["java", "-XX:+UseContainerSupport", "-XX:MaxRAMPercentage=75.0", "-jar", "/app/app.jar"]
