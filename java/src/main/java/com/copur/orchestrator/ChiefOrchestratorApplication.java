package com.copur.orchestrator;

import com.copur.orchestrator.config.OrchestratorProperties;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.context.annotation.Bean;

import java.time.Clock;

@SpringBootApplication
@EnableConfigurationProperties(OrchestratorProperties.class)
public class ChiefOrchestratorApplication {

    public static void main(String[] args) {
        SpringApplication.run(ChiefOrchestratorApplication.class, args);
    }

    @Bean
    public Clock orchestratorClock() {
        return Clock.systemUTC();
    }
}
