@UC-PLT-102 @PLT-FS-53 @PLT-F147 @mvp-1 @regression
Feature: Per-session sandbox isolation with default-deny egress allowlist

  Scenario: Session runs in an isolated sandbox and reaches an allowlisted model endpoint
    Given the model-provider code-context boundary is confirmed by owner in configuration
    And card "PLT-310" starts an isolated session with CPU, memory, and process limits
    When the session sends a prompt request to the allowlisted model provider adapter
    Then the request succeeds inside the sandbox and scratch state is destroyed on exit

  Scenario: Outbound connection to an unapproved endpoint is denied by default
    Given card "PLT-311" runs inside a sandbox with default-deny networking
    When a command attempts an outbound connection to an unlisted endpoint
    Then the connection is blocked and 1 masked egress-denied event is recorded

  Scenario: Session exceeding memory or process limits terminates cleanly
    Given card "PLT-312" runs in a sandbox with strict memory and process caps
    When a subprocess exceeds the configured resource limit
    Then the sandbox terminates cleanly while sibling sessions continue unaffected

  Scenario: Unconfirmed model-provider code-context boundary blocks session start
    Given a configured model provider adapter lacks owner boundary confirmation
    When card "PLT-313" requests a sandboxed session using that provider adapter
    Then startup fails closed before sending any code context externally
