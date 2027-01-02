package com.copur.architecture;

import com.tngtech.archunit.core.domain.JavaClass;
import com.tngtech.archunit.core.domain.JavaMethod;
import com.tngtech.archunit.core.domain.JavaMethodCall;
import com.tngtech.archunit.junit.AnalyzeClasses;
import com.tngtech.archunit.junit.ArchTest;
import com.tngtech.archunit.lang.ArchCondition;
import com.tngtech.archunit.lang.ArchRule;
import com.tngtech.archunit.lang.ConditionEvents;
import com.tngtech.archunit.lang.SimpleConditionEvent;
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
        methods()
            .that().areDeclaredInClassesThat().areAnnotatedWith(RestController.class)
            .or().areDeclaredInClassesThat().areAnnotatedWith(Controller.class)
            .should(new ArchCondition<>("neither return nor accept @Entity types") {
                @Override
                public void check(JavaMethod method, ConditionEvents events) {
                    if (method.getRawReturnType().isAnnotatedWith(Entity.class)) {
                        events.add(SimpleConditionEvent.violated(
                            method,
                            "[BLOCKER][RULE-DB-05] " + method.getFullName() + " returns @Entity " + method.getRawReturnType().getName()
                        ));
                    }
                    for (JavaClass paramType : method.getRawParameterTypes()) {
                        if (paramType.isAnnotatedWith(Entity.class)) {
                            events.add(SimpleConditionEvent.violated(
                                method,
                                "[BLOCKER][RULE-DB-05] " + method.getFullName() + " accepts @Entity parameter " + paramType.getName()
                            ));
                        }
                    }
                }
            })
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
    static final ArchRule transactional_methods_must_not_self_invoke =
        methods()
            .should(new ArchCondition<>("not self-invoke another @Transactional method in the same class") {
                @Override
                public void check(JavaMethod method, ConditionEvents events) {
                    for (JavaMethodCall call : method.getMethodCallsFromSelf()) {
                        if (!call.getTargetOwner().equals(method.getOwner())) {
                            continue;
                        }
                        boolean targetTx = call.getTarget().resolveMember()
                            .map(m -> m.isAnnotatedWith(Transactional.class))
                            .orElse(false);
                        if (targetTx) {
                            events.add(SimpleConditionEvent.violated(
                                method,
                                "[BLOCKER][RULE-DB-01] " + method.getFullName() + " self-invokes @Transactional " + call.getTarget().getFullName()
                            ));
                        }
                    }
                }
            })
            .because("[BLOCKER][RULE-DB-01] Same-class @Transactional self-invocation bypasses the Spring AOP proxy");

    @ArchTest
    static final ArchRule read_only_query_services_must_declare_read_only_transactions =
        methods()
            .that().haveNameMatching("(find|get|list|load|query|read|search).*")
            .and().areAnnotatedWith(Transactional.class)
            .should(new ArchCondition<>("declare @Transactional(readOnly = true)") {
                @Override
                public void check(JavaMethod method, ConditionEvents events) {
                    Transactional tx = method.getAnnotationOfType(Transactional.class);
                    if (tx != null && !tx.readOnly()) {
                        events.add(SimpleConditionEvent.violated(
                            method,
                            "[CRITICAL][RULE-DB-02] " + method.getFullName() + " must declare @Transactional(readOnly = true)"
                        ));
                    }
                }
            })
            .because("[CRITICAL][RULE-DB-02] Read/inquiry @Transactional methods must declare readOnly = true");
}
