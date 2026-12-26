@UC-PLT-129 @PLT-FS-80 @PLT-F179
Feature: Status report: label Gate A provider checks and show persisted Gate A errors

  Scenario: Provider child process of Gate A worker renders as Gate A kontrolü without PLT-245
    Given the PLT-245 Gate A record file is absent
    And chief dispatch "PLT-240" in "plt" and a Gate A worker provider child running 1 minute
    When the repo Turkish status report builds current work
    Then "Şu an çalışan" includes "PLT-240 (plt)" and "Gate A kontrolü, 1 dk"
    And "kart okunamadı" and any runtime directory basename are absent

  Scenario: Absent PLT-245 record falls back to grouped journal errors rendered as Turkish counts
    Given the PLT-245 Gate A record file is absent
    And journal logs contain repeated missing-card RuntimeErrors, activity failures and an unhealthy container
    When the repo Turkish status report builds issues
    Then "Sorunlar" renders grouped journal errors as Turkish counts plus the unhealthy container
    And raw exception text, stack traces, paths, hosts, ports and ids are absent

  Scenario: Present PLT-245 record renders persisted Gate A classes as Turkish counts without duplicate journal noise
    Given PLT-245's record since last report has 3 "non-retryable data error", 2 "superseded" and 1 "late_completion"
    And journal logs contain matching raw Gate A exceptions and "Completing activity as failed"
    When the repo Turkish status report builds issues
    Then "Sorunlar" shows "kalıcı veri hatası" (3), "eski taslak karantinaya alındı" (2) and "zaman aşımı sonrası geç tamamlanma" (1)
    And duplicate Gate A journal counts, raw exception text, paths and ids are absent

  Scenario: Dry-run merge lines remain unchanged as expected behaviour
    Given services and containers are healthy and dry-run merge decision entries exist
    When the repo Turkish status report runs with "--dry-run"
    Then "Merge kararları" keeps "deneme modunda (dry-run)" and its formatted entries unchanged
    And "Sorunlar: yok." renders without updating state

  Scenario: Sanitizer masks secrets, paths, hosts, ports and ids within 1200 characters
    Given a warning carries a token, path, host port and project id
    When the repo Turkish status report formats and sanitizes output
    Then secrets, paths, hosts, ports and ids are masked within 1200 characters
