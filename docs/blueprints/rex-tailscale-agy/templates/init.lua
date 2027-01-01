-- ORCH-79 Rex configuration template (docs-only blueprint; DO NOT install without owner D1-D5 approval).
-- Binds strictly to loopback (127.0.0.1) and the private tailscale0 interface; public/WAN binds are forbidden.

local rex_config = {
  network = {
    bind_loopback = "127.0.0.1:7297",
    bind_interface = "tailscale0",
    open_wan_firewall_ports = false,
    require_tailscale_owner_acl = true,
  },
  retention = {
    max_finished_tabs_per_session = 8,
    drop_to_interactive_shell_on_exit = true,
  },
  sessions = {
    "chief-plt",
    "chief-den",
    "chief-con",
    "chief-opf",
    "chief-msf",
    "chief-lend",
    "chief-cbdc",
  },
  status_badges = {
    working = "[WORKING]",
    blocked = "[BLOCKED - OWNER INPUT]",
    done    = "[DONE - IN REVIEW]",
  },
  env_policy = {
    passthrough_prefixes = { "SSH_CONNECTION", "CHIEF_FAMILY", "CHIEF_CARD_KEY", "CHIEF_WORKFLOW_ID" },
    strip_patterns = { "TOKEN", "SECRET", "PASSWORD", "API_KEY", "PRIVATE_KEY" },
  },
}

return rex_config
