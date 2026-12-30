@security @chiefs @fs-isac-5
Feature: Live inventory of AI providers and models
  Scenario: the inventory shows the AI provider and model of every agent and chief
    Given agents and chiefs call one or more AI providers and models
    When the AI inventory is generated
    Then every registered agent and chief is listed with its AI provider(s), model(s) and model version(s)
    And a provider or model change is reflected in the inventory without a manual edit
    And the KPI agents_with_ai_provider_and_model_listed_pct is at least 100
