@PLT-170 @UC-PLT-66 @PLT-FS-17 @PLT-F106
Feature: Idempotent Mirror Bootstrap on Lima VM
  As the platform orchestrator
  I want missing git mirrors auto-bootstrapped atomically using the VM GitHub App credential helper
  So that PR gates never fail on missing mirrors after VM migration while existing mirrors are never clobbered.

  Scenario: Default vm_github.credential_helper is loaded from single config loader
    When orchestrator config is loaded
    Then vm_github.credential_helper defaults to "/opt/agent-host/bin/git-credential-ghapp"

  Scenario: Skip existing valid git mirror without overwriting or re-cloning
    Given a valid bare git mirror already exists at the target path
    When ensure_mirror runs for that repo
    Then the existing mirror is kept untouched and no clone is executed

  Scenario: Ignore AppleDouble resource-fork files in var/mirrors
    Given an AppleDouble file "._den" exists in var/mirrors
    When ensure_mirror runs for COPUR/daily-ev-news-agent
    Then "._den" is ignored and the mirror is cloned cleanly to var/mirrors/den

  Scenario: Atomically bare-clone missing mirror using credential helper without pruning refs/pr/*
    Given no mirror exists for a configured repo
    When ensure_mirror runs with a valid credential helper
    Then it clones into a temporary sibling directory with -c credential.https://github.com.helper=<helper> and atomically renames it into place

  Scenario: Fail closed with sanitized error on clone failure and clean up temp dir
    Given git clone fails with a token-bearing stderr message
    When ensure_mirror runs
    Then a sanitized RuntimeError naming repo and path is raised with secrets masked
    And no temporary sibling directory is left behind

  Scenario: Fail closed on unavailable credential helper or unconfigured repo
    Given a missing credential helper path or an unconfigured repo
    When ensure_mirror runs
    Then it fails closed with a clear error

  Scenario: Fail closed on non-git collision at target path without clobbering
    Given a non-git file or directory exists at the mirror target path
    When ensure_mirror runs
    Then it fails closed without deleting or overwriting the existing path

  Scenario: Runtime _mirror preserves local offline mode and auto-bootstraps missing mirror
    Given snap.local is true or false
    When activities._mirror runs
    Then local mode skips remote clone/fetch and non-local mode auto-bootstraps a missing mirror before fetching PR refs

  Scenario: VM setup script provides idempotent mirrors subcommand wired into install
    When deploy/vm/setup-chief-workers.sh is inspected
    Then it defines a mirrors subcommand wired into install that skips existing mirrors, ignores ._*, and uses git-credential-ghapp
