"""Gherkin lint with the real Cucumber parser."""
from orchestrator.intake import gherkin_lint as G


def test_valid_feature_with_rule_and_outline():
    t = ("@api\nFeature: F\n  Background:\n    Given a user\n  Rule: R\n    Scenario: s1\n      When x\n      Then y\n"
         "  Scenario Outline: s2\n    Given <n> items\n    Then <n> rows\n    Examples:\n      | n |\n      | 2 |\n")
    r = G.lint(t)
    assert r == {"ok": True, "scenarios": 2, "names": ["s1", "s2"], "errors": []}


def test_and_but_inherit_the_previous_keyword_type():
    assert G.lint("Feature: F\n  Scenario: s\n    Given a\n    When b\n    Then c\n    And d\n    But e\n")["ok"]
    assert not G.lint("Feature: F\n  Scenario: s\n    Given a\n    And b\n")["ok"]


def test_rejections():
    assert G.lint("")["errors"] == ["acceptance is empty: a Gherkin feature is required"]
    assert G.lint(None)["ok"] is False
    assert G.lint("# only a comment\n")["errors"] == ["no Feature: found"]
    assert G.lint("Feature: F\n")["errors"] == ["feature has no Scenario"]
    assert any("tagged" in e for e in G.lint("@wip\nFeature: F\n  Scenario: s\n    Given a\n    Then b\n")["errors"])
    assert any("no Given or When" in e for e in G.lint("Feature: F\n  Scenario: s\n    Then b\n")["errors"])
    assert any("no Examples rows" in e for e in G.lint("Feature: F\n  Scenario Outline: s\n    Given <a>\n    Then b\n    Examples:\n      | a |\n")["errors"])


def test_parse_errors_are_reported_not_raised():
    r = G.lint("just prose, not Gherkin")
    assert r["ok"] is False and r["errors"][0].startswith("gherkin parse error")
