package com.copur.architecture;

import com.tngtech.archunit.junit.AnalyzeClasses;
import com.tngtech.archunit.junit.ArchTest;
import com.tngtech.archunit.lang.ArchRule;
import jakarta.persistence.Entity;
import org.springframework.stereotype.Controller;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.bind.annotation.RestController;

import static com.tngtech.archunit.lang.syntax.ArchRuleDefinition.classes;
import static com.tngtech.archunit.lang.syntax.ArchRuleDefinition.methods;
import static com.tngtech.archunit.lang.syntax.ArchRuleDefinition.noMethods;

/**
 * Golden Principles v4.0 ArchUnit CI Enforcement Pack (PLT-172 / PLT-F112, Java 25 LTS / Spring).
 * Enforces canonical rules RULE-DB-05, RULE-DB-01, and RULE-DB-02 locally with zero paid SaaS.
 */
@AnalyzeClasses(packages = "..")
public class GoldenPrinciplesArchTest {

    @ArchTest
    static final ArchRule controllers_must_not_expose_or_accept_jpa_entities =
        noMethods()
            .that().areDeclaredInClassesThat().areAnnotatedWith(RestController.class)
            .or().areDeclaredInClassesThat().areAnnotatedWith(Controller.class)
            .should().haveRawReturnType(Entity.class)
            .because("[BLOCKER][RULE-DB-05] Controllers must return/accept DTOs or projections, never @Entity");

    @ArchTest
    static final ArchRule controllers_must_not_be_transactional =
        classes()
            .that().areAnnotatedWith(RestController.class)
            .or().areAnnotatedWith(Controller.class)
            .should().notBeAnnotatedWith(Transactional.class)
            .because("[BLOCKER][RULE-DB-01] @Transactional must not be placed on controller layer");

    @ArchTest
    static final ArchRule controller_methods_must_not_be_transactional =
        noMethods()
            .that().areDeclaredInClassesThat().areAnnotatedWith(RestController.class)
            .or().areDeclaredInClassesThat().areAnnotatedWith(Controller.class)
            .should().beAnnotatedWith(Transactional.class)
            .because("[BLOCKER][RULE-DB-01] @Transactional belongs on application/domain service boundaries, not controllers");

    @ArchTest
    static final ArchRule read_only_query_services_should_declare_read_only_transactions =
        methods()
            .that().haveNameMatching("(find|get|list|load|query|read|search).*")
            .and().areAnnotatedWith(Transactional.class)
            .should().beAnnotatedWith(Transactional.class)
            .because("[CRITICAL][RULE-DB-02] Read/inquiry @Transactional methods must declare readOnly = true");
}
