@PLT-219 @UC-PLT-103 @PLT-FS-54 @PLT-F148 @mvp-1 @regression @kaneo-backlog
Feature: Credential-free agent sandboxes and trusted pre-push validation
  As the platform engineering lead
  I want coding agent sandboxes stripped of all GitHub credentials and validated at startup while a separate trusted Temporal publish activity checks candidate commits for secrets, scope, test integrity, and Gate B workflow authorization before pushing fast-forward with a short-lived single-use GitHub App installation token
  So that faulty scripts or prompt injections cannot leak long-lived tokens, push unverified commits, weaken tests, or alter CI gates

  Scenario: Clean sandbox commits pass validation and push with a short-lived token
    Given card "PLT-320" finishes inside a sandbox containing zero GitHub credentials
    And its commits pass secret scan, scope, test integrity, and Gate B checks
    When the trusted publish activity mints a short-lived GitHub App installation token
    Then the card branch pushes fast-forward and the token is discarded unlogged

  Scenario: Sandbox startup aborts if any GitHub credential enters the environment
    Given a misconfigured runtime passes a repository token into the agent environment
    When the sandbox preflight check runs for card "PLT-321"
    Then startup aborts before agent execution with a masked configuration error

  Scenario: Commit introducing a secret or weakened test is blocked before push
    Given card "PLT-322" produces commits containing a secret token or weakened test
    When the trusted publish activity validates the candidate commits
    Then zero commits push and 1 masked rejection summary posts on card "PLT-322"

  Scenario: Unapproved CI workflow change without Gate B is blocked
    Given card "PLT-323" carries no Gate B authorization record
    When the sandbox commits modify a CI workflow definition
    Then the trusted publish activity blocks push and reports a Gate B violation on card "PLT-323"
