@intake @mcp
Feature: Agents submit work through the MCP server
  The MCP server listens on loopback only; every agent has its own hashed token and roles, every tool is default deny.

  Scenario: An agent with intake.submit submits a complete item that is handed off
    Given the intake worker runs on the acceptance Temporal
    And an MCP agent "builder" holding roles "intake.submit,intake.read"
    When "builder" calls "submit_work_item" for a complete item "REQ-9"
    Then the MCP work item "builder-REQ-9" reaches "handed_off"
    And "builder" sees status "handed_off" through "get_work_item_status"

  Scenario: Agents without the role or without a token are refused
    Given the intake worker runs on the acceptance Temporal
    And an MCP agent "reader" holding roles "intake.read"
    When "reader" calls "submit_work_item" for a complete item "REQ-10"
    Then the MCP call is refused with JSON-RPC error -32003
    When an agent without a token calls "list_work_items"
    Then the MCP call is refused with HTTP 401
