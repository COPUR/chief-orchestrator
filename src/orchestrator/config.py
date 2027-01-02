"""The ONE configuration loader (the owner's standing rule): defaults, the YAML file, CHIEF_* env overrides and validation
all live here. Every other module reads configuration through `cfg()` / `load()` only."""
from __future__ import annotations
import copy, os, pathlib, re
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_FILE = ROOT / "config/orchestrator.yaml"


class ConfigError(ValueError):
    pass


DEFAULTS = {
    "temporal": {"target": "127.0.0.1:7233", "namespace": "agentops"},
    "paths": {"mac_guard": "~/grok-handover/tools/mac_guard.sh", "gui_lock": "~/grok-handover/locks/gui.lock",
              "pqc_probe": "~/grok-handover/security/pqc/pqc_probe.sh", "var_dir": "var"},
    "limiter": {"slots_max": 2, "slots_under_pressure": 1, "swap_pressure_mb": 12000, "stale_seconds": 900,
                "lock_dir": "var/locks/heavy", "wait_s": 3600, "poll_s": 15},
    "release": {"store": "pg", "pg_container": "agent-squads-postgres-1", "pg_db": "temporal", "pg_user": "temporal_orch",
                "schema": "chief_release", "file_dir": "var/events", "var_dir": "var/release", "backfill": {},
                "export_file": ".release/events.jsonl", "export_dir": "var/export"},
    "web": {"host": "127.0.0.1", "port": 8765, "session_ttl_s": 28800},
    "auth": {"mode": "local", "keychain_service": "chief.orch.web-users",
             "oidc": {"issuer": "", "client_id": "", "redirect_uri": "", "role_claim": "realm_access.roles",
                      "role_map": {"release-manager": "release-manager", "viewer": "viewer"}}},
    "xp": {"verified_package": 40, "rejected_package": -20, "green_inherited_test": 5, "green_inherited_cap": 50,
           "clean_rollback": 30, "merged_pr": 25, "green_ci": 10, "kaneo_closed": 15, "transcript": 5,
           "seed": {"as_of": None, "chiefs": {}}, "canvas_url": ""},
    "arena": {
        "live_only": True,
        "stale_running_after_s": 14400,
        "summaries_db": "~/.gemini/antigravity/conversation_summaries.db",
        "locks_dir": "~/grok-handover/locks",
        "watch_state_file": "~/kaneo-pm-work/agent-runner/watch-state.json",
        "github_limit": 20,
        "io_budget": {"max_reads": 6, "max_writes": 0, "max_network_calls": 32, "max_latency_ms": 5000},
    },
    "worker": {
        "queue": None,
        "connect": {"initial_s": 2, "factor": 2.0, "max_s": 60, "max_wait_s": 0},
        "log": {"file": None, "max_bytes": 10 * 1024 * 1024, "keep": 3, "check_s": 30},
    },
    "vm_github": {
        "token_helper": "/opt/agent-host/bin/gh-app-token.sh",
        "credential_helper": "/opt/agent-host/bin/git-credential-ghapp",
        "app_name": "linux-agent-host-pilot",
        "installation_id": "196848969",
    },
    "vm_dispatch": {
        "enabled": False,
        "script_path": "/opt/agent-host/bin/agy_dispatch.sh",
        "families": [
            "ORCH",
            "DEN",
            "PLT",
            "CON",
            "MSF",
            "OPF",
            "CBDC",
            "LEND",
            "SMD",
            "ELMS",
            "AGAP",
            "FBX",
            "XBF",
            "PLT-BA",
            "BDAT-BA",
        ],
        "timeout_s": 2700,
        "result_dir": "~/grok-handover/var/agy-results",
        "state_file": "var/vm_dispatch/idempotency.json",
        "hold_dir": "~/grok-handover/locks",
        "kaneo_secret_file": "/etc/agent-host/kaneo-orchestrator.env",
        "kaneo_base_url": "http://127.0.0.1:5173",
        "released_cards": [],
    },
    "canary": {"build_id": "unversioned", "fail": False},
    # Acceptance runs (Phase 0) get their own queue chief-acceptance-<pid>; the live queues are served by the launchd
    # workers (com.copur.chief-orch.*) and must never be used or disturbed by a test.
    "acceptance": {"queue_prefix": "chief-acceptance",
                   "live_queues": ["chief-den", "security-cve", "release", "chief-den-canary"],
                   "worker_start_wait_s": 5,
                   # The acceptance tests' OWN Temporal (compose.acceptance.yml): its own container, compose project, volume
                   # and loopback port. It may be restarted by A2; the live chief-orch-temporal must never be touched.
                   "live_containers": ["chief-orch-temporal", "chief-orch-temporal-ui", "chief-orch-temporal-schema",
                                       "chief-orch-temporal-setup-ns"],
                   "live_projects": ["chief-orch", "chief-orch-services"],
                   "temporal": {"host": "127.0.0.1", "port": 7243, "container": "chief-orch-acc-temporal",
                                "db_container": None, "project": "chief-orch-acc-temporal",
                                "compose_file": "compose.acceptance.yml", "startup_wait_s": 240,
                                "lock_file": "~/grok-handover/locks/acceptance-temporal.lock", "lock_wait_s": 3600}},
    "repos": [],
    # Multi-source intake (the owner, 9 Dec 2026 13:38 and 13:45): ports and adapters for inputs (sources) and outputs
    # (status write-back and report sinks). Every external adapter is OFF until the owner provides its credentials.
    "intake": {
        "queue": "intake", "dry_run": True, "store_dir": "var/intake",
        # Run the intake worker inside the worker process serving this queue (an approved launchd worker), instead of a
        # separate service. None = only the dedicated intake service runs it.
        "colocate_on": None,
        "handoff": {"mode": "record", "stall_seconds": 1800, "max_nudges": 3, "intention": "den-mvp2"},
        "http": {"host": "127.0.0.1", "port": 8770, "max_body": 262144, "in_container": False},
        "secrets": {"dir": "/run/secrets", "keychain": True, "env_prefix": "CHIEF_SECRET_"},
        "families": {},
        "http_client": {"max_retries": 4, "backoff_base_s": 1.0, "backoff_max_s": 60.0, "timeout_s": 30, "max_download_bytes": 65536},
        "plugins": {"entry_points": True, "modules": []},
        "poll": {"max_items": 50},
        "sources": {
            "kaneo": {"enabled": False, "adapter": "kaneo", "projects": [], "statuses": ["to-do"], "via": "sql",
                      "pg_container": "agent-squads-postgres-1", "poll_interval_s": 300},
            "jira": {"enabled": False, "adapter": "jira", "site": "", "auth": "api_token", "cloud_id": "",
                     "email_secret": "chief.orch.jira-email", "token_secret": "chief.orch.jira-api-token",
                     "webhook_secret": "chief.orch.jira-webhook-secret", "jql": "", "project_keys": [],
                     "acceptance_field": "", "kpi_field": "", "project_family": {}, "label_prefixes": ["chief:", "family:"],
                     "poll_interval_s": 300, "max_results": 50, "max_pages": 5},
            "figma": {"enabled": False, "adapter": "figma", "auth": "pat", "token_secret": "chief.orch.figma-token",
                      "webhook_passcode_secret": "chief.orch.figma-webhook-passcode", "team_id": "", "file_keys": [],
                      "file_family": {}, "family_default": "", "command_tag": "#chief", "ready_for_dev": True,
                      "file_depth": 2, "poll_interval_s": 300},
            "chat": {"enabled": True, "adapter": "chat"},
            "mcp": {"enabled": True, "adapter": "mcp"},
        },
        # Sinks: kind "status" mirrors a work item's status back to its origin; kind "report" delivers a Report.
        "sinks": {
            "kaneo-status": {"enabled": True, "adapter": "kaneo", "kind": "status", "source": "kaneo"},
            "jira-status": {"enabled": False, "adapter": "jira", "kind": "status", "source": "jira", "transitions": {}},
            "figma-status": {"enabled": False, "adapter": "figma", "kind": "status", "source": "figma"},
            "chat-status": {"enabled": True, "adapter": "store", "kind": "status", "source": "chat"},
            "mcp-status": {"enabled": True, "adapter": "store", "kind": "status", "source": "mcp"},
            "report-file": {"enabled": True, "adapter": "file", "kind": "report", "formats": ["md", "html"],
                            "audiences": ["engineering_daily", "po_weekly", "stakeholder_weekly"]},
            "report-json": {"enabled": True, "adapter": "json", "kind": "report",
                            "audiences": ["engineering_daily", "po_weekly", "stakeholder_weekly"]},
            "report-kaneo": {"enabled": False, "adapter": "kaneo", "kind": "report", "card_key": "", "audiences": ["po_weekly"]},
            "report-jira": {"enabled": False, "adapter": "jira", "kind": "report", "issue_key": "", "audiences": ["po_weekly"]},
            "report-figma": {"enabled": False, "adapter": "figma", "kind": "report", "file_key": "", "audiences": ["po_weekly"]},
            "report-email-draft": {"enabled": False, "adapter": "email-draft", "kind": "report", "to": [], "from_name": "",
                                   "audiences": ["stakeholder_weekly"]},
        },
        "chat": {"refiner": "template", "max_turns": 40, "session_ttl_s": 7200,
                 "ollama": {"enabled": False, "url": "http://127.0.0.1:11434", "model": "llama3.1:8b", "timeout_s": 60}},
        "mcp": {"token_registry_secret": "chief.orch.intake-mcp-tokens", "stdio_token_env": "CHIEF_INTAKE_MCP_TOKEN",
                "http_path": "/mcp", "protocol_version": "2025-06-18"},
    },
    "reports": {"dir": "var/reports", "kpi_file": "var/kpi.json", "sweep_file": "var/sweep.dryrun.jsonl",
                "junit_file": "var/junit.xml", "steward_audit": "var/steward/audit.jsonl", "journey_prefix": "tests.acceptance.test_intake_journeys",
                "windows_days": {"engineering_daily": 1, "po_weekly": 7, "stakeholder_weekly": 7},
                # RBAC by audience: an identity needs this role to build or deliver a report for the audience.
                "audience_roles": {"engineering_daily": "report.engineering", "po_weekly": "report.po",
                                   "stakeholder_weekly": "report.stakeholder"},
                # Roles of the local operator running `python -m orchestrator.intake.service report` on the host shell.
                "local_operator_roles": ["report.engineering", "report.po", "report.stakeholder"]},
    # Assign-only Kaneo client (the owner approved 9 Dec 2026 10:31): the orchestrator account may only set a card's
    # assignee to the owner the runner expects for the card's project. Operations allowlist + owner check are enforced
    # in src/orchestrator/kaneo_assign.py. No API key here: it is read at call time from the orchestrator MCP container.
    "kaneo": {
        "base_url": "http://127.0.0.1:5173",
        "container": "agent-squads-mcp-orchestrator-agent-1",
        "audit_file": "var/kaneo-assign/audit.jsonl",
        "allowed_operations": [
            {"method": "GET", "path": "/api/task/{taskId}"},
            {"method": "PUT", "path": "/api/task/assignee/{taskId}"},
        ],
        # Widened by the owner, 9 Dec 2026 15:31 (step C): list a configured project's cards, create cards, post comments and
        # move a card's status. Active only with writes_enabled (off by default); configured projects only; every call audited.
        "writes_enabled": False,
        "list_page_limit": 100,     # Kaneo caps a list at 50 by default and at 100 per page
        "list_max_pages": 50,
        "write_operations": [
            {"method": "GET", "path": "/api/task/tasks/{projectId}"},
            {"method": "POST", "path": "/api/task/{projectId}"},
            {"method": "POST", "path": "/api/comment/{taskId}"},
            {"method": "PUT", "path": "/api/task/status/{taskId}"},
        ],
        "done_status": "done",
        # Kaneo project id -> owner the headless runner expects (runner rejects a card whose assignee is not the agent).
        "expected_owners": {
            "sp4t2flqyxehy7sgv5xtxfq5": {"project": "CON", "user_id": "ZewDennGiK5beMB1YPtleNR3smBzdKSM", "agent": "consent-agent"},
            "vqlo5kfxx3hplrq3qg0jwous": {"project": "ELMS", "user_id": "BK0oh0bKnVOEVMMm7h4LB2mBLi5FXzrF", "agent": "elms-agent"},
            "jz60n9vjznpcmi3u0g63qngm": {"project": "PLT", "user_id": "Tq3D24XnERkORX6qhAVbgyasIDVzN4jq", "agent": "platform-agent"},
            "z0hc9rp9wi8l08j5nlhab18k": {"project": "OPF", "user_id": "H0rkmIlSdepK4GKcW4nTAqAxOcSVFhOh", "agent": "opf-agent"},
            "fdgk0wqrvruqk4e4dwetv1qp": {"project": "MSF", "user_id": "82rJFuduuzJL29jg0tJ1R4uR2PrXBQfK", "agent": "msf-agent"},
            "rnfye6azt9632o7r1ehm8157": {"project": "DEN", "user_id": "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw", "agent": "den-agent"},
            "u1opi2ouhqw9sotunoks4yvy": {"project": "ORCH", "user_id": "Tq3D24XnERkORX6qhAVbgyasIDVzN4jq", "agent": "orchestrator-agent"},
        },
    },
    # Chief registry + gateway (the owner, 9 Dec 2026 15:34): chiefs onboard themselves; dispatch only to registered, healthy
    # chiefs. A chief missing heartbeats for heartbeat_ttl_s is unhealthy: its card returns to the queue with an escalation.
    # Tokens: per-chief, SHA-256 hash only, in the vault secret named token_registry_secret.
    "chiefs": {
        "store_dir": "var/chiefs", "heartbeat_ttl_s": 900, "health_check_s": 120, "requeue_wait_s": 300,
        "token_registry_secret": "chief.orch.chief-tokens", "token_env": "CHIEF_GATEWAY_TOKEN",
        "token_secret_env": "CHIEF_GATEWAY_TOKEN_SECRET", "protocol_version": "2025-06-18",
        "ai_inventory": {
            "enabled": True,
            "default_limit": 100,
            "max_limit": 500,
            "io_budget": {"max_reads": 1, "max_audit_writes": 1, "max_latency_ms": 250},
        },
        "ai_inventory_volume": {
            "records": 10000,
            "seed": 42,
            "iterations": 12,
            "page_limit": 100,
            "max_p95_regression_pct": 10.0,
            "min_free_disk_gb": 5.0,
            "fault_delay_ms": 0,
            "baseline_file": "regression/ai-inventory-volume-baseline.json",
        },
    },
    "container_limits": {
        "max_always_on_runner_cpus": 4.0,
        "mcp_agent": {"mem_limit": "256m", "memswap_limit": "256m", "cpus": 0.25, "restart": "unless-stopped"},
        "ci_runners": {
            "runner-elms": {"mem_limit": "2g", "memswap_limit": "2g", "cpus": 1.2},
            "runner-den": {"mem_limit": "3g", "memswap_limit": "3g", "cpus": 1.0},
            "runner-orch": {"mem_limit": "2g", "memswap_limit": "2g", "cpus": 0.7},
            "runner-plt": {"mem_limit": "2g", "memswap_limit": "2g", "cpus": 0.55},
            "runner-msf": {"mem_limit": "2g", "memswap_limit": "2g", "cpus": 0.55},
        },
        "on_demand_proposal": {
            "runner-jeff": {"cpus": 0.5, "mem_limit": "2g"},
            "runner-den-mail": {"cpus": 0.5, "mem_limit": "1g"},
            "runner-den-media": {"cpus": 0.5, "mem_limit": "1g"},
            "runner-opf-v3": {"cpus": 0.5, "mem_limit": "1536m"},
        },
    },
    "gui_delivery": {
        "adapter": "container",
        "pilot_stage": 1,
        "allowed_apps": ["com.google.antigravity", "com.google.antigravity-ide"],
        "action_log": "var/gui-delivery/actions.jsonl",
        "receipts_file": "var/gui-delivery/receipts.jsonl",
        "containers_snapshot_dir": "var/gui-delivery/snapshots",
        "watch_state_file": "~/grok-handover/watch-state.json",
        "kaneo_url": "http://127.0.0.1:5173",
        "temporal_target": "127.0.0.1:7233",
        "darwin": {
            "host": "127.0.0.1",
            "port": 8089,
            "chiefax_path": "~/grok-handover/tools/chiefax",
            "llama_server_bin": "llama-server",
            "model_id": "Qwen3VL-8B-Instruct-Q4_K_M",
            "model_path": "~/grok-handover/models/gui-delivery/Qwen3VL-8B-Instruct-Q4_K_M.gguf",
            "model_sha256": "67d1659bfe71b89d50b45a4ad1a9e5b997e5bb16ce5da66a6a6167abd569e9e2",
            "mmproj_path": "~/grok-handover/models/gui-delivery/mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf",
            "mmproj_sha256": "c6ba85508d82f42590e6eb77d5340369ab6fecf107a7561d809523d8aa5f3bfd",
            "context_size": 8192,
            "hard_cap_s": 600,
        },
        "resource_gate": {
            "min_reclaimable_gib": 10.0,
            "abort_freeable_gib": 3.0,
            "max_swap_gb": 10.0,
            "min_free_disk_gb": 15.0,
            "max_load1": 20.0,
            "slot_lock": "~/grok-handover/locks/model-slot.lock",
        },
        "io_budget": {"max_reads": 4, "max_writes": 4, "max_network_calls": 2, "max_latency_ms": 500},
    },
    "decision_llm": {
        "enabled": True,
        "adapter": "container",
        "shadow_mode": False,
        "active_model_version": "v1",
        "store_file": "var/decision-llm/records.jsonl",
        "export_dir": "var/decision-llm/exports",
        "registry_file": "var/decision-llm/registry.json",
        "eval": {
            "set_file": "regression/decision-eval.jsonl",
            "sha256_file": "regression/decision-eval.jsonl.sha256",
            "min_gain_pct": 2.0,
            "max_per_type_drop_pct": 3.0,
        },
        "darwin": {
            "host": "127.0.0.1",
            "port": 8091,
            "model_id": "Qwen3.5-9B",
            "fallback_model_id": "Qwen3.5-4B",
            "model_path": "~/grok-handover/models/decision-llm/Qwen3.5-9B-Q4_K_M.gguf",
            "model_sha256": "",
            "context_size": 8192,
            "timeout_s": 15,
            "retrieval_top_k": 5,
            "confidence_threshold": 0.7,
        },
        "resource_gate": {
            "min_reclaimable_gib": 10.0,
            "max_swap_mb": 512.0,
            "min_free_disk_gb": 15.0,
            "max_load1": 20.0,
            "slot_lock": "~/grok-handover/locks/model-slot.lock",
        },
        "io_budget": {"max_reads": 2, "max_writes": 2, "max_network_calls": 1, "max_latency_ms": 250},
    },
    "training": {
        "adapter": "fake",
        "enabled": False,
        "colab": {
            "cli_bin": "~/.local/bin/colab",
            "auth_mode": "oauth2",
            "gpu": "A100",
            "gpu_fallbacks": ["A100", "L4", "T4"],
            "high_mem": True,
            "session_prefix": "orch-decision-llm",
            "background": True,
            "monthly_budget_cap_units": 100.0,
            "per_run_budget_cap_units": 25.0,
            "min_balance_units": 10.0,
            "idle_timeout_s": 1800,
            "activity_timeout_s": 10800,
            "max_retries": 2,
            "artifact_dir": "var/decision-llm/artifacts",
        },
    },
    "gui_orchestrator": {
        "enabled": False,
        "shadow_mode": True,
        "advisory_mode": False,
        "advisory_agreement_threshold": None,
        "halt_state_file": "var/gui-delivery/halt-state.json",
        "retry": {"initial_s": 1, "backoff": 2.0, "max_interval_s": 30, "max_attempts": 3},
        "activity_timeout_s": 60,
        "verify": {
            "min_coverage_pct": 85.0,
            "max_rework_rounds": 2,
            "verify_records_file": "var/gui-delivery/verify-records.jsonl",
            "io_budget": {"max_reads": 4, "max_writes": 2, "max_network_calls": 1, "max_latency_ms": 300},
        },
        "io_budget": {"max_reads": 6, "max_writes": 6, "max_network_calls": 1, "max_latency_ms": 500},
    },
    "decision_pipeline": {
        "enabled": True,
        "chain": {
            "compressed": True,
            "output_dir": "var/decision-llm/chains",
            "state_file": "var/decision-llm/chain_cursor.json",
            "summaries_db": "~/.gemini/antigravity/conversation_summaries.db",
            "merge_log_path": "~/grok-handover/merge-decisions.jsonl",
            "max_failure_summary_chars": 500,
            "io_budget": {"max_reads": 6, "max_writes": 3, "max_network_calls": 0, "max_latency_ms": 500},
        },
        "labelling": {
            "output_file": "var/decision-llm/labelled_chains.jsonl.gz",
            "training_export_file": "var/decision-llm/training_closed.jsonl",
            "preference_pairs_file": "var/decision-llm/preference_pairs.jsonl",
            "io_budget": {"max_reads": 6, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
        },
        "area": {
            "areas": [
                "management/decision",
                "technology/architecture",
                "implementation",
                "business",
                "data",
            ],
            "output_file": "var/decision-llm/tagged_chains.jsonl.gz",
            "io_budget": {"max_reads": 6, "max_writes": 3, "max_network_calls": 0, "max_latency_ms": 500},
        },
        "colab_masking": {
            "runtime": "colab_cpu",
            "export_dir": "var/decision-llm/colab-export",
            "high_risk_areas": ["implementation", "data"],
            "audit_sample_rate_high_risk": 0.5,
            "audit_sample_rate_default": 0.1,
            "io_budget": {"max_reads": 10, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
        },
        "mistake_memory": {
            "enabled": True,
            "store_file": "var/decision-llm/mistake_memory.jsonl",
            "top_k": 3,
            "max_lesson_chars": 240,
            "io_budget": {"max_reads": 2, "max_writes": 1, "max_network_calls": 0, "max_latency_ms": 200},
        },
        "stratified_eval": {
            # Per-area regression threshold is TO BE DECIDED by the owner / Lead (None = fail-closed 0% regression until set)
            "per_area_regression_threshold_pct": None,
            "min_gain_pct": 2.0,
            "min_change_request_recall": 0.6,
            "self_consistency_rounds": 3,
            "io_budget": {"max_reads": 4, "max_writes": 1, "max_network_calls": 0, "max_latency_ms": 300},
        },
    },
    "anonymization": {
        "enabled": False,
        "on_premise_only": True,
        "key_version": "v1",
        "key_ref": "env:ANONYMIZATION_HMAC_KEY",
        "timestamp_granularity": "date",
        "count_bucket_size": 10,
        "keep_coverage_exact": True,
        "min_k_anonymity": 3,
        "allowlist_fields": [
            "record_id",
            "conversation_id",
            "decision_type",
            "area",
            "decision_date",
            "coverage_pct",
            "step_count_bucket",
            "inputs",
            "decision",
            "rationale",
            "outcome",
        ],
        "export_dir": "var/decision-llm/anonymized",
        "wipe_log": "var/decision-llm/wipe-audit.jsonl",
        "io_budget": {"max_reads": 10, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "export_manifest": {
        "enabled": True,
        "require_second_approver": False,
        "signing_key_ref": "env:EXPORT_MANIFEST_SIGNING_KEY",
        "key_version": "v1",
        "audit_log": "var/decision-llm/export-manifest-audit.jsonl",
        "manifest_filename": "export-manifest.signed.json",
        "io_budget": {"max_reads": 32, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "runtime_sovereignty": {
        "enabled": True,
        "enforce_on_training": False,
        "require_dedicated_runtime": True,
        "dedicated_project_id": "dm-sov-dedicated-prod",
        "approved_regions": ["eu-west-1", "eu-central-1", "me-central-1"],
        "required_sharing": "owner_only",
        "allowed_owner_principals": ["owner-principal"],
        "require_mfa": True,
        "allowed_auth_methods": ["oauth2_mfa", "hardware_key_mfa", "oidc_pkce_mfa"],
        "max_principals": 1,
        "attestation_file": "var/decision-llm/runtime-attestation.json",
        "audit_log": "var/decision-llm/runtime-sovereignty-audit.jsonl",
        "io_budget": {"max_reads": 4, "max_writes": 2, "max_network_calls": 0, "max_latency_ms": 250},
    },
    "runtime_teardown": {
        "enabled": True,
        "require_zero_remaining_files": True,
        "overwrite_passes": 1,
        "activity_timeout_s": 120,
        "retry_max_attempts": 3,
        "staging_root": "var/decision-llm/ephemeral-staging",
        "evidence_dir": "var/decision-llm/teardown-evidence",
        "audit_log": "var/decision-llm/runtime-teardown-audit.jsonl",
        "io_budget": {"max_reads": 8, "max_writes": 16, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "sovereignty_audit": {
        "enabled": True,
        "store_file": "var/decision-llm/sovereignty-aaa-audit.jsonl",
        "retention_days": 365,
        "max_query_limit": 200,
        "required_steps": ["access", "upload", "download", "teardown"],
        "io_budget": {"max_reads": 8, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "on_prem_training": {
        "enabled": True,
        "allow_install": False,
        "owner_approval_status": "pending_owner_decision",
        "max_payback_months": 18.0,
        "min_vram_headroom_gib": 2.0,
        "study_doc": "docs/adoption/dm-sov-07-on-premise-training-study.md",
        "proposals_dir": "var/decision-llm/on-prem-proposals",
        "audit_log": "var/decision-llm/on-prem-training-audit.jsonl",
        "io_budget": {"max_reads": 6, "max_writes": 3, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "cloud_anonymization_evidence": {
        "enabled": True,
        "allow_unproven_article_claims": False,
        "required_controls": [
            "secret_file_exclusion",
            "exact_uploaded_file_list",
            "transport_security",
            "runtime_teardown",
            "no_data_left_behind",
            "owner_only_access",
        ],
        "evidence_doc": "docs/adoption/dm-sov-08-cloud-anonymization-evidence-pack.md",
        "packs_dir": "var/decision-llm/cloud-evidence-packs",
        "audit_log": "var/decision-llm/cloud-evidence-audit.jsonl",
        "io_budget": {"max_reads": 6, "max_writes": 3, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "federated_aggregation": {
        "enabled": True,
        "simulation_only": True,
        "synthetic_data_only": True,
        "allowed_partitions": ["AE", "TR"],
        "min_partitions": 2,
        "max_partitions": 8,
        "max_lora_rank": 32,
        "max_tensor_elements": 65536,
        "max_synthetic_records_per_partition": 500,
        "max_memory_bytes": 16 * 1024 * 1024,
        "study_doc": "docs/adoption/dm-sov-10-federated-aggregation-prototype.md",
        "runs_dir": "var/decision-llm/federated-aggregation",
        "audit_log": "var/decision-llm/federated-aggregation-audit.jsonl",
        "io_budget": {"max_reads": 12, "max_writes": 8, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "in_country_replication": {
        "enabled": True,
        "require_synchronous_mode": True,
        "forbid_cross_country_raw_replication": True,
        "allowed_replication_modes": ["synchronous", "sync_quorum"],
        "max_sync_lag_ms": 50,
        "country_pairs": [
            {
                "country": "AE",
                "site_a": {"node_id": "ae-dc1-primary", "country": "AE", "zone": "ae-north-1"},
                "site_b": {"node_id": "ae-dc2-active", "country": "AE", "zone": "ae-south-1"},
                "allowed_zones": ["ae-north-1", "ae-south-1"],
            },
            {
                "country": "TR",
                "site_a": {"node_id": "tr-dc1-primary", "country": "TR", "zone": "tr-west-1"},
                "site_b": {"node_id": "tr-dc2-active", "country": "TR", "zone": "tr-central-1"},
                "allowed_zones": ["tr-west-1", "tr-central-1"],
            },
        ],
        "study_doc": "docs/adoption/dm-sov-11-in-country-replication-check.md",
        "evidence_dir": "var/decision-llm/in-country-replication-evidence",
        "audit_log": "var/decision-llm/in-country-replication-audit.jsonl",
        "io_budget": {"max_reads": 8, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "federated_two_country_design": {
        "enabled": True,
        "roadmap_only": True,
        "forbid_running_claims": True,
        "deployment_stop_order_active": True,
        "allow_live_deployment": False,
        "base_model_id": "Qwen/Qwen3.5-9B",
        "countries": ["TR", "AE"],
        "design_doc": "docs/adoption/dm-sov-09-federated-two-country-design.md",
        "packs_dir": "var/decision-llm/federated-two-country-design",
        "audit_log": "var/decision-llm/federated-two-country-design-audit.jsonl",
        "io_budget": {"max_reads": 8, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "article_polish_gate": {
        "enabled": True,
        "forbid_dates_and_times": True,
        "forbid_unproven_done_claims": True,
        "require_bidirectional_companion_links": True,
        "publication_stop_order_active": True,
        "allow_live_publication": False,
        "allow_chief_dispatch": False,
        "max_caption_words": 25,
        "max_caption_chars": 180,
        "min_key_takeaways": 3,
        "polish_doc": "docs/adoption/dm-sov-14-article-polish-followups.md",
        "reports_dir": "var/decision-llm/article-polish-reports",
        "audit_log": "var/decision-llm/article-polish-audit.jsonl",
        "io_budget": {"max_reads": 8, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "rex_stack_blueprint": {
        "enabled": True,
        "docs_only": True,
        "allow_open_firewall_ports": False,
        "require_owner_approval_for_install": True,
        "allow_install_execution": False,
        "install_loop_started": False,
        "validation_slice_name": "Chatlon",
        "validation_stack": "java25-springboot-postgresql",
        "decisions_required": ["D1", "D2", "D3", "D4", "D5"],
        "blueprint_dir": "docs/blueprints/rex-tailscale-agy",
        "packs_dir": "var/blueprints/rex-tailscale-agy",
        "audit_log": "var/blueprints/rex-tailscale-agy-audit.jsonl",
        "io_budget": {"max_reads": 16, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "namespace_routing_migration": {
        "enabled": True,
        "archive_namespace": "agentops",
        "agentops_read_only_archive": True,
        "enforce_readable_workflow_ids": True,
        "family_namespaces": {
            "ORCH": "orch",
            "PLT": "fam-plt",
            "DEN": "fam-den",
            "CON": "fam-con",
            "OPF": "fam-opf",
            "MSF": "fam-msf",
            "LEND": "fam-lend",
            "CBDC": "fam-cbdc",
            "SMD": "fam-smd",
            "XBF": "fam-xbf",
            "PLT-BA": "fam-plt-ba",
            "BDAT-BA": "fam-bdat-ba",
        },
        "ledger_dir": "var/namespace-migration/handoffs",
        "audit_log": "var/namespace-migration/audit.jsonl",
        "io_budget": {"max_reads": 8, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "vm_dispatch_routing": {
        "enabled": True,
        "use_case_slug": "vm-chief-dispatch",
        "feature_set_slug": "linux-agent-host",
        "mvp_slug": "mvp-1",
        "feature_slug": "agy-order-dispatch",
        "version_slug": "v01",
        "receipts_dir": "var/vm_dispatch/receipts",
        "audit_log": "var/vm_dispatch/routing-audit.jsonl",
        "io_budget": {"max_reads": 8, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "vm_task_intake": {
        "enabled": False,
        "require_el_approval": True,
        "gemini_cli_path": "/opt/agent-host/bin/agy",
        "drafts_dir": "var/vm_task_intake/drafts",
        "orders_dir": "var/vm_task_intake/orders",
        "audit_log": "var/vm_task_intake/audit.jsonl",
        "approval_wait_timeout_s": 3600,
        "io_budget": {"max_reads": 8, "max_writes": 4, "max_network_calls": 0, "max_latency_ms": 500},
    },
    "subagent_sweep": {
        "enabled": False,
        "stall_minutes": 30,
        "repeated_error_threshold": 3,
        "tail_bytes": 262144,
        "max_tail_lines": 200,
        "sources": {
            "summaries_db": "~/.gemini/antigravity/conversation_summaries.db",
            "brain_dir": "~/.gemini/antigravity/brain",
        },
        "state_file": "var/subagent-sweep/state.json",
        "dataset_dir": "var/subagent-sweep/dataset",
        "economy_file": "var/subagent-sweep/economy-signals.json",
        "io_budget": {"max_reads": 200, "max_writes": 6, "max_network_calls": 0, "max_latency_ms": 2000},
    },
}
# Queues the intake worker may never use (the owner, 9 Dec 2026): the chiefs', the CVE rescan's, the release lanes', the steward's.
INTAKE_FORBIDDEN_QUEUES = ("security-cve", "release", "janitor")
INTAKE_FORBIDDEN_PREFIXES = ("chief-",)
AUDIENCES = ("engineering_daily", "po_weekly", "stakeholder_weekly")
ADAPTER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,40}$")
JIRA_SITE_RE = re.compile(r"^https://[a-z0-9][a-z0-9-]{0,62}\.atlassian\.net$")
REPO_DEFAULTS = {"enabled": False, "live": False, "keychain_service": None, "features": {}, "chief": None,
                 # Verification re-runs the inherited suite ("command", the default). "manifest" is only a fast pre-check
                 # of CI-recorded status and is labelled as such everywhere.
                 "test_runner": "command", "test_command": None, "test_prepare": None, "test_cwd": ".",
                 "test_timeout_s": 3600, "results_format": "lines", "test_env_passthrough": []}
RUNNERS = ("command", "manifest")
RESULT_FORMATS = ("lines", "junit", "cucumber-json")
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def _abs(p):
    q = pathlib.Path(os.path.expanduser(str(p)))
    return str(q if q.is_absolute() else ROOT / q)


def _int(env, key, cur):
    if key not in env:
        return cur
    try:
        return int(env[key])
    except ValueError:
        raise ConfigError(f"{key} must be an integer")


def _apply_env(c, env):
    t = c["temporal"]
    t["target"] = env.get("CHIEF_ORCH_TARGET", t["target"]); t["namespace"] = env.get("CHIEF_ORCH_NAMESPACE", t["namespace"])
    c["web"]["port"] = _int(env, "CHIEF_WEB_PORT", c["web"]["port"])
    r = c["release"]
    r["store"] = env.get("CHIEF_RELEASE_STORE", r["store"]); r["file_dir"] = env.get("CHIEF_RELEASE_FILE_DIR", r["file_dir"])
    r["schema"] = env.get("CHIEF_RELEASE_SCHEMA", r["schema"]); r["var_dir"] = env.get("CHIEF_RELEASE_VAR_DIR", r["var_dir"])
    if env.get("CHIEF_PG_CONTAINER"):
        r["pg_container"] = env["CHIEF_PG_CONTAINER"]
    if env.get("CHIEF_PG_DB"):
        r["pg_db"] = env["CHIEF_PG_DB"]
    if env.get("CHIEF_PG_USER"):
        r["pg_user"] = env["CHIEF_PG_USER"]
    if env.get("CHIEF_QUEUE"):
        c["worker"]["queue"] = env["CHIEF_QUEUE"]
    if env.get("CHIEF_LOG_FILE"):
        c["worker"]["log"]["file"] = env["CHIEF_LOG_FILE"]
    if env.get("CHIEF_ACCEPTANCE_QUEUE"):
        c["acceptance"]["queue"] = env["CHIEF_ACCEPTANCE_QUEUE"]
    at = c["acceptance"]["temporal"]
    at["host"] = env.get("CHIEF_ACC_TEMPORAL_HOST", at["host"]); at["port"] = _int(env, "CHIEF_ACC_TEMPORAL_PORT", at["port"])
    at["container"] = env.get("CHIEF_ACC_TEMPORAL_CONTAINER", at["container"])
    at["project"] = env.get("CHIEF_ACC_TEMPORAL_PROJECT", at["project"])
    c["acceptance"]["worker_mode"] = env.get("CHIEF_ACCEPTANCE_WORKER") == "1"      # set by accworker for the worker it spawns
    i = c["intake"]
    i["queue"] = env.get("CHIEF_INTAKE_QUEUE", i["queue"]); i["store_dir"] = env.get("CHIEF_INTAKE_STORE_DIR", i["store_dir"])
    i["http"]["port"] = _int(env, "CHIEF_INTAKE_HTTP_PORT", i["http"]["port"])
    if env.get("CHIEF_INTAKE_IN_CONTAINER") == "1":           # set only by deploy/intake/compose.yaml
        i["http"]["in_container"], i["http"]["host"] = True, env.get("CHIEF_INTAKE_HTTP_HOST", "0.0.0.0")
    c["reports"]["dir"] = env.get("CHIEF_REPORTS_DIR", c["reports"]["dir"])
    c["canary"] = {"build_id": env.get("CHIEF_BUILD_ID", c["canary"]["build_id"]),
                   "fail": env.get("CHIEF_CANARY_FAIL", "1" if c["canary"]["fail"] else "0") == "1"}
    gd = c["gui_delivery"]
    if env.get("CHIEF_GUI_DELIVERY_ADAPTER"):
        gd["adapter"] = env["CHIEF_GUI_DELIVERY_ADAPTER"]
    if "CHIEF_GUI_PILOT_STAGE" in env:
        gd["pilot_stage"] = _int(env, "CHIEF_GUI_PILOT_STAGE", gd["pilot_stage"])
    dl = c["decision_llm"]
    if env.get("CHIEF_DECISION_ADAPTER"):
        dl["adapter"] = env["CHIEF_DECISION_ADAPTER"]
    if env.get("CHIEF_DECISION_MODEL_VERSION"):
        dl["active_model_version"] = env["CHIEF_DECISION_MODEL_VERSION"]
    tr = c["training"]
    if env.get("CHIEF_TRAINING_ADAPTER"):
        tr["adapter"] = env["CHIEF_TRAINING_ADAPTER"]
    if "CHIEF_TRAINING_MONTHLY_CAP" in env:
        try:
            tr["colab"]["monthly_budget_cap_units"] = float(env["CHIEF_TRAINING_MONTHLY_CAP"])
        except ValueError:
            raise ConfigError("CHIEF_TRAINING_MONTHLY_CAP must be a number")
    if "CHIEF_EVAL_AREA_REGRESSION_PCT" in env:
        raw_thr = str(env["CHIEF_EVAL_AREA_REGRESSION_PCT"]).strip()
        if raw_thr.lower() in ("", "none", "tbd"):
            c["decision_pipeline"]["stratified_eval"]["per_area_regression_threshold_pct"] = None
        else:
            try:
                c["decision_pipeline"]["stratified_eval"]["per_area_regression_threshold_pct"] = float(raw_thr)
            except ValueError:
                raise ConfigError("CHIEF_EVAL_AREA_REGRESSION_PCT must be a float")
    rs = c["runtime_sovereignty"]
    if "CHIEF_RUNTIME_SOV_APPROVED_REGIONS" in env:
        rs["approved_regions"] = [
            tok.strip() for tok in str(env["CHIEF_RUNTIME_SOV_APPROVED_REGIONS"]).split(",") if tok.strip()
        ]
    if env.get("CHIEF_RUNTIME_SOV_PROJECT_ID"):
        rs["dedicated_project_id"] = str(env["CHIEF_RUNTIME_SOV_PROJECT_ID"]).strip()
    if "CHIEF_RUNTIME_SOV_OWNER_PRINCIPALS" in env:
        rs["allowed_owner_principals"] = [
            tok.strip() for tok in str(env["CHIEF_RUNTIME_SOV_OWNER_PRINCIPALS"]).split(",") if tok.strip()
        ]
    if env.get("CHIEF_RUNTIME_SOV_ATTESTATION_FILE"):
        rs["attestation_file"] = str(env["CHIEF_RUNTIME_SOV_ATTESTATION_FILE"]).strip()
    if env.get("CHIEF_RUNTIME_SOV_AUDIT_LOG"):
        rs["audit_log"] = str(env["CHIEF_RUNTIME_SOV_AUDIT_LOG"]).strip()
    rtd = c["runtime_teardown"]
    if env.get("CHIEF_RUNTIME_TEARDOWN_STAGING_ROOT"):
        rtd["staging_root"] = str(env["CHIEF_RUNTIME_TEARDOWN_STAGING_ROOT"]).strip()
    if env.get("CHIEF_RUNTIME_TEARDOWN_EVIDENCE_DIR"):
        rtd["evidence_dir"] = str(env["CHIEF_RUNTIME_TEARDOWN_EVIDENCE_DIR"]).strip()
    if env.get("CHIEF_RUNTIME_TEARDOWN_AUDIT_LOG"):
        rtd["audit_log"] = str(env["CHIEF_RUNTIME_TEARDOWN_AUDIT_LOG"]).strip()
    sa = c["sovereignty_audit"]
    if env.get("CHIEF_SOVEREIGNTY_AUDIT_STORE_FILE"):
        sa["store_file"] = str(env["CHIEF_SOVEREIGNTY_AUDIT_STORE_FILE"]).strip()
    if "CHIEF_SOVEREIGNTY_AUDIT_RETENTION_DAYS" in env:
        sa["retention_days"] = _int(env, "CHIEF_SOVEREIGNTY_AUDIT_RETENTION_DAYS", sa["retention_days"])
    if "CHIEF_SOVEREIGNTY_AUDIT_MAX_QUERY_LIMIT" in env:
        sa["max_query_limit"] = _int(env, "CHIEF_SOVEREIGNTY_AUDIT_MAX_QUERY_LIMIT", sa["max_query_limit"])
    opt = c["on_prem_training"]
    if env.get("CHIEF_ONPREM_TRAINING_PROPOSALS_DIR"):
        opt["proposals_dir"] = str(env["CHIEF_ONPREM_TRAINING_PROPOSALS_DIR"]).strip()
    if env.get("CHIEF_ONPREM_TRAINING_AUDIT_LOG"):
        opt["audit_log"] = str(env["CHIEF_ONPREM_TRAINING_AUDIT_LOG"]).strip()
    if "CHIEF_ONPREM_TRAINING_MAX_PAYBACK_MONTHS" in env:
        try:
            opt["max_payback_months"] = float(env["CHIEF_ONPREM_TRAINING_MAX_PAYBACK_MONTHS"])
        except ValueError:
            raise ConfigError("CHIEF_ONPREM_TRAINING_MAX_PAYBACK_MONTHS must be a float")
    if "CHIEF_ONPREM_TRAINING_ALLOW_INSTALL" in env:
        raw_inst = str(env["CHIEF_ONPREM_TRAINING_ALLOW_INSTALL"]).strip().lower()
        if raw_inst in ("1", "true", "yes", "on"):
            opt["allow_install"] = True
        elif raw_inst in ("0", "false", "no", "off"):
            opt["allow_install"] = False
        else:
            raise ConfigError("CHIEF_ONPREM_TRAINING_ALLOW_INSTALL must be a boolean")
    cae = c["cloud_anonymization_evidence"]
    if env.get("CHIEF_CLOUD_EVIDENCE_PACKS_DIR"):
        cae["packs_dir"] = str(env["CHIEF_CLOUD_EVIDENCE_PACKS_DIR"]).strip()
    if env.get("CHIEF_CLOUD_EVIDENCE_AUDIT_LOG"):
        cae["audit_log"] = str(env["CHIEF_CLOUD_EVIDENCE_AUDIT_LOG"]).strip()
    fa = c["federated_aggregation"]
    if env.get("CHIEF_FED_AGG_RUNS_DIR"):
        fa["runs_dir"] = str(env["CHIEF_FED_AGG_RUNS_DIR"]).strip()
    if env.get("CHIEF_FED_AGG_AUDIT_LOG"):
        fa["audit_log"] = str(env["CHIEF_FED_AGG_AUDIT_LOG"]).strip()
    if "CHIEF_FED_AGG_PARTITIONS" in env:
        fa["allowed_partitions"] = [
            tok.strip().upper() for tok in str(env["CHIEF_FED_AGG_PARTITIONS"]).split(",") if tok.strip()
        ]
    icr = c["in_country_replication"]
    if env.get("CHIEF_IN_COUNTRY_REP_EVIDENCE_DIR"):
        icr["evidence_dir"] = str(env["CHIEF_IN_COUNTRY_REP_EVIDENCE_DIR"]).strip()
    if env.get("CHIEF_IN_COUNTRY_REP_AUDIT_LOG"):
        icr["audit_log"] = str(env["CHIEF_IN_COUNTRY_REP_AUDIT_LOG"]).strip()
    if "CHIEF_IN_COUNTRY_REP_MAX_SYNC_LAG_MS" in env:
        icr["max_sync_lag_ms"] = _int(env, "CHIEF_IN_COUNTRY_REP_MAX_SYNC_LAG_MS", icr["max_sync_lag_ms"])
    if "CHIEF_IN_COUNTRY_REP_TOPOLOGY_JSON" in env:
        import json as _json

        try:
            parsed_pairs = _json.loads(str(env["CHIEF_IN_COUNTRY_REP_TOPOLOGY_JSON"]))
        except _json.JSONDecodeError as exc:
            raise ConfigError("CHIEF_IN_COUNTRY_REP_TOPOLOGY_JSON must be valid JSON") from exc
        if not isinstance(parsed_pairs, list):
            raise ConfigError("CHIEF_IN_COUNTRY_REP_TOPOLOGY_JSON must decode to a JSON list of country_pairs")
        icr["country_pairs"] = parsed_pairs
    fd = c["federated_two_country_design"]
    if env.get("CHIEF_FED_DESIGN_PACKS_DIR"):
        fd["packs_dir"] = str(env["CHIEF_FED_DESIGN_PACKS_DIR"]).strip()
    if env.get("CHIEF_FED_DESIGN_AUDIT_LOG"):
        fd["audit_log"] = str(env["CHIEF_FED_DESIGN_AUDIT_LOG"]).strip()
    if "CHIEF_FED_DESIGN_STOP_ORDER_ACTIVE" in env:
        raw_so = str(env["CHIEF_FED_DESIGN_STOP_ORDER_ACTIVE"]).strip().lower()
        if raw_so in ("1", "true", "yes", "on"):
            fd["deployment_stop_order_active"] = True
        elif raw_so in ("0", "false", "no", "off"):
            fd["deployment_stop_order_active"] = False
        else:
            raise ConfigError("CHIEF_FED_DESIGN_STOP_ORDER_ACTIVE must be a boolean")
    if "CHIEF_FED_DESIGN_ALLOW_LIVE_DEPLOYMENT" in env:
        raw_ld = str(env["CHIEF_FED_DESIGN_ALLOW_LIVE_DEPLOYMENT"]).strip().lower()
        if raw_ld in ("1", "true", "yes", "on"):
            fd["allow_live_deployment"] = True
        elif raw_ld in ("0", "false", "no", "off"):
            fd["allow_live_deployment"] = False
        else:
            raise ConfigError("CHIEF_FED_DESIGN_ALLOW_LIVE_DEPLOYMENT must be a boolean")
    ap = c["article_polish_gate"]
    if env.get("CHIEF_ARTICLE_POLISH_REPORTS_DIR"):
        ap["reports_dir"] = str(env["CHIEF_ARTICLE_POLISH_REPORTS_DIR"]).strip()
    if env.get("CHIEF_ARTICLE_POLISH_AUDIT_LOG"):
        ap["audit_log"] = str(env["CHIEF_ARTICLE_POLISH_AUDIT_LOG"]).strip()
    for env_key, cfg_key in (
        ("CHIEF_ARTICLE_POLISH_STOP_ORDER_ACTIVE", "publication_stop_order_active"),
        ("CHIEF_ARTICLE_POLISH_ALLOW_LIVE_PUBLICATION", "allow_live_publication"),
        ("CHIEF_ARTICLE_POLISH_ALLOW_CHIEF_DISPATCH", "allow_chief_dispatch"),
    ):
        if env_key in env:
            raw_val = str(env[env_key]).strip().lower()
            if raw_val in ("1", "true", "yes", "on"):
                ap[cfg_key] = True
            elif raw_val in ("0", "false", "no", "off"):
                ap[cfg_key] = False
            else:
                raise ConfigError(f"{env_key} must be a boolean")
    rb = c["rex_stack_blueprint"]
    if env.get("CHIEF_REX_BLUEPRINT_DIR"):
        rb["blueprint_dir"] = str(env["CHIEF_REX_BLUEPRINT_DIR"]).strip()
    if env.get("CHIEF_REX_BLUEPRINT_PACKS_DIR"):
        rb["packs_dir"] = str(env["CHIEF_REX_BLUEPRINT_PACKS_DIR"]).strip()
    if env.get("CHIEF_REX_BLUEPRINT_AUDIT_LOG"):
        rb["audit_log"] = str(env["CHIEF_REX_BLUEPRINT_AUDIT_LOG"]).strip()
    for env_key, cfg_key in (
        ("CHIEF_REX_BLUEPRINT_REQUIRE_OWNER_APPROVAL", "require_owner_approval_for_install"),
        ("CHIEF_REX_BLUEPRINT_ALLOW_INSTALL", "allow_install_execution"),
    ):
        if env_key in env:
            raw_val = str(env[env_key]).strip().lower()
            if raw_val in ("1", "true", "yes", "on"):
                rb[cfg_key] = True
            elif raw_val in ("0", "false", "no", "off"):
                rb[cfg_key] = False
            else:
                raise ConfigError(f"{env_key} must be a boolean")
    nm = c["namespace_routing_migration"]
    if env.get("CHIEF_NS_MIGRATION_LEDGER_DIR"):
        nm["ledger_dir"] = str(env["CHIEF_NS_MIGRATION_LEDGER_DIR"]).strip()
    if env.get("CHIEF_NS_MIGRATION_AUDIT_LOG"):
        nm["audit_log"] = str(env["CHIEF_NS_MIGRATION_AUDIT_LOG"]).strip()
    if "CHIEF_NS_MIGRATION_ARCHIVE_READ_ONLY" in env:
        raw_ro = str(env["CHIEF_NS_MIGRATION_ARCHIVE_READ_ONLY"]).strip().lower()
        if raw_ro in ("1", "true", "yes", "on"):
            nm["agentops_read_only_archive"] = True
        elif raw_ro in ("0", "false", "no", "off"):
            nm["agentops_read_only_archive"] = False
        else:
            raise ConfigError("CHIEF_NS_MIGRATION_ARCHIVE_READ_ONLY must be a boolean")
    vdr = c["vm_dispatch_routing"]
    if env.get("CHIEF_VM_DISPATCH_RECEIPTS_DIR"):
        vdr["receipts_dir"] = str(env["CHIEF_VM_DISPATCH_RECEIPTS_DIR"]).strip()
    if env.get("CHIEF_VM_DISPATCH_AUDIT_LOG"):
        vdr["audit_log"] = str(env["CHIEF_VM_DISPATCH_AUDIT_LOG"]).strip()
    vti = c["vm_task_intake"]
    if "CHIEF_VM_TASK_INTAKE_ENABLED" in env:
        raw_vti = str(env["CHIEF_VM_TASK_INTAKE_ENABLED"]).strip().lower()
        if raw_vti in ("1", "true", "yes", "on"):
            vti["enabled"] = True
        elif raw_vti in ("0", "false", "no", "off"):
            vti["enabled"] = False
        else:
            raise ConfigError("CHIEF_VM_TASK_INTAKE_ENABLED must be a boolean")
    if env.get("CHIEF_VM_TASK_INTAKE_DRAFTS_DIR"):
        vti["drafts_dir"] = str(env["CHIEF_VM_TASK_INTAKE_DRAFTS_DIR"]).strip()
    if env.get("CHIEF_VM_TASK_INTAKE_ORDERS_DIR"):
        vti["orders_dir"] = str(env["CHIEF_VM_TASK_INTAKE_ORDERS_DIR"]).strip()
    if env.get("CHIEF_VM_TASK_INTAKE_AUDIT_LOG"):
        vti["audit_log"] = str(env["CHIEF_VM_TASK_INTAKE_AUDIT_LOG"]).strip()


def _validate(c):
    if "ev_pnc" in c:
        from .ev_pnc_registry import registry_errors

        problems = registry_errors(c)
        if problems:
            raise ConfigError("ev_pnc registry: " + "; ".join(problems))
    w = c["web"]
    if w["host"] not in LOOPBACK:
        raise ConfigError("web.host must be a loopback address")
    if not isinstance(w["port"], int) or not 1024 <= w["port"] <= 65535:
        raise ConfigError("web.port must be 1024..65535")
    if c["auth"]["mode"] not in ("local", "oidc"):
        raise ConfigError("auth.mode must be local or oidc")
    lim = c["limiter"]
    if not (1 <= lim["slots_under_pressure"] <= lim["slots_max"]):
        raise ConfigError("limiter slots: need 1 <= slots_under_pressure <= slots_max")
    if c["release"]["store"] not in ("pg", "file"):
        raise ConfigError("release.store must be pg or file")
    if not SCHEMA_RE.match(c["release"]["schema"]):
        raise ConfigError("release.schema is not a safe identifier")
    ef = str(c["release"]["export_file"])
    if ef.startswith("/") or ".." in pathlib.PurePosixPath(ef).parts or not ef:
        raise ConfigError("release.export_file must be a relative path inside the repo")
    if c["limiter"]["wait_s"] < 0 or c["limiter"]["poll_s"] < 1:
        raise ConfigError("limiter.wait_s must be >= 0 and limiter.poll_s >= 1")
    wc = c["worker"]["connect"]
    if wc["initial_s"] <= 0 or wc["factor"] < 1.0 or wc["max_s"] < wc["initial_s"] or wc["max_wait_s"] < 0:
        raise ConfigError("worker.connect settings are unsafe")
    wl = c["worker"]["log"]
    if wl["max_bytes"] < 1024 or wl["keep"] < 0 or wl["check_s"] <= 0:
        raise ConfigError("worker.log settings are unsafe")
    _validate_acceptance_temporal(c)
    _validate_intake(c)
    _validate_live(c)
    _validate_container_limits(c)
    _validate_gui_delivery(c)
    _validate_decision_and_training(c)
    _validate_gui_orchestrator(c)
    _validate_decision_pipeline(c)
    _validate_arena(c)
    _validate_anonymization(c)
    _validate_export_manifest(c)
    _validate_runtime_sovereignty(c)
    _validate_runtime_teardown(c)
    _validate_sovereignty_audit(c)
    _validate_on_prem_training(c)
    _validate_cloud_anonymization_evidence(c)
    _validate_federated_aggregation(c)
    _validate_in_country_replication(c)
    _validate_federated_two_country_design(c)
    _validate_article_polish_gate(c)
    _validate_rex_stack_blueprint(c)
    _validate_namespace_routing_migration(c)
    _validate_vm_dispatch_routing(c)
    _validate_vm_task_intake(c)
    _validate_subagent_sweep(c)
    seen = set()
    for r in c["repos"]:
        if not r.get("slug") or not re.match(r"^[a-z0-9-]+$", r["slug"]):
            raise ConfigError("repo slug missing or invalid")
        if r["slug"] in seen:
            raise ConfigError(f"duplicate repo slug {r['slug']}")
        seen.add(r["slug"])
        if r["test_runner"] not in RUNNERS:
            raise ConfigError(f"repo {r['slug']}: test_runner must be one of {RUNNERS}")
        if r["results_format"] not in RESULT_FORMATS:
            raise ConfigError(f"repo {r['slug']}: results_format must be one of {RESULT_FORMATS}")
        if r["enabled"] and r["test_runner"] == "command" and not r["test_command"]:
            raise ConfigError(f"repo {r['slug']}: test_runner command needs test_command (or set test_runner: manifest for the pre-check only)")


def _validate_acceptance_temporal(c):
    """The acceptance Temporal must be provably NOT the live one: other port, other container, other compose project."""
    a = c["acceptance"]; t = a["temporal"]
    live_target = str(c["temporal"]["target"])
    live_port = live_target.rsplit(":", 1)[-1]
    if t["host"] not in LOOPBACK:
        raise ConfigError("acceptance.temporal.host must be a loopback address")
    if not isinstance(t["port"], int) or not 1024 <= t["port"] <= 65535:
        raise ConfigError("acceptance.temporal.port must be 1024..65535")
    if a.get("worker_mode"):
        # The acceptance worker's own process: its temporal.target IS the acceptance server and nothing else.
        if live_target != f"{t['host']}:{t['port']}" or live_target.endswith(":7233") or t["port"] == 7233:
            raise ConfigError(f"acceptance worker must connect to the acceptance Temporal {t['host']}:{t['port']}, not {live_target}")
    elif str(t["port"]) in (live_port, "7233") or f"{t['host']}:{t['port']}" == live_target:
        raise ConfigError(f"acceptance.temporal.port {t['port']} is the live Temporal endpoint ({live_target}); refusing")
    db = t.get("db_container") or f"{t['container']}-db"
    live_names = set(a["live_containers"])
    for what, name in (("container", t["container"]), ("db_container", db)):
        if not NAME_RE.match(str(name)):
            raise ConfigError(f"acceptance.temporal.{what} is not a safe container name")
        if name in live_names:
            raise ConfigError(f"acceptance.temporal.{what} {name!r} is a live container; refusing")
    if t["container"] == db:
        raise ConfigError("acceptance.temporal.container and db_container must differ")
    if not NAME_RE.match(str(t["project"])) or t["project"] in set(a["live_projects"]):
        raise ConfigError(f"acceptance.temporal.project {t['project']!r} is invalid or a live compose project")


def _validate_live(c):
    """Per-family live flag (the owner, 9 Dec 2026 15:31): only an enabled repo may be live; chiefs + Kaneo writes sane."""
    for r in c["repos"]:
        _req(isinstance(r.get("live", False), bool), f"repos.{r.get('slug')}.live must be true or false")
        _req(not r.get("live") or r.get("enabled") is True, f"repos.{r.get('slug')}: live needs enabled")
    k = c["kaneo"]
    _req(isinstance(k.get("writes_enabled"), bool), "kaneo.writes_enabled must be true or false")
    _req(isinstance(k.get("list_page_limit"), int) and 1 <= k["list_page_limit"] <= 100, "kaneo.list_page_limit must be 1..100")
    _req(isinstance(k.get("list_max_pages"), int) and k["list_max_pages"] >= 1, "kaneo.list_max_pages must be >= 1")
    ch = c["chiefs"]
    _req(isinstance(ch["heartbeat_ttl_s"], int) and ch["heartbeat_ttl_s"] >= 30, "chiefs.heartbeat_ttl_s must be >= 30")
    _req(isinstance(ch["health_check_s"], int) and 1 <= ch["health_check_s"] < ch["heartbeat_ttl_s"],
         "chiefs.health_check_s must be >= 1 and below heartbeat_ttl_s")
    _req(isinstance(ch["requeue_wait_s"], int) and ch["requeue_wait_s"] >= 1, "chiefs.requeue_wait_s must be >= 1")
    _req(NAME_RE.match(str(ch["token_registry_secret"])) is not None, "chiefs.token_registry_secret is not a safe name")
    ai = ch.get("ai_inventory")
    _req(isinstance(ai, dict), "chiefs.ai_inventory must be a mapping")
    _req(isinstance(ai.get("enabled"), bool), "chiefs.ai_inventory.enabled must be true or false")
    dl, ml = ai.get("default_limit"), ai.get("max_limit")
    _req(type(dl) is int and type(ml) is int and 1 <= dl <= ml <= 1000,
         "chiefs.ai_inventory.default_limit/max_limit must satisfy 1 <= default_limit <= max_limit <= 1000")
    b = ai.get("io_budget")
    _req(isinstance(b, dict), "chiefs.ai_inventory.io_budget must be a mapping")
    for k in ("max_reads", "max_audit_writes", "max_latency_ms"):
        _req(type(b.get(k)) is int and b[k] >= 1, f"chiefs.ai_inventory.io_budget.{k} must be an integer >= 1")
    v = ch.get("ai_inventory_volume")
    _req(isinstance(v, dict), "chiefs.ai_inventory_volume must be a mapping")
    _req(type(v.get("records")) is int and v["records"] >= 100, "chiefs.ai_inventory_volume.records must be an integer >= 100")
    _req(type(v.get("seed")) is int, "chiefs.ai_inventory_volume.seed must be an integer")
    _req(type(v.get("iterations")) is int and v["iterations"] >= 1, "chiefs.ai_inventory_volume.iterations must be an integer >= 1")
    _req(type(v.get("page_limit")) is int and 1 <= v["page_limit"] <= ml,
         "chiefs.ai_inventory_volume.page_limit must be 1..max_limit")
    for fk in ("max_p95_regression_pct", "min_free_disk_gb"):
        val = v.get(fk)
        _req(type(val) in (int, float) and val >= 0, f"chiefs.ai_inventory_volume.{fk} must be a number >= 0")
    _req(type(v.get("fault_delay_ms")) is int and v["fault_delay_ms"] >= 0,
         "chiefs.ai_inventory_volume.fault_delay_ms must be an integer >= 0")
    _req(isinstance(v.get("baseline_file"), str) and bool(v["baseline_file"].strip()),
         "chiefs.ai_inventory_volume.baseline_file must be a non-empty string")


def _validate_container_limits(c):
    cl = c["container_limits"]
    cap = float(cl["max_always_on_runner_cpus"])
    _req(0 < cap <= 6.0, "container_limits.max_always_on_runner_cpus must be 0..6")
    total = sum(float(v["cpus"]) for v in cl["ci_runners"].values())
    _req(total <= cap + 1e-9, f"container_limits.ci_runners cpu sum {total} exceeds cap {cap}")
    _req(cl["mcp_agent"]["restart"] == "unless-stopped", "container_limits.mcp_agent.restart must be unless-stopped")


def _validate_gui_delivery(c):
    gd = c["gui_delivery"]
    _req(gd.get("adapter") in ("container", "darwin", "linux"), "gui_delivery.adapter must be container, darwin or linux")
    _req(gd.get("pilot_stage") in (1, 3, 7), "gui_delivery.pilot_stage must be 1, 3 or 7")
    _req(all("hermes" not in str(a).lower() for a in gd.get("allowed_apps", [])), "hermes is forbidden")
    dw = gd["darwin"]
    _req(dw.get("host") in LOOPBACK, "gui_delivery.darwin.host must be loopback")
    _req(isinstance(dw.get("port"), int) and 1024 <= dw["port"] <= 65535, "gui_delivery.darwin.port must be 1024..65535")
    _req(0 < int(dw["hard_cap_s"]) <= 600, "gui_delivery.darwin.hard_cap_s must be 1..600")
    rg = gd["resource_gate"]
    _req(float(rg["min_reclaimable_gib"]) >= 10.0, "gui_delivery.resource_gate.min_reclaimable_gib must be >= 10.0")
    _req(float(rg["abort_freeable_gib"]) >= 3.0, "gui_delivery.resource_gate.abort_freeable_gib must be >= 3.0")
    _req(0 <= float(rg["max_swap_gb"]) <= 10.0, "gui_delivery.resource_gate.max_swap_gb must be 0..10")
    _req(float(rg["min_free_disk_gb"]) >= 15.0, "gui_delivery.resource_gate.min_free_disk_gb must be >= 15.0")
    _req(0 < float(rg["max_load1"]) <= 20.0, "gui_delivery.resource_gate.max_load1 must be 0..20")
    ib = gd["io_budget"]
    for k in ("max_reads", "max_writes", "max_network_calls", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"gui_delivery.io_budget.{k} must be an integer >= 1")


def _validate_decision_and_training(c):
    dl = c["decision_llm"]
    _req(isinstance(dl.get("enabled"), bool), "decision_llm.enabled must be true or false")
    _req(dl.get("adapter") in ("container", "darwin", "linux"), "decision_llm.adapter must be container, darwin or linux")
    _req(isinstance(dl.get("shadow_mode"), bool), "decision_llm.shadow_mode must be true or false")
    dw = dl["darwin"]
    _req(dw.get("host") in LOOPBACK, "decision_llm.darwin.host must be a loopback address")
    _req(isinstance(dw.get("port"), int) and 1024 <= dw["port"] <= 65535, "decision_llm.darwin.port must be 1024..65535")
    _req(isinstance(dw.get("context_size"), int) and 512 <= dw["context_size"] <= 16384, "decision_llm.darwin.context_size must be 512..16384")
    _req(isinstance(dw.get("timeout_s"), (int, float)) and 1 <= float(dw["timeout_s"]) <= 120, "decision_llm.darwin.timeout_s must be 1..120")
    rg = dl["resource_gate"]
    _req(float(rg["min_reclaimable_gib"]) >= 10.0, "decision_llm.resource_gate.min_reclaimable_gib must be >= 10.0")
    _req(0 <= float(rg["max_swap_mb"]) <= 512.0, "decision_llm.resource_gate.max_swap_mb must be 0..512")
    _req(float(rg["min_free_disk_gb"]) >= 15.0, "decision_llm.resource_gate.min_free_disk_gb must be >= 15.0")
    _req(0 < float(rg["max_load1"]) <= 20.0, "decision_llm.resource_gate.max_load1 must be 0..20")
    ib = dl["io_budget"]
    for k in ("max_reads", "max_writes", "max_network_calls", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"decision_llm.io_budget.{k} must be an integer >= 1")
    tr = c["training"]
    _req(tr.get("adapter") in ("fake", "colab_cli"), "training.adapter must be fake or colab_cli")
    _req(isinstance(tr.get("enabled"), bool), "training.enabled must be true or false")
    co = tr["colab"]
    _req(co.get("auth_mode") in ("oauth2", "adc"), "training.colab.auth_mode must be oauth2 or adc")
    _req(co.get("gpu") in ("A100", "L4", "T4"), "training.colab.gpu must be A100, L4 or T4")
    _req(float(co["monthly_budget_cap_units"]) > 0, "training.colab.monthly_budget_cap_units must be > 0")
    _req(float(co["per_run_budget_cap_units"]) > 0, "training.colab.per_run_budget_cap_units must be > 0")


def _validate_gui_orchestrator(c):
    go = c["gui_orchestrator"]
    _req(isinstance(go.get("enabled"), bool), "gui_orchestrator.enabled must be true or false")
    _req(isinstance(go.get("shadow_mode"), bool), "gui_orchestrator.shadow_mode must be true or false")
    _req(isinstance(go.get("advisory_mode"), bool), "gui_orchestrator.advisory_mode must be true or false")
    athr = go.get("advisory_agreement_threshold")
    _req(athr is None or 0.0 <= float(athr) <= 1.0,
         "gui_orchestrator.advisory_agreement_threshold must be None or 0..1")
    rt = go["retry"]
    _req(type(rt.get("initial_s")) is int and rt["initial_s"] >= 1, "gui_orchestrator.retry.initial_s must be integer >= 1")
    _req(float(rt["backoff"]) >= 1.0, "gui_orchestrator.retry.backoff must be >= 1.0")
    _req(type(rt.get("max_interval_s")) is int and rt["max_interval_s"] >= rt["initial_s"],
         "gui_orchestrator.retry.max_interval_s must be >= initial_s")
    _req(type(rt.get("max_attempts")) is int and 1 <= rt["max_attempts"] <= 10,
         "gui_orchestrator.retry.max_attempts must be 1..10")
    _req(type(go.get("activity_timeout_s")) is int and go["activity_timeout_s"] >= 1,
         "gui_orchestrator.activity_timeout_s must be integer >= 1")
    ib = go["io_budget"]
    for k in ("max_reads", "max_writes", "max_network_calls", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"gui_orchestrator.io_budget.{k} must be an integer >= 1")
    vf = go["verify"]
    _req(float(vf["min_coverage_pct"]) >= 85.0, "gui_orchestrator.verify.min_coverage_pct must be >= 85.0")
    _req(type(vf.get("max_rework_rounds")) is int and 1 <= vf["max_rework_rounds"] <= 10,
         "gui_orchestrator.verify.max_rework_rounds must be 1..10")
    vib = vf["io_budget"]
    for k in ("max_reads", "max_writes", "max_network_calls", "max_latency_ms"):
        _req(type(vib.get(k)) is int and vib[k] >= 1, f"gui_orchestrator.verify.io_budget.{k} must be an integer >= 1")


def _validate_decision_pipeline(c):
    dp = c["decision_pipeline"]
    _req(isinstance(dp.get("enabled"), bool), "decision_pipeline.enabled must be true or false")
    ch = dp["chain"]
    _req(isinstance(ch.get("compressed"), bool), "decision_pipeline.chain.compressed must be true or false")
    _req(type(ch.get("max_failure_summary_chars")) is int and 64 <= ch["max_failure_summary_chars"] <= 2000,
         "decision_pipeline.chain.max_failure_summary_chars must be 64..2000")
    _req(isinstance(dp["area"].get("areas"), list) and len(dp["area"]["areas"]) == 5,
         "decision_pipeline.area.areas must contain all 5 knowledge areas")
    cm = dp["colab_masking"]
    _req(isinstance(cm.get("runtime"), str) and bool(cm["runtime"]),
         "decision_pipeline.colab_masking.runtime must be set")
    _req(0.0 < float(cm["audit_sample_rate_default"]) <= float(cm["audit_sample_rate_high_risk"]) <= 1.0,
         "decision_pipeline.colab_masking audit sample rates must satisfy 0 < default <= high_risk <= 1")
    mm = dp["mistake_memory"]
    _req(isinstance(mm.get("enabled"), bool), "decision_pipeline.mistake_memory.enabled must be true or false")
    _req(type(mm.get("top_k")) is int and 1 <= mm["top_k"] <= 20, "decision_pipeline.mistake_memory.top_k must be 1..20")
    _req(type(mm.get("max_lesson_chars")) is int and 32 <= mm["max_lesson_chars"] <= 1000,
         "decision_pipeline.mistake_memory.max_lesson_chars must be 32..1000")
    se = dp["stratified_eval"]
    thr = se.get("per_area_regression_threshold_pct")
    _req(thr is None or float(thr) >= 0.0,
         "decision_pipeline.stratified_eval.per_area_regression_threshold_pct must be None or >= 0")
    _req(0.0 <= float(se["min_change_request_recall"]) <= 1.0,
         "decision_pipeline.stratified_eval.min_change_request_recall must be 0..1")
    _req(type(se.get("self_consistency_rounds")) is int and 1 <= se["self_consistency_rounds"] <= 15,
         "decision_pipeline.stratified_eval.self_consistency_rounds must be 1..15")
    for sub_name in ("chain", "labelling", "area", "colab_masking", "mistake_memory", "stratified_eval"):
        ib = dp[sub_name]["io_budget"]
        for k in ("max_reads", "max_writes", "max_latency_ms"):
            _req(type(ib.get(k)) is int and ib[k] >= 1, f"decision_pipeline.{sub_name}.io_budget.{k} must be an integer >= 1")
        _req(type(ib.get("max_network_calls")) is int and ib["max_network_calls"] >= 0,
             f"decision_pipeline.{sub_name}.io_budget.max_network_calls must be an integer >= 0")


def _validate_arena(c):
    ar = c["arena"]
    _req(isinstance(ar.get("live_only"), bool), "arena.live_only must be true or false")
    _req(type(ar.get("stale_running_after_s")) is int and ar["stale_running_after_s"] >= 60,
         "arena.stale_running_after_s must be integer >= 60")
    _req(type(ar.get("github_limit")) is int and 1 <= ar["github_limit"] <= 100,
         "arena.github_limit must be 1..100")
    ib = ar["io_budget"]
    for k in ("max_reads", "max_network_calls", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"arena.io_budget.{k} must be an integer >= 1")
    _req(type(ib.get("max_writes")) is int and ib["max_writes"] == 0, "arena.io_budget.max_writes must be 0")


def _validate_anonymization(c):
    an = c["anonymization"]
    _req(isinstance(an.get("enabled"), bool), "anonymization.enabled must be true or false")
    _req(isinstance(an.get("on_premise_only"), bool) and an["on_premise_only"] is True,
         "anonymization.on_premise_only must stay true")
    _req(an.get("timestamp_granularity") in ("date", "month"),
         "anonymization.timestamp_granularity must be date or month")
    _req(type(an.get("count_bucket_size")) is int and an["count_bucket_size"] >= 1,
         "anonymization.count_bucket_size must be integer >= 1")
    _req(type(an.get("min_k_anonymity")) is int and an["min_k_anonymity"] >= 1,
         "anonymization.min_k_anonymity must be integer >= 1")
    _req(isinstance(an.get("allowlist_fields"), list) and len(an["allowlist_fields"]) >= 1,
         "anonymization.allowlist_fields must be non-empty list")
    ib = an["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"anonymization.io_budget.{k} must be integer >= 1")
    _req(type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
         "anonymization.io_budget.max_network_calls must be 0")


def _validate_export_manifest(c):
    em = c["export_manifest"]
    _req(isinstance(em.get("enabled"), bool), "export_manifest.enabled must be true or false")
    _req(isinstance(em.get("require_second_approver"), bool),
         "export_manifest.require_second_approver must be true or false")
    _req(isinstance(em.get("key_version"), str) and bool(em["key_version"].strip()),
         "export_manifest.key_version must be non-empty string")
    _req(isinstance(em.get("manifest_filename"), str) and bool(em["manifest_filename"].strip())
         and "/" not in em["manifest_filename"],
         "export_manifest.manifest_filename must be a bare filename")
    ib = em["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"export_manifest.io_budget.{k} must be integer >= 1")
    _req(type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
         "export_manifest.io_budget.max_network_calls must be 0")


_STRONG_RUNTIME_AUTH_METHODS = frozenset({"oauth2_mfa", "hardware_key_mfa", "oidc_pkce_mfa", "webauthn_mfa"})
_REGION_ID_RE = re.compile(r"^[a-z]{2,6}-[a-z0-9-]+-[0-9]{1,2}$")


def _validate_runtime_sovereignty(c):
    rs = c["runtime_sovereignty"]
    _req(isinstance(rs.get("enabled"), bool), "runtime_sovereignty.enabled must be true or false")
    _req(isinstance(rs.get("enforce_on_training"), bool),
         "runtime_sovereignty.enforce_on_training must be true or false")
    _req(rs.get("require_dedicated_runtime") is True,
         "runtime_sovereignty.require_dedicated_runtime must stay true")
    _req(isinstance(rs.get("dedicated_project_id"), str)
         and NAME_RE.match(rs["dedicated_project_id"].strip()) is not None,
         "runtime_sovereignty.dedicated_project_id must be a safe non-empty project identifier")
    regs = rs.get("approved_regions")
    _req(isinstance(regs, list) and len(regs) >= 1
         and all(isinstance(r, str) and _REGION_ID_RE.match(r.strip()) is not None for r in regs),
         "runtime_sovereignty.approved_regions must be a non-empty list of valid region identifiers")
    _req(rs.get("required_sharing") == "owner_only",
         "runtime_sovereignty.required_sharing must be owner_only")
    owners = rs.get("allowed_owner_principals")
    _req(isinstance(owners, list) and len(owners) >= 1
         and all(isinstance(p, str) and NAME_RE.match(p.strip()) is not None for p in owners),
         "runtime_sovereignty.allowed_owner_principals must be a non-empty list of safe principal identifiers")
    _req(rs.get("require_mfa") is True, "runtime_sovereignty.require_mfa must stay true")
    methods = rs.get("allowed_auth_methods")
    _req(isinstance(methods, list) and len(methods) >= 1
         and all(isinstance(m, str) and m in _STRONG_RUNTIME_AUTH_METHODS for m in methods),
         "runtime_sovereignty.allowed_auth_methods must contain only strong MFA authentication methods")
    _req(type(rs.get("max_principals")) is int and rs["max_principals"] == 1,
         "runtime_sovereignty.max_principals must be 1 for owner-only access")
    ib = rs["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"runtime_sovereignty.io_budget.{k} must be integer >= 1")
    _req(type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
         "runtime_sovereignty.io_budget.max_network_calls must be 0")


def _validate_runtime_teardown(c):
    rt = c["runtime_teardown"]
    _req(isinstance(rt.get("enabled"), bool), "runtime_teardown.enabled must be true or false")
    _req(rt.get("require_zero_remaining_files") is True,
         "runtime_teardown.require_zero_remaining_files must stay true")
    _req(type(rt.get("overwrite_passes")) is int and 1 <= rt["overwrite_passes"] <= 5,
         "runtime_teardown.overwrite_passes must be integer 1..5")
    _req(type(rt.get("activity_timeout_s")) is int and 10 <= rt["activity_timeout_s"] <= 3600,
         "runtime_teardown.activity_timeout_s must be integer 10..3600")
    _req(type(rt.get("retry_max_attempts")) is int and 1 <= rt["retry_max_attempts"] <= 10,
         "runtime_teardown.retry_max_attempts must be integer 1..10")
    for pk in ("staging_root", "evidence_dir", "audit_log"):
        _req(isinstance(rt.get(pk), str) and bool(rt[pk].strip()),
             f"runtime_teardown.{pk} must be a non-empty path string")
    ib = rt["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"runtime_teardown.io_budget.{k} must be integer >= 1")
    _req(type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
         "runtime_teardown.io_budget.max_network_calls must be 0")


def _validate_sovereignty_audit(c):
    sa = c["sovereignty_audit"]
    _req(sa.get("enabled") is True, "sovereignty_audit.enabled must stay true for AAA data sovereignty")
    _req(isinstance(sa.get("store_file"), str) and bool(sa["store_file"].strip()),
         "sovereignty_audit.store_file must be a non-empty path string")
    _req(type(sa.get("retention_days")) is int and 30 <= sa["retention_days"] <= 3650,
         "sovereignty_audit.retention_days must be integer 30..3650")
    _req(type(sa.get("max_query_limit")) is int and 1 <= sa["max_query_limit"] <= 1000,
         "sovereignty_audit.max_query_limit must be integer 1..1000")
    req_steps = sa.get("required_steps")
    _req(isinstance(req_steps, list) and req_steps == ["access", "upload", "download", "teardown"],
         "sovereignty_audit.required_steps must equal ['access', 'upload', 'download', 'teardown']")
    ib = sa["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"sovereignty_audit.io_budget.{k} must be integer >= 1")
    _req(type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
         "sovereignty_audit.io_budget.max_network_calls must be 0")


def _validate_on_prem_training(c):
    opt = c["on_prem_training"]
    _req(opt.get("enabled") is True, "on_prem_training.enabled must stay true for DM-SOV evaluation")
    _req(isinstance(opt.get("allow_install"), bool), "on_prem_training.allow_install must be true or false")
    status = opt.get("owner_approval_status")
    _req(
        status in ("pending_owner_decision", "approved_by_owner", "rejected_by_owner"),
        "on_prem_training.owner_approval_status must be pending_owner_decision, approved_by_owner, or rejected_by_owner",
    )
    _req(
        not opt["allow_install"] or status == "approved_by_owner",
        "on_prem_training.allow_install requires owner_approval_status == 'approved_by_owner'",
    )
    mp = opt.get("max_payback_months")
    _req(
        type(mp) in (int, float) and 1.0 <= float(mp) <= 120.0,
        "on_prem_training.max_payback_months must be a number in 1.0..120.0",
    )
    vh = opt.get("min_vram_headroom_gib")
    _req(
        type(vh) in (int, float) and 0.5 <= float(vh) <= 64.0,
        "on_prem_training.min_vram_headroom_gib must be a number in 0.5..64.0",
    )
    for pk in ("study_doc", "proposals_dir", "audit_log"):
        _req(isinstance(opt.get(pk), str) and bool(opt[pk].strip()), f"on_prem_training.{pk} must be a non-empty path string")
    ib = opt["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"on_prem_training.io_budget.{k} must be integer >= 1")
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "on_prem_training.io_budget.max_network_calls must be 0",
    )


_REQUIRED_CLOUD_EVIDENCE_CONTROLS = [
    "secret_file_exclusion",
    "exact_uploaded_file_list",
    "transport_security",
    "runtime_teardown",
    "no_data_left_behind",
    "owner_only_access",
]


def _validate_cloud_anonymization_evidence(c):
    cae = c["cloud_anonymization_evidence"]
    _req(
        cae.get("enabled") is True,
        "cloud_anonymization_evidence.enabled must stay true for DM-SOV evidence governance",
    )
    _req(
        cae.get("allow_unproven_article_claims") is False,
        "cloud_anonymization_evidence.allow_unproven_article_claims must stay false",
    )
    _req(
        isinstance(cae.get("required_controls"), list)
        and cae["required_controls"] == _REQUIRED_CLOUD_EVIDENCE_CONTROLS,
        "cloud_anonymization_evidence.required_controls must equal the 6 canonical DM-SOV 8/14 controls",
    )
    for pk in ("evidence_doc", "packs_dir", "audit_log"):
        _req(
            isinstance(cae.get(pk), str) and bool(cae[pk].strip()),
            f"cloud_anonymization_evidence.{pk} must be a non-empty path string",
        )
    ib = cae["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(
            type(ib.get(k)) is int and ib[k] >= 1,
            f"cloud_anonymization_evidence.io_budget.{k} must be integer >= 1",
        )
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "cloud_anonymization_evidence.io_budget.max_network_calls must be 0",
    )


_PARTITION_CODE_RE = re.compile(r"^[A-Z]{2,8}$")


def _validate_federated_aggregation(c):
    fa = c["federated_aggregation"]
    _req(
        fa.get("enabled") is True,
        "federated_aggregation.enabled must stay true for DM-SOV 10/14 prototype governance",
    )
    _req(
        fa.get("simulation_only") is True,
        "federated_aggregation.simulation_only must stay true (simulation only)",
    )
    _req(
        fa.get("synthetic_data_only") is True,
        "federated_aggregation.synthetic_data_only must stay true (synthetic data only)",
    )
    parts = fa.get("allowed_partitions")
    _req(
        isinstance(parts, list)
        and len(parts) >= 2
        and len(set(parts)) == len(parts)
        and all(isinstance(p, str) and bool(_PARTITION_CODE_RE.match(p)) for p in parts),
        "federated_aggregation.allowed_partitions must contain >= 2 distinct uppercase partition codes",
    )
    min_p = fa.get("min_partitions")
    max_p = fa.get("max_partitions")
    _req(
        type(min_p) is int and type(max_p) is int and 2 <= min_p <= len(parts) and min_p <= max_p <= 32,
        "federated_aggregation.min_partitions must be 2..len(allowed_partitions) and <= max_partitions",
    )
    _req(
        type(fa.get("max_lora_rank")) is int and 1 <= fa["max_lora_rank"] <= 64,
        "federated_aggregation.max_lora_rank must be integer 1..64",
    )
    _req(
        type(fa.get("max_tensor_elements")) is int and 1 <= fa["max_tensor_elements"] <= 1048576,
        "federated_aggregation.max_tensor_elements must be integer 1..1048576",
    )
    _req(
        type(fa.get("max_synthetic_records_per_partition")) is int
        and 1 <= fa["max_synthetic_records_per_partition"] <= 10000,
        "federated_aggregation.max_synthetic_records_per_partition must be integer 1..10000",
    )
    _req(
        type(fa.get("max_memory_bytes")) is int and 65536 <= fa["max_memory_bytes"] <= 256 * 1024 * 1024,
        "federated_aggregation.max_memory_bytes must be integer 65536..268435456",
    )
    for pk in ("study_doc", "runs_dir", "audit_log"):
        _req(
            isinstance(fa.get(pk), str) and bool(fa[pk].strip()),
            f"federated_aggregation.{pk} must be a non-empty path string",
        )
    ib = fa["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(
            type(ib.get(k)) is int and ib[k] >= 1,
            f"federated_aggregation.io_budget.{k} must be integer >= 1",
        )
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "federated_aggregation.io_budget.max_network_calls must be 0",
    )


_ISO_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_CANONICAL_SYNC_MODES = frozenset({"synchronous", "sync_quorum"})


def _validate_in_country_replication(c):
    icr = c["in_country_replication"]
    _req(
        icr.get("enabled") is True,
        "in_country_replication.enabled must stay true for DM-SOV 11/14 governance",
    )
    _req(
        icr.get("require_synchronous_mode") is True,
        "in_country_replication.require_synchronous_mode must stay true",
    )
    _req(
        icr.get("forbid_cross_country_raw_replication") is True,
        "in_country_replication.forbid_cross_country_raw_replication must stay true",
    )
    modes = icr.get("allowed_replication_modes")
    _req(
        isinstance(modes, list)
        and len(modes) >= 1
        and all(isinstance(m, str) and m in _CANONICAL_SYNC_MODES for m in modes),
        "in_country_replication.allowed_replication_modes must be a non-empty subset of synchronous modes",
    )
    _req(
        type(icr.get("max_sync_lag_ms")) is int and 0 <= icr["max_sync_lag_ms"] <= 5000,
        "in_country_replication.max_sync_lag_ms must be integer 0..5000",
    )
    pairs = icr.get("country_pairs")
    _req(
        isinstance(pairs, list) and len(pairs) >= 1,
        "in_country_replication.country_pairs must be a non-empty list of active-active country pairs",
    )
    seen_countries: set[str] = set()
    seen_nodes: set[str] = set()
    seen_zones: set[str] = set()
    for pair in pairs:
        _req(isinstance(pair, dict), "in_country_replication.country_pairs entries must be mappings")
        cc = str(pair.get("country") or "").strip()
        _req(
            bool(_ISO_COUNTRY_RE.match(cc)) and cc not in seen_countries,
            "in_country_replication.country_pairs requires distinct 2-letter uppercase ISO country codes",
        )
        seen_countries.add(cc)
        az = pair.get("allowed_zones")
        _req(
            isinstance(az, list)
            and len(az) >= 2
            and len(set(az)) == len(az)
            and all(isinstance(z, str) and _REGION_ID_RE.match(z.strip()) is not None for z in az)
            and seen_zones.isdisjoint(az),
            f"in_country_replication.country_pairs[{cc}] allowed_zones must contain >= 2 distinct country-exclusive zones",
        )
        seen_zones.update(az)
        sa = pair.get("site_a")
        sb = pair.get("site_b")
        _req(
            isinstance(sa, dict) and isinstance(sb, dict),
            f"in_country_replication.country_pairs[{cc}] requires site_a and site_b mappings",
        )
        for sk, site in (("site_a", sa), ("site_b", sb)):
            nid = str(site.get("node_id") or "").strip()
            sc = str(site.get("country") or "").strip()
            sz = str(site.get("zone") or "").strip()
            _req(
                NAME_RE.match(nid) is not None and nid not in seen_nodes,
                f"in_country_replication.country_pairs[{cc}].{sk}.node_id must be a unique safe identifier",
            )
            seen_nodes.add(nid)
            _req(
                sc == cc,
                f"in_country_replication.country_pairs[{cc}].{sk}.country must stay inside country {cc!r}",
            )
            _req(
                sz in az,
                f"in_country_replication.country_pairs[{cc}].{sk}.zone must be in allowed_zones for {cc!r}",
            )
        _req(
            str(sa["zone"]).strip() != str(sb["zone"]).strip(),
            f"in_country_replication.country_pairs[{cc}] site_a and site_b must reside in distinct active-active zones",
        )
    for pk in ("study_doc", "evidence_dir", "audit_log"):
        _req(
            isinstance(icr.get(pk), str) and bool(icr[pk].strip()),
            f"in_country_replication.{pk} must be a non-empty path string",
        )
    ib = icr["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(
            type(ib.get(k)) is int and ib[k] >= 1,
            f"in_country_replication.io_budget.{k} must be integer >= 1",
        )
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "in_country_replication.io_budget.max_network_calls must be 0",
    )


def _validate_federated_two_country_design(c):
    fd = c["federated_two_country_design"]
    _req(
        fd.get("enabled") is True,
        "federated_two_country_design.enabled must stay true for DM-SOV 9/14 governance",
    )
    _req(
        fd.get("roadmap_only") is True,
        "federated_two_country_design.roadmap_only must stay true (marked roadmap, nothing claimed as running)",
    )
    _req(
        fd.get("forbid_running_claims") is True,
        "federated_two_country_design.forbid_running_claims must stay true",
    )
    _req(
        isinstance(fd.get("deployment_stop_order_active"), bool),
        "federated_two_country_design.deployment_stop_order_active must be true or false",
    )
    _req(
        isinstance(fd.get("allow_live_deployment"), bool),
        "federated_two_country_design.allow_live_deployment must be true or false",
    )
    _req(
        not fd["allow_live_deployment"] or fd["deployment_stop_order_active"] is False,
        "federated_two_country_design.allow_live_deployment cannot be true while deployment_stop_order_active is true",
    )
    _req(
        isinstance(fd.get("base_model_id"), str) and bool(fd["base_model_id"].strip()),
        "federated_two_country_design.base_model_id must be a non-empty model identifier",
    )
    countries = fd.get("countries")
    _req(
        isinstance(countries, list)
        and len(countries) >= 2
        and len(set(countries)) == len(countries)
        and all(isinstance(cc, str) and bool(_ISO_COUNTRY_RE.match(cc)) for cc in countries),
        "federated_two_country_design.countries must contain >= 2 distinct 2-letter uppercase ISO country codes",
    )
    for pk in ("design_doc", "packs_dir", "audit_log"):
        _req(
            isinstance(fd.get(pk), str) and bool(fd[pk].strip()),
            f"federated_two_country_design.{pk} must be a non-empty path string",
        )
    ib = fd["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(
            type(ib.get(k)) is int and ib[k] >= 1,
            f"federated_two_country_design.io_budget.{k} must be integer >= 1",
        )
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "federated_two_country_design.io_budget.max_network_calls must be 0",
    )


def _validate_article_polish_gate(c):
    ap = c["article_polish_gate"]
    _req(
        ap.get("enabled") is True,
        "article_polish_gate.enabled must stay true for DM-SOV 14/14 governance",
    )
    _req(
        ap.get("forbid_dates_and_times") is True,
        "article_polish_gate.forbid_dates_and_times must stay true",
    )
    _req(
        ap.get("forbid_unproven_done_claims") is True,
        "article_polish_gate.forbid_unproven_done_claims must stay true",
    )
    _req(
        ap.get("require_bidirectional_companion_links") is True,
        "article_polish_gate.require_bidirectional_companion_links must stay true",
    )
    for bk in ("publication_stop_order_active", "allow_live_publication", "allow_chief_dispatch"):
        _req(isinstance(ap.get(bk), bool), f"article_polish_gate.{bk} must be true or false")
    _req(
        not ap["allow_live_publication"] or ap["publication_stop_order_active"] is False,
        "article_polish_gate.allow_live_publication cannot be true while publication_stop_order_active is true",
    )
    _req(
        not ap["allow_chief_dispatch"] or ap["publication_stop_order_active"] is False,
        "article_polish_gate.allow_chief_dispatch cannot be true while publication_stop_order_active is true",
    )
    _req(
        type(ap.get("max_caption_words")) is int and 5 <= ap["max_caption_words"] <= 50,
        "article_polish_gate.max_caption_words must be integer 5..50",
    )
    _req(
        type(ap.get("max_caption_chars")) is int and 40 <= ap["max_caption_chars"] <= 300,
        "article_polish_gate.max_caption_chars must be integer 40..300",
    )
    _req(
        type(ap.get("min_key_takeaways")) is int and 1 <= ap["min_key_takeaways"] <= 10,
        "article_polish_gate.min_key_takeaways must be integer 1..10",
    )
    for pk in ("polish_doc", "reports_dir", "audit_log"):
        _req(
            isinstance(ap.get(pk), str) and bool(ap[pk].strip()),
            f"article_polish_gate.{pk} must be a non-empty path string",
        )
    ib = ap["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(
            type(ib.get(k)) is int and ib[k] >= 1,
            f"article_polish_gate.io_budget.{k} must be integer >= 1",
        )
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "article_polish_gate.io_budget.max_network_calls must be 0",
    )


def _validate_rex_stack_blueprint(c):
    rb = c["rex_stack_blueprint"]
    _req(rb.get("enabled") is True, "rex_stack_blueprint.enabled must stay true for ORCH-79 governance")
    _req(rb.get("docs_only") is True, "rex_stack_blueprint.docs_only must stay true")
    _req(
        rb.get("allow_open_firewall_ports") is False,
        "rex_stack_blueprint.allow_open_firewall_ports must stay false (zero open firewall ports)",
    )
    _req(
        rb.get("require_owner_approval_for_install") is True,
        "rex_stack_blueprint.require_owner_approval_for_install must stay true",
    )
    _req(
        isinstance(rb.get("allow_install_execution"), bool),
        "rex_stack_blueprint.allow_install_execution must be true or false",
    )
    _req(
        rb.get("install_loop_started") is False,
        "rex_stack_blueprint.install_loop_started must stay false until owner approves D1-D5",
    )
    _req(
        rb.get("validation_slice_name") == "Chatlon",
        "rex_stack_blueprint.validation_slice_name must be 'Chatlon'",
    )
    _req(
        rb.get("validation_stack") == "java25-springboot-postgresql",
        "rex_stack_blueprint.validation_stack must be 'java25-springboot-postgresql'",
    )
    _req(
        rb.get("decisions_required") == ["D1", "D2", "D3", "D4", "D5"],
        "rex_stack_blueprint.decisions_required must be ['D1', 'D2', 'D3', 'D4', 'D5']",
    )
    for pk in ("blueprint_dir", "packs_dir", "audit_log"):
        _req(
            isinstance(rb.get(pk), str) and bool(rb[pk].strip()),
            f"rex_stack_blueprint.{pk} must be a non-empty path string",
        )
    ib = rb["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(
            type(ib.get(k)) is int and ib[k] >= 1,
            f"rex_stack_blueprint.io_budget.{k} must be integer >= 1",
        )
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "rex_stack_blueprint.io_budget.max_network_calls must be 0",
    )


def _validate_namespace_routing_migration(c):
    nm = c["namespace_routing_migration"]
    _req(
        nm.get("enabled") is True,
        "namespace_routing_migration.enabled must stay true for ORCH-81 (ADR-027)",
    )
    _req(
        nm.get("agentops_read_only_archive") is True,
        "namespace_routing_migration.agentops_read_only_archive must stay true (owner 24 Dec 07:53)",
    )
    _req(
        nm.get("enforce_readable_workflow_ids") is True,
        "namespace_routing_migration.enforce_readable_workflow_ids must stay true",
    )
    arch_ns = nm.get("archive_namespace")
    _req(
        isinstance(arch_ns, str) and bool(_VALID_TEMPORAL_NS_RE.match(arch_ns)),
        "namespace_routing_migration.archive_namespace must be a valid Temporal namespace",
    )
    fam_ns = nm.get("family_namespaces")
    _req(
        isinstance(fam_ns, dict) and len(fam_ns) >= 2,
        "namespace_routing_migration.family_namespaces must be a non-empty mapping",
    )
    for fam, target_ns in fam_ns.items():
        _req(
            isinstance(fam, str)
            and bool(fam.strip())
            and isinstance(target_ns, str)
            and bool(_VALID_TEMPORAL_NS_RE.match(target_ns))
            and target_ns != arch_ns,
            f"namespace_routing_migration.family_namespaces[{fam!r}] must be a valid dedicated namespace distinct from archive_namespace",
        )
    for pk in ("ledger_dir", "audit_log"):
        _req(
            isinstance(nm.get(pk), str) and bool(nm[pk].strip()),
            f"namespace_routing_migration.{pk} must be a non-empty path string",
        )
    ib = nm["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(
            type(ib.get(k)) is int and ib[k] >= 1,
            f"namespace_routing_migration.io_budget.{k} must be integer >= 1",
        )
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "namespace_routing_migration.io_budget.max_network_calls must be 0",
    )


def _validate_vm_dispatch_routing(c):
    vdr = c["vm_dispatch_routing"]
    _req(
        vdr.get("enabled") is True,
        "vm_dispatch_routing.enabled must stay true for ORCH-82 governance",
    )
    slug_re = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
    for sk in ("use_case_slug", "feature_set_slug", "feature_slug"):
        _req(
            isinstance(vdr.get(sk), str) and bool(slug_re.match(vdr[sk])),
            f"vm_dispatch_routing.{sk} must be a lowercase hyphenated business slug",
        )
    _req(
        isinstance(vdr.get("mvp_slug"), str) and bool(re.match(r"^mvp-[1-9][0-9]*$", vdr["mvp_slug"])),
        "vm_dispatch_routing.mvp_slug must match 'mvp-<N>'",
    )
    _req(
        isinstance(vdr.get("version_slug"), str) and bool(re.match(r"^v[0-9]{2,3}$", vdr["version_slug"])),
        "vm_dispatch_routing.version_slug must match 'vNN'",
    )
    for pk in ("receipts_dir", "audit_log"):
        _req(
            isinstance(vdr.get(pk), str) and bool(vdr[pk].strip()),
            f"vm_dispatch_routing.{pk} must be a non-empty path string",
        )
    ib = vdr["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(
            type(ib.get(k)) is int and ib[k] >= 1,
            f"vm_dispatch_routing.io_budget.{k} must be integer >= 1",
        )
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "vm_dispatch_routing.io_budget.max_network_calls must be 0",
    )


def _validate_vm_task_intake(c):
    vti = c["vm_task_intake"]
    _req(
        type(vti.get("enabled")) is bool,
        "vm_task_intake.enabled must be a boolean",
    )
    _req(
        vti.get("require_el_approval") is True,
        "vm_task_intake.require_el_approval must stay true for ORCH-84 EL validation gate",
    )
    cli_path = vti.get("gemini_cli_path")
    _req(
        isinstance(cli_path, str)
        and cli_path.startswith("/")
        and " " not in cli_path.strip()
        and not cli_path.startswith("/Users/"),
        "vm_task_intake.gemini_cli_path must be an absolute Linux VM executable path without spaces",
    )
    for pk in ("drafts_dir", "orders_dir", "audit_log"):
        _req(
            isinstance(vti.get(pk), str) and bool(vti[pk].strip()),
            f"vm_task_intake.{pk} must be a non-empty path string",
        )
    _req(
        type(vti.get("approval_wait_timeout_s")) is int and vti["approval_wait_timeout_s"] >= 1,
        "vm_task_intake.approval_wait_timeout_s must be integer >= 1",
    )
    ib = vti["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(
            type(ib.get(k)) is int and ib[k] >= 1,
            f"vm_task_intake.io_budget.{k} must be integer >= 1",
        )
    _req(
        type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
        "vm_task_intake.io_budget.max_network_calls must be 0",
    )


def _validate_subagent_sweep(c):
    sw = c["subagent_sweep"]
    _req(isinstance(sw.get("enabled"), bool), "subagent_sweep.enabled must be true or false")
    _req(type(sw.get("stall_minutes")) is int and sw["stall_minutes"] >= 1,
         "subagent_sweep.stall_minutes must be integer >= 1")
    _req(type(sw.get("repeated_error_threshold")) is int and sw["repeated_error_threshold"] >= 2,
         "subagent_sweep.repeated_error_threshold must be integer >= 2")
    _req(type(sw.get("tail_bytes")) is int and sw["tail_bytes"] >= 1024,
         "subagent_sweep.tail_bytes must be integer >= 1024")
    _req(type(sw.get("max_tail_lines")) is int and 1 <= sw["max_tail_lines"] <= 5000,
         "subagent_sweep.max_tail_lines must be 1..5000")
    ib = sw["io_budget"]
    for k in ("max_reads", "max_writes", "max_latency_ms"):
        _req(type(ib.get(k)) is int and ib[k] >= 1, f"subagent_sweep.io_budget.{k} must be integer >= 1")
    _req(type(ib.get("max_network_calls")) is int and ib["max_network_calls"] == 0,
         "subagent_sweep.io_budget.max_network_calls must be 0")


def is_live(c, chief) -> bool:
    """True only for a family whose repo is enabled AND live (every other family stays dry run)."""
    return str(chief or "").upper() in live_families(c)


def live_families(c) -> set:
    return {str(r.get("chief") or r["slug"]).upper() for r in c["repos"] if r.get("enabled") and r.get("live")}


def _req(cond, msg):
    if not cond:
        raise ConfigError(msg)


def _loopback_url(u):
    import urllib.parse
    p = urllib.parse.urlparse(str(u))
    return p.scheme in ("http", "https") and p.hostname in LOOPBACK


def check_intake_queue(q, c=None) -> str:
    """The intake queue guard (like the steward's): never a chief queue, never security-cve / release / janitor, never a
    queue served by a long-running worker."""
    q = str(q or "")
    if not NAME_RE.match(q):
        raise ConfigError(f"intake queue {q!r} is not a safe queue name")
    if q in INTAKE_FORBIDDEN_QUEUES or q.startswith(INTAKE_FORBIDDEN_PREFIXES):
        raise ConfigError(f"intake queue {q!r} is a chief, security-cve, release or janitor queue; refusing")
    if c is not None and q in live_queues(c):
        raise ConfigError(f"intake queue {q!r} is a live queue served by another worker; refusing")
    return q


def _validate_intake(c):
    i = c["intake"]
    check_intake_queue(i["queue"], c)
    _req(isinstance(i["dry_run"], bool), "intake.dry_run must be true or false")
    _req(i["handoff"]["mode"] in ("record", "child", "start", "chief_enqueue"), "intake.handoff.mode must be record, child, start or chief_enqueue")
    mi = i["poll"]["max_items"]
    _req(isinstance(mi, int) and not isinstance(mi, bool) and 1 <= mi <= 1000, "intake.poll.max_items must be an integer 1..1000")
    _req(i.get("colocate_on") is None or (isinstance(i["colocate_on"], str) and i["colocate_on"].startswith("chief-")),
         "intake.colocate_on must be empty or a chief-* worker queue")
    h = i["http"]
    # Inside the intake container the listener binds all interfaces of the container's own network namespace; compose
    # publishes it on 127.0.0.1 of the host only (deploy/intake/compose.yaml). Everywhere else: loopback only.
    _req(h["host"] in LOOPBACK or (h.get("in_container") is True and h["host"] == "0.0.0.0"),
         "intake.http.host must be a loopback address (0.0.0.0 only with intake.http.in_container)")
    _req(isinstance(h["port"], int) and 1024 <= h["port"] <= 65535, "intake.http.port must be 1024..65535")
    _req(h["port"] != c["web"]["port"], "intake.http.port must differ from web.port")
    _req(isinstance(h["max_body"], int) and 1024 <= h["max_body"] <= 4 * 1024 * 1024, "intake.http.max_body must be 1 KiB..4 MiB")
    hc = i["http_client"]
    _req(isinstance(hc["max_retries"], int) and 0 <= hc["max_retries"] <= 10, "intake.http_client.max_retries must be 0..10")
    _req(0 < float(hc["backoff_base_s"]) <= float(hc["backoff_max_s"]) <= 600, "intake.http_client backoff: 0 < base <= max <= 600")
    _req(isinstance(i["plugins"]["modules"], list), "intake.plugins.modules must be a list of module names")
    for fam, f in i["families"].items():
        _req(re.match(r"^[A-Z][A-Z0-9]{1,15}$", str(fam)) is not None and isinstance(f, dict), f"intake.families.{fam}: bad family")
    for kind in ("sources", "sinks"):
        for name, s in i[kind].items():
            _req(ADAPTER_RE.match(str(name)) is not None, f"intake.{kind}.{name}: bad name")
            _req(isinstance(s.get("enabled"), bool), f"intake.{kind}.{name}.enabled must be true or false")
            _req(ADAPTER_RE.match(str(s.get("adapter", ""))) is not None, f"intake.{kind}.{name}.adapter is not a valid adapter name")
    for name, s in i["sinks"].items():
        _req(s.get("kind") in ("status", "report"), f"intake.sinks.{name}.kind must be status or report")
        for a in s.get("audiences", []):
            _req(a in AUDIENCES, f"intake.sinks.{name}: unknown audience {a}")
        if s["kind"] == "report":
            _req(bool(s.get("audiences")), f"intake.sinks.{name}: a report sink needs at least one audience")
    src = i["sources"]
    j = src.get("jira")
    if j and j["enabled"]:
        _req(j["auth"] in ("api_token", "oauth"), "intake.sources.jira.auth must be api_token or oauth")
        _req(JIRA_SITE_RE.match(str(j["site"])) is not None, "intake.sources.jira.site must be https://<site>.atlassian.net")
        if j["auth"] == "oauth":
            _req(re.match(r"^[0-9a-f-]{36}$", str(j["cloud_id"])) is not None, "intake.sources.jira.cloud_id is required for oauth")
        _req(bool(j["jql"]) or bool(j["project_keys"]), "intake.sources.jira needs jql or project_keys")
        _req(all(re.match(r"^[A-Z][A-Z0-9_]{1,9}$", k) for k in j["project_keys"]), "intake.sources.jira.project_keys: bad key")
        _req(int(j["poll_interval_s"]) >= 60, "intake.sources.jira.poll_interval_s must be >= 60")
        _req(1 <= int(j["max_results"]) <= 100, "intake.sources.jira.max_results must be 1..100")
    f = src.get("figma")
    if f and f["enabled"]:
        _req(f["auth"] in ("pat", "oauth"), "intake.sources.figma.auth must be pat or oauth")
        _req(bool(f["file_keys"]) or bool(f["team_id"]), "intake.sources.figma needs file_keys or team_id")
        _req(all(re.match(r"^[A-Za-z0-9]{10,64}$", k) for k in f["file_keys"]), "intake.sources.figma.file_keys: bad key")
        _req(str(f["command_tag"]).startswith("#") and len(f["command_tag"]) > 1, "intake.sources.figma.command_tag must start with #")
        _req(int(f["poll_interval_s"]) >= 60, "intake.sources.figma.poll_interval_s must be >= 60")
        _req(1 <= int(f["file_depth"]) <= 4, "intake.sources.figma.file_depth must be 1..4")
    k = src.get("kaneo")
    if k and k["enabled"]:
        _req(bool(k["projects"]) and all(re.match(r"^[A-Za-z0-9-]{1,40}$", p) for p in k["projects"]), "intake.sources.kaneo.projects: bad or empty")
        _req(NAME_RE.match(str(k["pg_container"])) is not None, "intake.sources.kaneo.pg_container is not a safe name")
        _req(k.get("via", "sql") in ("sql", "api"), "intake.sources.kaneo.via must be sql or api")
    ch = i["chat"]
    _req(ch["refiner"] in ("template", "ollama"), "intake.chat.refiner must be template or ollama")
    if ch["refiner"] == "ollama":
        _req(ch["ollama"]["enabled"] is True, "intake.chat.refiner ollama needs intake.chat.ollama.enabled: true")
    _req(_loopback_url(ch["ollama"]["url"]), "intake.chat.ollama.url must be a loopback URL (no external model calls)")
    m = i["mcp"]
    _req(str(m["http_path"]).startswith("/"), "intake.mcp.http_path must start with /")
    _req(re.match(r"^[A-Z][A-Z0-9_]{2,63}$", str(m["stdio_token_env"])) is not None, "intake.mcp.stdio_token_env is not an env var name")
    r = c["reports"]
    _req(set(r["audience_roles"]) == set(AUDIENCES), "reports.audience_roles must name exactly the three audiences")
    _req(set(r["windows_days"]) == set(AUDIENCES) and all(int(v) >= 1 for v in r["windows_days"].values()), "reports.windows_days: one window >= 1 per audience")


def intake(c=None) -> dict:
    """The intake section with paths made absolute and the family map resolved (configured repos plus overrides)."""
    c = c or cfg()
    i = copy.deepcopy(c["intake"])
    i["store_dir"] = _abs(i["store_dir"])
    fams = {r["chief"]: {"chief": r["chief"], "kaneo_project": r["chief"], "repo": r["repo"], "slug": r["slug"], "queue": r.get("queue")}
            for r in c["repos"] if r.get("chief")}
    for k, v in i["families"].items():
        fams[k] = {**fams.get(k, {"chief": k, "kaneo_project": k, "repo": None, "slug": k.lower()}), **v}
    i["families"] = fams
    return i


def reports(c=None) -> dict:
    c = c or cfg()
    r = copy.deepcopy(c["reports"])
    for k in ("dir", "kpi_file", "sweep_file", "junit_file", "steward_audit"):
        r[k] = _abs(r[k])
    return r


def env_secret(name, env=None):
    """The only place an environment secret is read by name (names come from the config, never literals elsewhere)."""
    env = os.environ if env is None else env
    return env.get(str(name)) or None


def acceptance_temporal(c=None) -> dict:
    """Where the acceptance tests' own Temporal lives: host, port, target, container names, project, files."""
    c = c or cfg()
    t = dict(c["acceptance"]["temporal"])
    t["db_container"] = t.get("db_container") or f"{t['container']}-db"
    t["target"] = f"{t['host']}:{t['port']}"
    t["namespace"] = c["temporal"]["namespace"]
    t["compose_file"] = _abs(t["compose_file"]); t["lock_file"] = _abs(t["lock_file"])
    return t


def live_queues(c) -> set:
    """Queues owned by long-running workers: every configured repo queue plus the known launchd/canary queues."""
    return {r["queue"] for r in c["repos"] if r.get("queue")} | set(c["acceptance"]["live_queues"])


def acceptance_queue(c=None, pid=None) -> str:
    c = c or cfg()
    a = c["acceptance"]
    q = a.get("queue") or f"{a['queue_prefix']}-{os.getpid() if pid is None else pid}"
    if q in live_queues(c):
        raise ConfigError(f"acceptance queue {q!r} is a live queue served by the launchd workers; refusing to use it")
    return q


def _profile(doc, env):
    """Live profile (the owner, 9 Dec 2026 15:31): the yaml's base stays the safe Phase 0 configuration; a named profile is
    merged on top only for the process that runs it: $CHIEF_PROFILE, or the worker queue's entry in profile_by_queue
    (the approved launchd worker com.copur.chief-orch.den runs CHIEF_QUEUE=chief-den). Test and measure queues get none."""
    profiles = doc.get("profiles") or {}
    by_q = doc.get("profile_by_queue") or {}
    name = env.get("CHIEF_PROFILE") or by_q.get(env.get("CHIEF_QUEUE") or "")
    if not name or name == "none":
        return None
    if name not in profiles or not isinstance(profiles[name], dict):
        raise ConfigError(f"unknown config profile {name!r}")
    return name


def _resolve_vm_pg_container(doc, c, env) -> None:
    """Resolve the VM Postgres container for non-DEN workers when base release.pg_container still carries the legacy default."""
    if env.get("CHIEF_PG_CONTAINER"):
        return
    r = c.get("release")
    if not isinstance(r, dict) or str(r.get("store") or "").lower() != "pg":
        return
    default_pg = DEFAULTS["release"]["pg_container"]
    if r.get("pg_container") != default_pg:
        return
    profile_pgs: set[str] = set()
    for prof in (doc.get("profiles") or {}).values():
        if isinstance(prof, dict):
            prel = prof.get("release")
            if isinstance(prel, dict):
                cand = str(prel.get("pg_container") or "").strip()
                if cand and cand != default_pg:
                    profile_pgs.add(cand)
    if len(profile_pgs) == 1:
        r["pg_container"] = next(iter(profile_pgs))


def has_explicit_config(env=None) -> bool:
    """Return True when CHIEF_CONFIG or CHIEF_PG_CONTAINER is explicitly configured in the environment."""
    source = os.environ if env is None else env
    return bool(source.get("CHIEF_CONFIG", "").strip() or source.get("CHIEF_PG_CONTAINER", "").strip())


def load(path=None, env=None) -> dict:
    env = dict(os.environ) if env is None else env
    path = path or env.get("CHIEF_CONFIG") or DEFAULT_FILE
    doc = yaml.safe_load(pathlib.Path(path).read_text()) or {}
    c = _merge(DEFAULTS, {k: v for k, v in doc.items() if k not in ("profiles", "profile_by_queue")})
    c["profile"] = _profile(doc, env)
    if c["profile"]:
        c = _merge(c, doc["profiles"][c["profile"]])
    _apply_env(c, env)
    _resolve_vm_pg_container(doc, c, env)
    c["repos"] = [_merge(REPO_DEFAULTS, r) for r in c["repos"]]
    _validate(c)
    for k in ("mac_guard", "gui_lock", "pqc_probe", "var_dir"):
        c["paths"][k] = _abs(c["paths"][k])
    c["limiter"]["lock_dir"] = _abs(c["limiter"]["lock_dir"])
    c["chiefs"]["store_dir"] = _abs(c["chiefs"]["store_dir"])
    gd = c["gui_delivery"]
    for k in ("action_log", "receipts_file", "containers_snapshot_dir", "watch_state_file"):
        gd[k] = _abs(gd[k])
    gd["darwin"]["chiefax_path"] = _abs(gd["darwin"]["chiefax_path"])
    gd["darwin"]["model_path"] = _abs(gd["darwin"]["model_path"])
    gd["darwin"]["mmproj_path"] = _abs(gd["darwin"]["mmproj_path"])
    gd["resource_gate"]["slot_lock"] = _abs(gd["resource_gate"]["slot_lock"])
    dl = c["decision_llm"]
    for k in ("store_file", "export_dir", "registry_file"):
        dl[k] = _abs(dl[k])
    dl["eval"]["set_file"] = _abs(dl["eval"]["set_file"])
    dl["eval"]["sha256_file"] = _abs(dl["eval"]["sha256_file"])
    dl["darwin"]["model_path"] = _abs(dl["darwin"]["model_path"])
    dl["resource_gate"]["slot_lock"] = _abs(dl["resource_gate"]["slot_lock"])
    tr = c["training"]["colab"]
    tr["cli_bin"] = _abs(tr["cli_bin"])
    tr["artifact_dir"] = _abs(tr["artifact_dir"])
    c["gui_orchestrator"]["halt_state_file"] = _abs(c["gui_orchestrator"]["halt_state_file"])
    c["gui_orchestrator"]["verify"]["verify_records_file"] = _abs(c["gui_orchestrator"]["verify"]["verify_records_file"])
    ch = c["decision_pipeline"]["chain"]
    for k in ("output_dir", "state_file", "summaries_db", "merge_log_path"):
        ch[k] = _abs(ch[k])
    lbl = c["decision_pipeline"]["labelling"]
    for k in ("output_file", "training_export_file", "preference_pairs_file"):
        lbl[k] = _abs(lbl[k])
    c["decision_pipeline"]["area"]["output_file"] = _abs(c["decision_pipeline"]["area"]["output_file"])
    c["decision_pipeline"]["colab_masking"]["export_dir"] = _abs(c["decision_pipeline"]["colab_masking"]["export_dir"])
    c["decision_pipeline"]["mistake_memory"]["store_file"] = _abs(c["decision_pipeline"]["mistake_memory"]["store_file"])
    ar = c["arena"]
    for k in ("summaries_db", "locks_dir", "watch_state_file"):
        ar[k] = _abs(ar[k])
    an = c["anonymization"]
    an["export_dir"] = _abs(an["export_dir"])
    an["wipe_log"] = _abs(an["wipe_log"])
    em = c["export_manifest"]
    em["audit_log"] = _abs(em["audit_log"])
    rs = c["runtime_sovereignty"]
    rs["attestation_file"] = _abs(rs["attestation_file"])
    rs["audit_log"] = _abs(rs["audit_log"])
    rtd = c["runtime_teardown"]
    for k in ("staging_root", "evidence_dir", "audit_log"):
        rtd[k] = _abs(rtd[k])
    sa = c["sovereignty_audit"]
    sa["store_file"] = _abs(sa["store_file"])
    opt = c["on_prem_training"]
    for k in ("study_doc", "proposals_dir", "audit_log"):
        opt[k] = _abs(opt[k])
    cae = c["cloud_anonymization_evidence"]
    for k in ("evidence_doc", "packs_dir", "audit_log"):
        cae[k] = _abs(cae[k])
    fa = c["federated_aggregation"]
    for k in ("study_doc", "runs_dir", "audit_log"):
        fa[k] = _abs(fa[k])
    icr = c["in_country_replication"]
    for k in ("study_doc", "evidence_dir", "audit_log"):
        icr[k] = _abs(icr[k])
    fd = c["federated_two_country_design"]
    for k in ("design_doc", "packs_dir", "audit_log"):
        fd[k] = _abs(fd[k])
    ap = c["article_polish_gate"]
    for k in ("polish_doc", "reports_dir", "audit_log"):
        ap[k] = _abs(ap[k])
    rb = c["rex_stack_blueprint"]
    for k in ("blueprint_dir", "packs_dir", "audit_log"):
        rb[k] = _abs(rb[k])
    nm = c["namespace_routing_migration"]
    for k in ("ledger_dir", "audit_log"):
        nm[k] = _abs(nm[k])
    vdr = c["vm_dispatch_routing"]
    for k in ("receipts_dir", "audit_log"):
        vdr[k] = _abs(vdr[k])
    vti = c["vm_task_intake"]
    for k in ("drafts_dir", "orders_dir", "audit_log"):
        vti[k] = _abs(vti[k])
    sw = c["subagent_sweep"]
    for k in ("state_file", "dataset_dir", "economy_file"):
        sw[k] = _abs(sw[k])
    sw["sources"]["summaries_db"] = _abs(sw["sources"]["summaries_db"])
    sw["sources"]["brain_dir"] = _abs(sw["sources"]["brain_dir"])
    r = c["release"]
    r["file_dir"], r["var_dir"], r["export_dir"] = _abs(r["file_dir"]), _abs(r["var_dir"]), _abs(r["export_dir"])
    r["packages_dir"], r["plans_dir"] = str(pathlib.Path(r["var_dir"]) / "packages"), str(pathlib.Path(r["var_dir"]) / "plans")
    r["backfill"] = {k: _abs(v) for k, v in r["backfill"].items()}
    for repo in c["repos"]:
        repo.setdefault("queue", f"chief-{repo['slug']}")
        repo["mirror"] = _abs(repo.get("mirror") or f"var/mirrors/{repo['slug']}")
        for f in repo["features"].values():
            f.setdefault("paths", []); f.setdefault("probe", None)
            if f.get("golden"):
                f["golden"] = _abs(f["golden"])
    if not c["worker"]["queue"]:
        en = [r for r in c["repos"] if r["enabled"]]
        c["worker"]["queue"] = en[0]["queue"] if en else "chief-den"
    c["root"] = str(ROOT)
    return c


_CACHE = {}


def cfg(reload=False) -> dict:
    if reload or "c" not in _CACHE:
        _CACHE["c"] = load()
    return _CACHE["c"]


def repo(c, slug) -> dict:
    for r in c["repos"]:
        if r["slug"] == slug:
            return r
    raise ConfigError(f"unknown repo {slug}")


def gate_a_quarantine_path(env: dict[str, str] | None = None) -> pathlib.Path:
    """Return configurable writable Gate A quarantine path from env via single config loader."""
    source = os.environ if env is None else env
    explicit = source.get("GATE_A_QUARANTINE_PATH", "").strip()
    if explicit:
        return pathlib.Path(explicit)
    state_dir = source.get("ORCHESTRATOR_STATE_DIR", "").strip() or "var/gate-a"
    return pathlib.Path(state_dir) / "gate-a-quarantine.json"


def gate_a_runtime_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return Twelve-Factor Gate A worker runtime configuration from env with portable defaults."""
    source = os.environ if env is None else env
    return {
        "config_path": source.get("CHIEF_CONFIG", "").strip() or str(DEFAULT_FILE),
        "intake_dir": source.get("GATE_A_INTAKE_DIR", "").strip() or str(pathlib.Path("~/grok-handover/orders/intake").expanduser()),
        "approvals_path": source.get("GATE_A_APPROVALS_PATH", "").strip() or "/etc/agent-host-agents/order-approvals.json",
        "kaneo_api_url": source.get("KANEO_API_URL", "").strip() or "http://127.0.0.1:5173",
        "kaneo_api_key": source.get("KANEO_API_KEY", "").strip(),
        "kaneo_env_file": source.get("KANEO_ENV_FILE", "").strip() or "/etc/agent-host/kaneo-linux-agent-bot.env",
        "credentials_dir": source.get("CREDENTIALS_DIRECTORY", "").strip(),
    }


def _parse_csv_tokens(raw: str, default: tuple[str, ...]) -> tuple[str, ...]:
    s = str(raw or "").strip()
    if not s:
        return default
    sep = "|" if "|" in s else ","
    return tuple(tok.strip() for tok in s.split(sep) if tok.strip())


def _parse_kaneo_project_map(env: dict[str, str]) -> dict[str, str]:
    """Build project-slug -> Kaneo projectId map from config defaults + optional env override."""
    mapping: dict[str, str] = {}
    owners = (DEFAULTS.get("kaneo") or {}).get("expected_owners") or {}
    for pid, meta in owners.items():
        if isinstance(meta, dict) and meta.get("project"):
            mapping[str(meta["project"]).strip().upper()] = str(pid).strip()
    raw = str(env.get("CHIEF_FEED_KANEO_PROJECT_MAP", "")).strip()
    if raw:
        if raw.startswith("{"):
            import json as _json
            parsed = _json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if str(k).strip() and str(v).strip():
                        mapping[str(k).strip().upper()] = str(v).strip()
        else:
            for item in raw.split(","):
                if "=" in item:
                    k, v = item.split("=", 1)
                    if k.strip() and v.strip():
                        mapping[k.strip().upper()] = v.strip()
    return mapping


def _default_family_repo_roots(ba_refs_path: str, workspace_root: str, *, workspace_overridden: bool) -> dict[str, str]:
    """Derive default per-family checkout paths from workspace_root + workspace_rel in ba-choreography-refs.yaml."""
    out: dict[str, str] = {}
    ws = pathlib.Path(workspace_root)
    refs_p = pathlib.Path(ba_refs_path)
    if refs_p.is_file():
        try:
            data = yaml.safe_load(refs_p.read_text(encoding="utf-8")) or {}
            fams = data.get("families") if isinstance(data, dict) else None
            if isinstance(fams, dict):
                for fam, meta in fams.items():
                    if not isinstance(meta, dict):
                        continue
                    fam_u = str(fam).strip().upper()
                    rel = str(meta.get("workspace_rel") or "").strip()
                    if rel:
                        cand = ws / rel
                        if fam_u == "PLT" and not workspace_overridden and (ROOT / "tests/acceptance/features/plt").is_dir():
                            cand = ROOT
                        out[fam_u] = str(cand)
        except Exception:
            pass
    return out


def is_orchestrator_runtime_path(path: str | pathlib.Path) -> bool:
    """True when path is the orchestrator's own checkout or lies inside it."""
    root = pathlib.Path(ROOT).resolve()
    p = pathlib.Path(path).expanduser().resolve()
    return p == root or root in p.parents


def isolated_ba_spec_root(family: str) -> pathlib.Path:
    """Writable spec staging root outside the orchestrator checkout."""
    ws = pathlib.Path(chief_feed_env()["workspace_root"])
    fam = str(family).strip().upper()
    target = ws / fam / "ba-specs"
    if is_orchestrator_runtime_path(target):
        raise ConfigError("BA spec workspace must be outside the orchestrator runtime")
    return target


def _parse_family_repo_roots(env: dict[str, str]) -> dict[str, str]:
    """Parse optional FAMILY=path mapping from CHIEF_FEED_FAMILY_REPO_ROOTS."""
    out: dict[str, str] = {}
    raw = str(env.get("CHIEF_FEED_FAMILY_REPO_ROOTS", "")).strip()
    if not raw:
        return out
    if raw.startswith("{"):
        import json as _json
        parsed = _json.loads(raw)
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                if str(k).strip() and str(v).strip():
                    out[str(k).strip().upper()] = _abs(str(v).strip())
    else:
        for item in raw.split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                if k.strip() and v.strip():
                    out[k.strip().upper()] = _abs(v.strip())
    return out


def chief_feed_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor ChiefFeedWorkflow settings via single config loader."""
    source = os.environ if env is None else env
    raw_ba_refs = source.get("CHIEF_FEED_BA_REFS_PATH", "").strip() or "config/ba-choreography-refs.yaml"
    ba_refs_resolved = _abs(raw_ba_refs)
    raw_ba_features_env = source.get("CHIEF_FEED_BA_FEATURES_DIR", "").strip()
    raw_ba_features = raw_ba_features_env or "tests/acceptance/features"
    ba_features_resolved = _abs(raw_ba_features)
    ba_features_dir_overridden = bool(raw_ba_features_env) and not ba_features_resolved.startswith(str(ROOT))
    raw_ws_env = source.get("CHIEF_FEED_WORKSPACE_ROOT", "").strip()
    workspace_root = _abs(raw_ws_env) if raw_ws_env else str(pathlib.Path("~/agent-work").expanduser())
    explicit_family_repo_roots = _parse_family_repo_roots(source)
    family_repo_roots = _default_family_repo_roots(
        ba_refs_resolved,
        workspace_root,
        workspace_overridden=bool(raw_ws_env),
    )
    family_repo_roots.update(explicit_family_repo_roots)
    hold_dir = source.get("CHIEF_FEED_HOLD_DIR", "").strip() or str(pathlib.Path("~/grok-handover/locks").expanduser())
    ledger_path = source.get("CHIEF_FEED_LEDGER_PATH", "").strip() or str(pathlib.Path(hold_dir) / "chief-feed-ledger.json")
    return {
        "interval_s": int(source.get("CHIEF_FEED_INTERVAL_S", "").strip() or "300"),
        "paused": source.get("CHIEF_FEED_PAUSED", "").strip().lower() in ("1", "true", "yes"),
        "ba_refs_path": ba_refs_resolved,
        "ba_features_dir": ba_features_resolved,
        "ba_features_dir_overridden": ba_features_dir_overridden,
        "workspace_root": workspace_root,
        "orders_dir": source.get("CHIEF_FEED_ORDERS_DIR", "").strip() or str(pathlib.Path("~/grok-handover/orders/intake").expanduser()),
        "approvals_path": source.get("CHIEF_FEED_APPROVALS_PATH", "").strip() or "/etc/agent-host-agents/order-approvals.json",
        "hold_dir": hold_dir,
        "ledger_path": ledger_path,
        "temporal_namespace": source.get("TEMPORAL_NAMESPACE", "").strip() or "agentops",
        "order_hold_prefixes": _parse_csv_tokens(
            source.get("CHIEF_FEED_ORDER_HOLD_PREFIXES", ""),
            ("Do not start until",),
        ),
        "approval_hold_phrases": _parse_csv_tokens(
            source.get("CHIEF_FEED_APPROVAL_HOLD_PHRASES", ""),
            ("not dispatched", "waits for", "waiting for", "held", "do not start"),
        ),
        "held_cards": _parse_csv_tokens(source.get("CHIEF_FEED_HELD_CARDS", ""), ()),
        "released_cards": _parse_csv_tokens(source.get("CHIEF_FEED_RELEASED_CARDS", ""), ()),
        "kaneo_base_url": (
            source.get("CHIEF_FEED_KANEO_BASE_URL", "").strip()
            or source.get("KANEO_API_URL", "").strip()
            or "http://127.0.0.1:5173"
        ).rstrip("/"),
        "kaneo_api_key": (
            source.get("CHIEF_FEED_KANEO_API_KEY", "").strip()
            or source.get("KANEO_API_KEY", "").strip()
        ),
        "kaneo_env_file": (
            source.get("CHIEF_FEED_KANEO_ENV_FILE", "").strip()
            or source.get("KANEO_ENV_FILE", "").strip()
            or "/etc/agent-host/kaneo-linux-agent-bot.env"
        ),
        "kaneo_project_map": _parse_kaneo_project_map(source),
        "active_families": _parse_csv_tokens(
            source.get("CHIEF_FEED_FAMILIES", ""),
            ("PLT", "DEN", "CON", "OPF", "MSF", "LEND", "CBDC"),
        ),
        "include_architecture_feeds": not bool(source.get("CHIEF_FEED_FAMILIES", "").strip()),
        "active_families_explicit": bool(source.get("CHIEF_FEED_FAMILIES", "").strip()),
        "ensure_queue": source.get("CHIEF_FEED_ENSURE_QUEUE", "").strip() or "chief-plt",
        "initial_paused_families": _parse_csv_tokens(
            source.get("CHIEF_FEED_INITIAL_PAUSED_FAMILIES", ""),
            ("CON",),
        ),
        "max_ba_redrafts": int(source.get("CHIEF_FEED_MAX_BA_REDRAFTS", "").strip() or "2"),
        "max_open_prs_per_family": int(source.get("CHIEF_FEED_MAX_OPEN_PRS", "").strip() or "3"),
        "cap_rework_pending_timeout_s": int(source.get("CHIEF_FEED_CAP_REWORK_PENDING_TIMEOUT_S", "").strip() or "7200"),
        "ba_generation_paused": source.get("CHIEF_FEED_BA_PAUSED", "").strip().lower() in ("1", "true", "yes"),
        "gate_a_verdicts_path": _abs(
            source.get("GATE_A_VERDICTS_PATH", "").strip() or "var/gate-a/gate-a-verdicts.json"
        ),
        "family_repo_roots": family_repo_roots,
        "explicit_family_repo_roots": explicit_family_repo_roots,
        "tier_effort_map": {
            "low": "low",
            "standard": "low",
            "medium": "medium",
            "elevated": "medium",
            "high": "high",
            "max": "xhigh",
        },
    }


def kaneo_backlog_emergency_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for Kaneo backlog disk-emergency hold & coalescing (PLT-295)."""
    source = os.environ if env is None else env

    def _strict_bool(var_name: str, default: bool) -> bool:
        raw = source.get(var_name, "").strip().lower()
        if raw == "":
            return default
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        raise ConfigError(f"invalid {var_name} (expected boolean): {raw!r}")

    coalesce_disk_notices = _strict_bool("CHIEF_BACKLOG_COALESCE_DISK_NOTICES", True)
    respect_disk_hold = _strict_bool("CHIEF_BACKLOG_RESPECT_DISK_HOLD", True)
    disk_hold_path = source.get("CHIEF_BACKLOG_DISK_HOLD_PATH", "").strip()

    raw_resume = source.get("CHIEF_BACKLOG_RESUME_BELOW_PCT", "").strip() or "90.0"
    try:
        resume_below_pct = round(float(raw_resume), 2)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_BACKLOG_RESUME_BELOW_PCT (expected float): {raw_resume!r}") from exc
    if not (40.0 <= resume_below_pct <= 99.0):
        raise ConfigError(f"CHIEF_BACKLOG_RESUME_BELOW_PCT out of bounds (40.0..99.0): {resume_below_pct}")

    return {
        "card_id": "PLT-295",
        "coalesce_disk_notices": coalesce_disk_notices,
        "respect_disk_hold": respect_disk_hold,
        "disk_hold_path": disk_hold_path,
        "resume_below_pct": resume_below_pct,
    }


def model_routing_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor RULE-GOV-05 model & effort routing settings via single config loader."""
    source = os.environ if env is None else env
    return {
        "routing_table_path": _abs(source.get("MODEL_ROUTING_TABLE_PATH", "").strip() or "config/routing-table.yaml"),
        "ledger_path": _abs(source.get("AGENT_ECONOMICS_LEDGER_PATH", "").strip() or "var/agent-economics/ledger.jsonl"),
        "schedule_id": source.get("ROUTING_RECONCILE_SCHEDULE_ID", "").strip() or "routing-reconcile",
        "interval_s": int(source.get("ROUTING_RECONCILE_INTERVAL_S", "").strip() or "900"),
        "overlap_policy": (source.get("ROUTING_RECONCILE_OVERLAP_POLICY", "").strip() or "SKIP").upper(),
        "namespace": source.get("ROUTING_TEMPORAL_NAMESPACE", "").strip() or "agentops",
        "min_recal_samples": int(source.get("ROUTING_RECAL_MIN_SAMPLES", "").strip() or "20"),
        "drift_threshold_pct": float(source.get("ROUTING_DRIFT_THRESHOLD_PCT", "").strip() or "15.0"),
    }


def gate_b_prod_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor Gate B production merge settings (production default, never dry-run)."""
    source = os.environ if env is None else env
    raw_iv = int(source.get("GATE_B_MERGE_INTERVAL_S", "").strip() or "900")
    interval_s = min(900, max(600, raw_iv))
    default_holds = (
        "COPUR/chief-orchestrator#146",
        "COPUR/chief-orchestrator#147",
        "COPUR/chief-orchestrator#148",
        "COPUR/chief-orchestrator#149",
        "COPUR/chief-orchestrator#152",
        "COPUR/chief-orchestrator#153",
    )
    held_prs = set(_parse_csv_tokens(source.get("GATE_B_HELD_PRS", ""), default_holds))
    raw_act_to = int(source.get("GATE_B_ACTIVITY_TIMEOUT_S", "").strip() or "300")
    activity_timeout_s = max(180, raw_act_to)
    trusted_auditors = set(
        _parse_csv_tokens(
            source.get("GATE_B_TRUSTED_AUDITORS", ""),
            ("independent-auditor", "engineering-lead", "gate-b-auditor"),
        )
    )
    return {
        "mode": "production",
        "paused": source.get("GATE_B_MERGE_PAUSED", "").strip().lower() in ("1", "true", "yes"),
        "schedule_id": source.get("GATE_B_MERGE_SCHEDULE_ID", "").strip() or "gate-b-merge",
        "interval_s": interval_s,
        "overlap_policy": (source.get("GATE_B_MERGE_OVERLAP_POLICY", "").strip() or "SKIP").upper(),
        "namespace": source.get("TEMPORAL_NAMESPACE", "").strip() or "agentops",
        "activity_timeout_s": activity_timeout_s,
        "gh_app_bin": source.get("GATE_B_GH_APP_BIN", "").strip() or "/opt/agent-host/bin/gh-app",
        "trusted_auditors": trusted_auditors,
        "ledger_path": _abs(source.get("GATE_B_LEDGER_PATH", "").strip() or "var/gate-b/gate-b-decisions.jsonl"),
        "decision_store_path": _abs(source.get("GATE_B_DECISION_STORE_PATH", "").strip() or "var/gate-b/decisions.json"),
        "held_prs": held_prs,
    }


def agent_economics_pg_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Twelve-Factor settings for the dedicated append-only agent-economics Postgres ledger (no secrets: access is via docker exec psql)."""
    source = os.environ if env is None else env
    return {
        "schema": source.get("AGENT_ECONOMICS_PG_SCHEMA", "").strip(),
        "container": source.get("AGENT_ECONOMICS_PG_CONTAINER", "").strip(),
        "db": source.get("AGENT_ECONOMICS_PG_DB", "").strip(),
        "user": source.get("AGENT_ECONOMICS_PG_USER", "").strip(),
        "admin_user": source.get("AGENT_ECONOMICS_PG_ADMIN_USER", "").strip(),
        "backend": source.get("AGENT_ECONOMICS_LEDGER_BACKEND", "").strip().lower(),
        "under_pytest": bool(source.get("PYTEST_CURRENT_TEST")),
        "test_session": source.get("AGENT_ECONOMICS_TEST_SESSION", "").strip() == "1",
    }


def health_monitor_settings(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Optional local overrides for VM health monitoring (non-secret JSON)."""
    import json

    source = os.environ if env is None else env
    path = pathlib.Path(source.get("VM_HEALTH_MONITOR_CONFIG", "").strip()
                or "/opt/agent-host/vm-health-watchdog/config.json")
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("health monitor settings must be an object")
    return data


def quota_governor_env() -> dict[str, str]:
    """Single-loader env configuration for the quota-aware model routing governor."""
    return {
        "agy_bin": os.environ.get("AGY_BIN", "").strip(),
        "agy_home": os.environ.get("AGY_HOME", "").strip(),
        "ssh_connection": os.environ.get("SSH_CONNECTION", "").strip(),
        "disabled": os.environ.get("QUOTA_GOVERNOR_DISABLED", "").strip().lower(),
        "enabled": os.environ.get("QUOTA_GOVERNOR_ENABLED", "").strip().lower(),
        "pg_db": os.environ.get("AGENT_ECONOMICS_PG_DB", "").strip(),
    }


_VALID_TEMPORAL_NS_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
_DEFAULT_REQUIRED_ROUTING_SA = (
    "Chief",
    "CardKey",
    "Program",
    "CardState",
    "RoutingTier",
    "RoutingModel",
    "RoutingBand",
    "RoutingEffort",
    "RoutingThinking",
)


def family_namespace_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Twelve-Factor settings for Temporal family namespace registry, SA verification, change-only poll, and phased cutover (PLT-748)."""
    source = os.environ if env is None else env
    default_ns = source.get("TEMPORAL_NAMESPACE", "").strip() or "agentops"
    if not _VALID_TEMPORAL_NS_RE.match(default_ns):
        raise ValueError(f"Invalid default Temporal namespace: {default_ns!r}")

    enabled_raw = source.get("FAMILY_NAMESPACE_CUTOVER_FAMILIES", "").strip()
    cutover_enabled = {
        tok.strip().upper() for tok in enabled_raw.split(",") if tok.strip()
    } if enabled_raw else set()

    overrides: dict[str, str] = {}
    raw_ov = source.get("FAMILY_NAMESPACE_OVERRIDES", "").strip()
    if raw_ov:
        for pair in raw_ov.split(","):
            if not pair.strip():
                continue
            fam, sep, ns = pair.partition("=")
            fam_u, ns_s = fam.strip().upper(), ns.strip()
            if not sep or not fam_u or not _VALID_TEMPORAL_NS_RE.match(ns_s):
                raise ValueError(f"Invalid family namespace override {pair!r} (expected FAM=valid-namespace)")
            overrides[fam_u] = ns_s

    req_sa = _parse_csv_tokens(
        source.get("FAMILY_NAMESPACE_REQUIRED_SA", ""),
        _DEFAULT_REQUIRED_ROUTING_SA,
    )
    raw_iv = int(source.get("NAMESPACE_CUTOVER_INTERVAL_S", "").strip() or "900")
    interval_s = min(3600, max(60, raw_iv))

    debt_path = (
        source.get("FAMILY_NAMESPACE_DEBT_LEDGER_PATH", "").strip()
        or source.get("DEBT_LEDGER_PATH", "").strip()
        or "var/debt/debt-ledger.jsonl"
    )
    return {
        "default_namespace": default_ns,
        "cutover_enabled_families": cutover_enabled,
        "registry_overrides": overrides,
        "required_search_attributes": req_sa,
        "cutover_state_path": _abs(
            source.get("FAMILY_NAMESPACE_CUTOVER_STATE_PATH", "").strip() or "var/namespace-cutover/state.json"
        ),
        "intake_digest_state_path": _abs(
            source.get("INTAKE_CHANGE_ONLY_STATE_PATH", "").strip() or "var/intake/dir-digest.json"
        ),
        "debt_ledger_path": _abs(debt_path),
        "cutover_schedule_id": source.get("NAMESPACE_CUTOVER_SCHEDULE_ID", "").strip() or "namespace-cutover-preflight",
        "cutover_interval_s": interval_s,
        "task_queue": source.get("NAMESPACE_CUTOVER_TASK_QUEUE", "").strip() or "chief-plt",
    }


def reliability_controls_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Single-loader settings for Temporal-native reliability controls (PLT-751 / UC-PLT-751)."""
    source = os.environ if env is None else env

    raw_ttl = source.get("RELIABILITY_STALE_LOCK_TTL_S", "").strip() or "300"
    try:
        stale_ttl = float(raw_ttl)
    except ValueError as exc:
        raise ConfigError(f"invalid RELIABILITY_STALE_LOCK_TTL_S: {raw_ttl!r}") from exc
    if stale_ttl < 30.0 or stale_ttl > 3600.0:
        raise ConfigError(f"RELIABILITY_STALE_LOCK_TTL_S out of bounds (30..3600): {stale_ttl}")

    raw_hb = source.get("RELIABILITY_HEARTBEAT_TIMEOUT_S", "").strip() or "60"
    try:
        hb_timeout = float(raw_hb)
    except ValueError as exc:
        raise ConfigError(f"invalid RELIABILITY_HEARTBEAT_TIMEOUT_S: {raw_hb!r}") from exc
    if hb_timeout < 10.0 or hb_timeout > 600.0:
        raise ConfigError(f"RELIABILITY_HEARTBEAT_TIMEOUT_S out of bounds (10..600): {hb_timeout}")

    raw_cap = source.get("RELIABILITY_MAX_CONCURRENT_PER_FAMILY", "").strip() or "3"
    try:
        max_conc = int(raw_cap)
    except ValueError as exc:
        raise ConfigError(f"invalid RELIABILITY_MAX_CONCURRENT_PER_FAMILY: {raw_cap!r}") from exc
    if max_conc < 1 or max_conc > 16:
        raise ConfigError(f"RELIABILITY_MAX_CONCURRENT_PER_FAMILY out of bounds (1..16): {max_conc}")

    return {
        "stale_lock_ttl_s": stale_ttl,
        "heartbeat_timeout_s": hb_timeout,
        "max_concurrent_per_family": max_conc,
        "locks_dir": _abs(source.get("RELIABILITY_LOCKS_DIR", "").strip() or "var/locks/feed"),
        "recovery_log": _abs(source.get("RELIABILITY_RECOVERY_LOG", "").strip() or "var/reliability/lock-recovery.jsonl"),
        "quarantine_dir": _abs(source.get("RELIABILITY_QUARANTINE_DIR", "").strip() or "var/quarantine"),
    }


_DEFAULT_HOT_PATH_PATTERNS = (
    "web.py",
    "*web*.py",
    "*handler*.py",
    "*routes*.py",
    "*server*.py",
    "*Controller.java",
    "*Resource.java",
    "*Handler.ts",
    "*Controller.ts",
    "*handler.go",
)


def static_io_rules_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Single-loader settings for static I/O rules and per-stack architecture checks (ORCH-11)."""
    source = os.environ if env is None else env

    en_raw = source.get("STATIC_IO_RULES_ENABLED", "").strip().lower()
    if not en_raw or en_raw in ("1", "true", "yes", "on"):
        enabled = True
    elif en_raw in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid STATIC_IO_RULES_ENABLED (expected boolean): {en_raw!r}")

    java_raw = source.get("STATIC_IO_JAVA_MAJOR", "").strip() or "25"
    try:
        java_major = int(java_raw)
    except ValueError as exc:
        raise ConfigError(f"invalid STATIC_IO_JAVA_MAJOR: {java_raw!r}") from exc
    if java_major != 25:
        raise ConfigError(f"Java architecture tests require Java 25 LTS only (got {java_major})")

    arch_raw = source.get("STATIC_IO_REQUIRE_ARCHUNIT", "").strip().lower()
    if not arch_raw or arch_raw in ("1", "true", "yes", "on"):
        require_archunit = True
    elif arch_raw in ("0", "false", "no", "off"):
        require_archunit = False
    else:
        raise ConfigError(f"invalid STATIC_IO_REQUIRE_ARCHUNIT: {arch_raw!r}")

    raw_base = source.get("STATIC_IO_BASELINE_PATH", "").strip()
    if "\x00" in raw_base:
        raise ConfigError("invalid STATIC_IO_BASELINE_PATH: NUL byte forbidden")
    baseline_path = _abs(raw_base or "policy/static-io-baseline.json")

    patterns = _parse_csv_tokens(source.get("STATIC_IO_HOT_PATH_PATTERNS", ""), _DEFAULT_HOT_PATH_PATTERNS)
    return {
        "enabled": enabled,
        "required_java_major": java_major,
        "require_archunit": require_archunit,
        "hot_path_patterns": patterns,
        "baseline_path": baseline_path,
    }


def io_budget_harness_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Single-loader settings for the per-endpoint I/O budget test harness (ORCH-12)."""
    source = os.environ if env is None else env

    en_raw = source.get("IO_BUDGET_HARNESS_ENABLED", "").strip().lower()
    if not en_raw or en_raw in ("1", "true", "yes", "on"):
        enabled = True
    elif en_raw in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid IO_BUDGET_HARNESS_ENABLED (expected boolean): {en_raw!r}")

    raw_file = source.get("IO_BUDGET_FILE", "").strip()
    if "\x00" in raw_file:
        raise ConfigError("invalid IO_BUDGET_FILE: NUL byte forbidden")
    budgets_file = _abs(raw_file or "policy/io-budgets.json")

    raw_rows = source.get("IO_BUDGET_MIN_DATASET_ROWS", "").strip() or "500"
    try:
        min_rows = int(raw_rows)
    except ValueError as exc:
        raise ConfigError(f"invalid IO_BUDGET_MIN_DATASET_ROWS: {raw_rows!r}") from exc
    if min_rows < 10 or min_rows > 1_000_000:
        raise ConfigError(f"IO_BUDGET_MIN_DATASET_ROWS out of bounds (10..1000000): {min_rows}")

    just_key = source.get("IO_BUDGET_JUSTIFICATION_KEY", "").strip() or "IO-Budget-Justification:"
    if "\x00" in just_key:
        raise ConfigError("invalid IO_BUDGET_JUSTIFICATION_KEY: NUL byte forbidden")

    raw_min_just = source.get("IO_BUDGET_MIN_JUSTIFICATION_CHARS", "").strip() or "20"
    try:
        min_just_chars = int(raw_min_just)
    except ValueError as exc:
        raise ConfigError(f"invalid IO_BUDGET_MIN_JUSTIFICATION_CHARS: {raw_min_just!r}") from exc
    if min_just_chars < 10 or min_just_chars > 500:
        raise ConfigError(f"IO_BUDGET_MIN_JUSTIFICATION_CHARS out of bounds (10..500): {min_just_chars}")

    return {
        "enabled": enabled,
        "budgets_file": budgets_file,
        "default_dataset_min_rows": min_rows,
        "justification_token": just_key,
        "min_justification_chars": min_just_chars,
    }


def synthetic_data_gen_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Single-loader settings for seeded production-scale synthetic data generators (ORCH-13)."""
    source = os.environ if env is None else env

    def _parse_bool(key: str, default: bool) -> bool:
        raw = source.get(key, "").strip().lower()
        if not raw:
            return default
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        raise ConfigError(f"invalid {key} (expected boolean): {raw!r}")

    enabled = _parse_bool("SYNTH_GEN_ENABLED", True)
    require_container = _parse_bool("SYNTH_GEN_REQUIRE_BOUNDED_CONTAINER", True)

    raw_total = source.get("SYNTH_GEN_TOTAL_RECORDS", "").strip() or "2000000"
    try:
        total_records = int(raw_total)
    except ValueError as exc:
        raise ConfigError(f"invalid SYNTH_GEN_TOTAL_RECORDS: {raw_total!r}") from exc
    if total_records < 100 or total_records > 50_000_000:
        raise ConfigError(f"SYNTH_GEN_TOTAL_RECORDS out of bounds (100..50000000): {total_records}")

    raw_hot = source.get("SYNTH_GEN_HOT_KEY_SHARE", "").strip() or "0.45"
    try:
        hot_share = float(raw_hot)
    except ValueError as exc:
        raise ConfigError(f"invalid SYNTH_GEN_HOT_KEY_SHARE: {raw_hot!r}") from exc
    if hot_share < 0.10 or hot_share > 0.95:
        raise ConfigError(f"SYNTH_GEN_HOT_KEY_SHARE out of bounds (0.10..0.95): {hot_share}")

    raw_fanout = source.get("SYNTH_GEN_MAX_CHILD_FANOUT", "").strip() or "6"
    try:
        max_fanout = int(raw_fanout)
    except ValueError as exc:
        raise ConfigError(f"invalid SYNTH_GEN_MAX_CHILD_FANOUT: {raw_fanout!r}") from exc
    if max_fanout < 2 or max_fanout > 50:
        raise ConfigError(f"SYNTH_GEN_MAX_CHILD_FANOUT out of bounds (2..50): {max_fanout}")

    raw_disk_gb = source.get("SYNTH_GEN_MIN_FREE_DISK_GB", "").strip() or "5.0"
    try:
        min_disk_gb = float(raw_disk_gb)
    except ValueError as exc:
        raise ConfigError(f"invalid SYNTH_GEN_MIN_FREE_DISK_GB: {raw_disk_gb!r}") from exc
    if min_disk_gb < 0.5 or min_disk_gb > 500.0:
        raise ConfigError(f"SYNTH_GEN_MIN_FREE_DISK_GB out of bounds (0.5..500.0): {min_disk_gb}")

    raw_cpus = source.get("SYNTH_GEN_CONTAINER_CPUS", "").strip() or "1.0"
    try:
        cpus = float(raw_cpus)
    except ValueError as exc:
        raise ConfigError(f"invalid SYNTH_GEN_CONTAINER_CPUS: {raw_cpus!r}") from exc
    if cpus < 0.25 or cpus > 4.0:
        raise ConfigError(f"SYNTH_GEN_CONTAINER_CPUS out of bounds (0.25..4.0): {cpus}")

    raw_mem = source.get("SYNTH_GEN_CONTAINER_MEM_MB", "").strip() or "1024"
    try:
        mem_mb = int(raw_mem)
    except ValueError as exc:
        raise ConfigError(f"invalid SYNTH_GEN_CONTAINER_MEM_MB: {raw_mem!r}") from exc
    if mem_mb < 128 or mem_mb > 4096:
        raise ConfigError(f"SYNTH_GEN_CONTAINER_MEM_MB out of bounds (128..4096): {mem_mb}")

    raw_cdisk = source.get("SYNTH_GEN_CONTAINER_DISK_MB", "").strip() or "2048"
    try:
        disk_mb = int(raw_cdisk)
    except ValueError as exc:
        raise ConfigError(f"invalid SYNTH_GEN_CONTAINER_DISK_MB: {raw_cdisk!r}") from exc
    if disk_mb < 128 or disk_mb > 16384:
        raise ConfigError(f"SYNTH_GEN_CONTAINER_DISK_MB out of bounds (128..16384): {disk_mb}")

    raw_ws = source.get("SYNTH_GEN_WORKSPACE_DIR", "").strip()
    if "\x00" in raw_ws:
        raise ConfigError("invalid SYNTH_GEN_WORKSPACE_DIR: NUL byte forbidden")
    workspace_dir = _abs(raw_ws or "var/synthetic-datasets")

    return {
        "enabled": enabled,
        "default_total_records": total_records,
        "hot_key_share": hot_share,
        "max_child_fanout": max_fanout,
        "min_free_disk_gb": min_disk_gb,
        "require_bounded_container": require_container,
        "container_cpu_limit": cpus,
        "container_mem_limit_mb": mem_mb,
        "container_disk_limit_mb": disk_mb,
        "workspace_dir": workspace_dir,
    }


def daily_pr_management_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for the daily cross-repo PR management Temporal schedule (PLT-754)."""
    source = os.environ if env is None else env

    schedule_id = source.get("DAILY_PR_SCHEDULE_ID", "").strip() or "daily-cross-repo-pr-management"
    cron_expression = source.get("DAILY_PR_CRON", "").strip() or "0 7 * * *"
    if len(cron_expression.split()) != 5:
        raise ConfigError(f"invalid DAILY_PR_CRON (expected 5-field cron): {cron_expression!r}")

    time_zone = source.get("DAILY_PR_TIMEZONE", "").strip() or "UTC"
    overlap_policy = (source.get("DAILY_PR_OVERLAP_POLICY", "").strip() or "SKIP").upper()
    if overlap_policy != "SKIP":
        raise ConfigError(f"invalid DAILY_PR_OVERLAP_POLICY (must be SKIP): {overlap_policy!r}")

    raw_paused = source.get("DAILY_PR_PAUSED", "").strip().lower()
    if raw_paused in ("", "0", "false", "no", "off"):
        paused = False
    elif raw_paused in ("1", "true", "yes", "on"):
        paused = True
    else:
        raise ConfigError(f"invalid DAILY_PR_PAUSED (expected boolean): {raw_paused!r}")

    raw_stale = source.get("DAILY_PR_STALE_DAYS", "").strip() or "14"
    try:
        stale_days = int(raw_stale)
    except ValueError as exc:
        raise ConfigError(f"invalid DAILY_PR_STALE_DAYS: {raw_stale!r}") from exc
    if stale_days < 1 or stale_days > 365:
        raise ConfigError(f"DAILY_PR_STALE_DAYS out of bounds (1..365): {stale_days}")

    raw_timeout = source.get("DAILY_PR_ACTIVITY_TIMEOUT_S", "").strip() or "300"
    try:
        activity_timeout_s = int(raw_timeout)
    except ValueError as exc:
        raise ConfigError(f"invalid DAILY_PR_ACTIVITY_TIMEOUT_S: {raw_timeout!r}") from exc
    if activity_timeout_s < 30 or activity_timeout_s > 3600:
        raise ConfigError(f"DAILY_PR_ACTIVITY_TIMEOUT_S out of bounds (30..3600): {activity_timeout_s}")

    task_queue = source.get("DAILY_PR_TASK_QUEUE", "").strip() or "chief-plt"
    namespace = source.get("TEMPORAL_NAMESPACE", "").strip() or "agentops"
    gh_app_bin = source.get("DAILY_PR_GH_APP_BIN", "").strip() or "/opt/agent-host/bin/gh-app"
    ledger_path = _abs(source.get("DAILY_PR_LEDGER_PATH", "").strip() or "var/daily-pr/triage-ledger.jsonl")
    handoff_store_path = _abs(source.get("DAILY_PR_HANDOFF_STORE_PATH", "").strip() or "var/daily-pr/handoffs.json")

    return {
        "schedule_id": schedule_id,
        "cron_expression": cron_expression,
        "time_zone": time_zone,
        "overlap_policy": overlap_policy,
        "paused": paused,
        "stale_days": stale_days,
        "activity_timeout_s": activity_timeout_s,
        "task_queue": task_queue,
        "namespace": namespace,
        "gh_app_bin": gh_app_bin,
        "ledger_path": ledger_path,
        "handoff_store_path": handoff_store_path,
    }


def ops_rules_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for the EV PnC Tribe OPS-RULES policy engine (PLT-54)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_OPS_RULES_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_OPS_RULES_ENABLED (expected boolean): {raw_enabled!r}")

    raw_wip = source.get("CHIEF_OPS_RULES_WIP_LIMIT", "").strip() or "2"
    try:
        wip_limit = int(raw_wip)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_OPS_RULES_WIP_LIMIT: {raw_wip!r}") from exc
    if wip_limit < 1 or wip_limit > 10:
        raise ConfigError(f"CHIEF_OPS_RULES_WIP_LIMIT out of bounds (1..10): {wip_limit}")

    raw_dec = source.get("CHIEF_OPS_RULES_DEC_BOARD", "DEC")
    dec_board = raw_dec.strip()
    if not dec_board or not re.fullmatch(r"[A-Z][A-Z0-9_-]{1,15}", dec_board):
        raise ConfigError(f"invalid CHIEF_OPS_RULES_DEC_BOARD: {raw_dec!r}")

    return {
        "enabled": enabled,
        "wip_limit": wip_limit,
        "dec_board": dec_board,
        "done_roles": ("cicd-agent", "product-owner"),
    }


def standup_template_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for weekday daily standup card template generation (PLT-56 / UC-PLT-50)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_STANDUP_TEMPLATE_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_STANDUP_TEMPLATE_ENABLED (expected boolean): {raw_enabled!r}")

    raw_board = source.get("CHIEF_STANDUP_TEMPLATE_BOARD")
    board = "PLT" if raw_board is None else raw_board.strip().upper()
    if not board or not re.fullmatch(r"[A-Z][A-Z0-9_-]{1,15}", board):
        raise ConfigError(f"invalid CHIEF_STANDUP_TEMPLATE_BOARD: {raw_board!r}")

    schedule_time = (source.get("CHIEF_STANDUP_TEMPLATE_TIME_UTC3") or "09:00").strip()
    m_time = re.fullmatch(r"(\d{2}):(\d{2})", schedule_time)
    if not m_time or not (0 <= int(m_time.group(1)) <= 23 and 0 <= int(m_time.group(2)) <= 59):
        raise ConfigError(f"invalid CHIEF_STANDUP_TEMPLATE_TIME_UTC3 (expected HH:MM): {schedule_time!r}")

    priority = (source.get("CHIEF_STANDUP_TEMPLATE_PRIORITY") or "no-priority").strip().lower()
    if priority != "no-priority":
        raise ConfigError(f"invalid CHIEF_STANDUP_TEMPLATE_PRIORITY (must be 'no-priority'): {priority!r}")

    default_wf_id = (
        "/plt/daily-tribe-standup/program-docs-governance/mvp-1/standup-rule-template/v01/create-standup-from-template"
    )
    workflow_id_pattern = (source.get("CHIEF_STANDUP_TEMPLATE_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_STANDUP_TEMPLATE_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "board": board,
        "schedule_time_utc3": schedule_time,
        "priority": priority,
        "allowed_creators": ("kai", "po-assistant", "product-owner"),
        "workflow_id_pattern": workflow_id_pattern,
    }


def plt_main_commit_audit_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for DEC-governed PLT unreviewed main commits audit (PLT-60 / UC-PLT-42)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_FIX_MAIN_PLT_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_FIX_MAIN_PLT_ENABLED (expected boolean): {raw_enabled!r}")

    card_id = (source.get("CHIEF_FIX_MAIN_PLT_CARD_ID") or "PLT-60").strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9]*-[1-9][0-9]*", card_id):
        raise ConfigError(f"invalid CHIEF_FIX_MAIN_PLT_CARD_ID: {card_id!r}")

    dec_card_id = (source.get("CHIEF_FIX_MAIN_PLT_DEC_CARD") or "DEC-41").strip().upper()
    if not re.fullmatch(r"DEC-[1-9][0-9]*", dec_card_id):
        raise ConfigError(f"invalid CHIEF_FIX_MAIN_PLT_DEC_CARD (expected DEC-<n>): {dec_card_id!r}")

    raw_status = (source.get("CHIEF_FIX_MAIN_PLT_DEC_STATUS") or "Proposed").strip()
    status_map = {"proposed": "Proposed", "accepted": "Accepted", "rejected": "Rejected"}
    if raw_status.lower() not in status_map:
        raise ConfigError(
            f"invalid CHIEF_FIX_MAIN_PLT_DEC_STATUS (expected Proposed|Accepted|Rejected): {raw_status!r}"
        )
    dec_status = status_map[raw_status.lower()]

    selected_option = (source.get("CHIEF_FIX_MAIN_PLT_DEC_OPTION") or "none").strip().lower()
    if selected_option not in ("none", "retro_review_pr", "revert_and_pr"):
        raise ConfigError(
            f"invalid CHIEF_FIX_MAIN_PLT_DEC_OPTION (expected none|retro_review_pr|revert_and_pr): {selected_option!r}"
        )
    if dec_status == "Accepted" and selected_option == "none":
        raise ConfigError("CHIEF_FIX_MAIN_PLT_DEC_OPTION must be retro_review_pr or revert_and_pr when DEC is Accepted")

    default_wf_id = (
        "/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/plt-retro-review-commits/v01/retro-review-main-commits"
    )
    workflow_id_pattern = (source.get("CHIEF_FIX_MAIN_PLT_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_FIX_MAIN_PLT_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": card_id,
        "dec_card_id": dec_card_id,
        "dec_status": dec_status,
        "selected_option": selected_option,
        "workflow_id_pattern": workflow_id_pattern,
    }


def local_env_inventory_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for [LOCAL-ENV] inventory and [DOCKER-REQ] safety gates (PLT-66)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_LOCAL_ENV_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_LOCAL_ENV_ENABLED (expected boolean): {raw_enabled!r}")

    card_id = (source.get("CHIEF_LOCAL_ENV_CARD_ID") or "PLT-66").strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9]*-[1-9][0-9]*", card_id):
        raise ConfigError(f"invalid CHIEF_LOCAL_ENV_CARD_ID: {card_id!r}")

    raw_max = source.get("CHIEF_LOCAL_ENV_MAX_CMDS", "").strip() or "5"
    try:
        max_commands = int(raw_max)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_LOCAL_ENV_MAX_CMDS: {raw_max!r}") from exc
    if max_commands < 1 or max_commands > 5:
        raise ConfigError(f"CHIEF_LOCAL_ENV_MAX_CMDS out of bounds (1..5): {max_commands}")

    default_mem = (source.get("CHIEF_LOCAL_ENV_DEFAULT_MEM") or "512m").strip().lower()
    m_mem = re.fullmatch(r"([1-9][0-9]*)(m|g)", default_mem)
    if not m_mem:
        raise ConfigError(f"invalid CHIEF_LOCAL_ENV_DEFAULT_MEM (expected <N>m or <N>g): {default_mem!r}")
    mem_mb = int(m_mem.group(1)) * (1024 if m_mem.group(2) == "g" else 1)
    if mem_mb < 64 or mem_mb > 4096:
        raise ConfigError(f"CHIEF_LOCAL_ENV_DEFAULT_MEM out of bounds (64m..4096m): {default_mem}")

    raw_cpus = source.get("CHIEF_LOCAL_ENV_DEFAULT_CPUS", "").strip() or "1"
    try:
        default_cpus = int(raw_cpus)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_LOCAL_ENV_DEFAULT_CPUS: {raw_cpus!r}") from exc
    if default_cpus < 1 or default_cpus > 4:
        raise ConfigError(f"CHIEF_LOCAL_ENV_DEFAULT_CPUS out of bounds (1..4): {default_cpus}")

    raw_dec = source.get("CHIEF_LOCAL_ENV_DEC_BOARD")
    dec_board = "DEC" if raw_dec is None else raw_dec.strip().upper()
    if not dec_board or not re.fullmatch(r"[A-Z][A-Z0-9_-]{1,15}", dec_board):
        raise ConfigError(f"invalid CHIEF_LOCAL_ENV_DEC_BOARD: {raw_dec!r}")

    return {
        "enabled": enabled,
        "card_id": card_id,
        "max_commands": max_commands,
        "default_mem_limit": default_mem,
        "default_cpus": default_cpus,
        "dec_board": dec_board,
    }


def evpnc_pin_hygiene_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for EV PnC 20-repo dependency & pin hygiene (PLT-68 / UC-PLT-43)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_PIN_HYGIENE_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_PIN_HYGIENE_ENABLED (expected boolean): {raw_enabled!r}")

    raw_signal = source.get("CHIEF_PIN_HYGIENE_CALLER_PR_EL_SIGNAL", "").strip().lower()
    if raw_signal in ("", "0", "false", "no", "off"):
        caller_pr_el_signal = False
    elif raw_signal in ("1", "true", "yes", "on"):
        caller_pr_el_signal = True
    else:
        raise ConfigError(
            f"invalid CHIEF_PIN_HYGIENE_CALLER_PR_EL_SIGNAL (expected boolean): {raw_signal!r}"
        )

    raw_java = source.get("CHIEF_PIN_HYGIENE_JAVA_MAJOR", "").strip() or "25"
    try:
        java_major = int(raw_java)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_PIN_HYGIENE_JAVA_MAJOR: {raw_java!r}") from exc
    if java_major != 25:
        raise ConfigError(f"CHIEF_PIN_HYGIENE_JAVA_MAJOR must align to Java 25 LTS (got {java_major})")

    go_minor = (source.get("CHIEF_PIN_HYGIENE_GO_MINOR") or "1.27").strip()
    if go_minor != "1.27":
        raise ConfigError(f"CHIEF_PIN_HYGIENE_GO_MINOR must align to Go 1.27 (got {go_minor!r})")

    min_junit_bom = (source.get("CHIEF_PIN_HYGIENE_MIN_JUNIT_BOM") or "5.12.2").strip()

    default_wf_id = (
        "/plt/dependency-pin-hygiene/platform-security-resilience/mvp-1/dependabot-and-lock-pins/v01/enforce-dependency-pins"
    )
    workflow_id_pattern = (source.get("CHIEF_PIN_HYGIENE_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_PIN_HYGIENE_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-68",
        "target_java_major": java_major,
        "target_go_minor": go_minor,
        "min_junit_bom": min_junit_bom,
        "caller_pr_el_signal": caller_pr_el_signal,
        "workflow_id_pattern": workflow_id_pattern,
    }


def asp_registry_repo_gov_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for [EL-2.3] private registry repo governance (PLT-72 / UC-PLT-44)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_ASP_REPO_GOV_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_ASP_REPO_GOV_ENABLED (expected boolean): {raw_enabled!r}")

    raw_push = source.get("CHIEF_ASP_REPO_PUSH_APPROVED", "").strip().lower()
    if raw_push in ("", "0", "false", "no", "off"):
        owner_push_approved = False
    elif raw_push in ("1", "true", "yes", "on"):
        owner_push_approved = True
    else:
        raise ConfigError(f"invalid CHIEF_ASP_REPO_PUSH_APPROVED (expected boolean): {raw_push!r}")

    raw_plt80 = source.get("CHIEF_ASP_REPO_PLT80_SIGNED_OFF", "").strip().lower()
    if raw_plt80 in ("", "1", "true", "yes", "on"):
        plt80_signed_off = True
    elif raw_plt80 in ("0", "false", "no", "off"):
        plt80_signed_off = False
    else:
        raise ConfigError(f"invalid CHIEF_ASP_REPO_PLT80_SIGNED_OFF (expected boolean): {raw_plt80!r}")

    visibility = (source.get("CHIEF_ASP_REPO_VISIBILITY") or "private").strip().lower()
    if visibility != "private":
        raise ConfigError(f"CHIEF_ASP_REPO_VISIBILITY must be 'private': {visibility!r}")

    sync_bot = (source.get("CHIEF_ASP_SYNC_BOT_LOGIN") or "asp-registry-sync[bot]").strip()
    merger = (source.get("CHIEF_ASP_MERGER_LOGIN") or "cicd-agent[bot]").strip()
    if not sync_bot or not merger or sync_bot.lower() == merger.lower():
        raise ConfigError("sync_bot_login and merger_login must be non-empty distinct identities")

    registry_repo = (source.get("CHIEF_ASP_REPO_NAME") or ("COPUR/" + "Api-Souq-Plus")).strip()

    default_wf_id = (
        "/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/registry-repo-ruleset-app/v01/configure-asp-repo"
    )
    workflow_id_pattern = (source.get("CHIEF_ASP_REPO_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_ASP_REPO_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-72",
        "registry_repo": registry_repo,
        "visibility": visibility,
        "owner_push_approved": owner_push_approved,
        "plt80_collision_signed_off": plt80_signed_off,
        "sync_bot_login": sync_bot,
        "merger_login": merger,
        "workflow_id_pattern": workflow_id_pattern,
    }


def asp_producer_sync_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for [EL-2.6] producer-to-registry sync on merge & release tag (PLT-75 / UC-PLT-46)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_ASP_SYNC_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_ASP_SYNC_ENABLED (expected boolean): {raw_enabled!r}")

    raw_push = source.get("CHIEF_ASP_REPO_PUSH_APPROVED", "").strip().lower()
    if raw_push in ("", "0", "false", "no", "off"):
        owner_push_approved = False
    elif raw_push in ("1", "true", "yes", "on"):
        owner_push_approved = True
    else:
        raise ConfigError(f"invalid CHIEF_ASP_REPO_PUSH_APPROVED (expected boolean): {raw_push!r}")

    raw_sla = source.get("CHIEF_ASP_SYNC_SLA_SECONDS", "").strip() or "300"
    try:
        max_sync_sla_seconds = int(raw_sla)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_ASP_SYNC_SLA_SECONDS: {raw_sla!r}") from exc
    if not (30 <= max_sync_sla_seconds <= 300):
        raise ConfigError(f"CHIEF_ASP_SYNC_SLA_SECONDS out of bounds (30..300): {max_sync_sla_seconds}")

    raw_bot = source.get("CHIEF_ASP_SYNC_BOT_LOGIN")
    sync_bot = "asp-registry-sync[bot]" if raw_bot is None else raw_bot.strip()
    if not sync_bot:
        raise ConfigError("CHIEF_ASP_SYNC_BOT_LOGIN must be non-empty")

    registry_repo = (source.get("CHIEF_ASP_REPO_NAME") or ("COPUR/" + "Api-Souq-Plus")).strip()

    default_wf_id = (
        "/plt/asp-catalog-ingestion/api-souq-plus-registry/mvp-1/producer-merge-sync-pr/v01/sync-producer-on-merge"
    )
    workflow_id_pattern = (source.get("CHIEF_ASP_SYNC_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_ASP_SYNC_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-75",
        "registry_repo": registry_repo,
        "owner_push_approved": owner_push_approved,
        "sync_bot_login": sync_bot,
        "max_sync_sla_seconds": max_sync_sla_seconds,
        "workflow_id_pattern": workflow_id_pattern,
    }


def daily_tribe_standup_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for daily tribe status standup coordination (PLT-128 / UC-PLT-50)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_TRIBE_STANDUP_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_TRIBE_STANDUP_ENABLED (expected boolean): {raw_enabled!r}")

    raw_board = source.get("CHIEF_TRIBE_STANDUP_BOARD")
    board = "PLT" if raw_board is None else raw_board.strip().upper()
    if not board or not re.fullmatch(r"[A-Z][A-Z0-9_-]{1,15}", board):
        raise ConfigError(f"invalid CHIEF_TRIBE_STANDUP_BOARD: {raw_board!r}")

    raw_mcp = source.get("CHIEF_TRIBE_STANDUP_EXPECTED_MCP", "").strip() or "24"
    try:
        expected_mcp = int(raw_mcp)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_TRIBE_STANDUP_EXPECTED_MCP: {raw_mcp!r}") from exc
    if expected_mcp < 1:
        raise ConfigError(f"CHIEF_TRIBE_STANDUP_EXPECTED_MCP must be >= 1: {expected_mcp}")

    raw_role = source.get("CHIEF_TRIBE_STANDUP_ASSIGN_ROLE")
    assign_role = "orchestrator-assign" if raw_role is None else raw_role.strip()
    if not assign_role:
        raise ConfigError("CHIEF_TRIBE_STANDUP_ASSIGN_ROLE must be non-empty")

    default_wf_id = (
        "/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup"
    )
    workflow_id_pattern = (source.get("CHIEF_TRIBE_STANDUP_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_TRIBE_STANDUP_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-128",
        "board": board,
        "expected_mcp_containers": expected_mcp,
        "mcp_port_range": (7100, 7124),
        "assign_role_name": assign_role,
        "workflow_id_pattern": workflow_id_pattern,
    }


def chief_kill_switch_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for [FS-ISAC #11] tested per-chief kill switch (PLT-129 / UC-PLT-06)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_KILL_SWITCH_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_KILL_SWITCH_ENABLED (expected boolean): {raw_enabled!r}")

    raw_ms = source.get("CHIEF_KILL_SWITCH_MAX_STOP_MS", "").strip() or "5000"
    try:
        max_stop_time_ms = int(raw_ms)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_KILL_SWITCH_MAX_STOP_MS: {raw_ms!r}") from exc
    if not (50 <= max_stop_time_ms <= 60000):
        raise ConfigError(f"CHIEF_KILL_SWITCH_MAX_STOP_MS out of bounds (50..60000): {max_stop_time_ms}")

    raw_kpi = source.get("CHIEF_KILL_SWITCH_KPI_MIN_PCT", "").strip() or "100.0"
    try:
        kpi_min_tested_pct = float(raw_kpi)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_KILL_SWITCH_KPI_MIN_PCT: {raw_kpi!r}") from exc
    if kpi_min_tested_pct < 100.0 or kpi_min_tested_pct > 100.0:
        raise ConfigError(
            f"CHIEF_KILL_SWITCH_KPI_MIN_PCT must be 100.0 (KPI tested_per_chief_kill_switches >= 100): {kpi_min_tested_pct}"
        )

    default_wf_id = (
        "/plt/per-chief-kill-switch/platform-security-resilience/mvp-1/tested-chief-kill-switch/v01/trigger-chief-kill-switch"
    )
    workflow_id_pattern = (source.get("CHIEF_KILL_SWITCH_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_KILL_SWITCH_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-129",
        "max_stop_time_ms": max_stop_time_ms,
        "kpi_min_tested_pct": kpi_min_tested_pct,
        "authorized_trigger_roles": ("security-officer", "release-manager", "chief-admin", "product-owner"),
        "workflow_id_pattern": workflow_id_pattern,
    }


def patch_sla_prioritization_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for [FS-ISAC #3] EPSS & CISA KEV patch SLAs (PLT-131 / UC-PLT-07)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_PATCH_SLA_ENABLED", "").strip().lower()
    if raw_enabled in ("", "1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_PATCH_SLA_ENABLED (expected boolean): {raw_enabled!r}")

    def _parse_hours(var_name: str, default_val: int, max_val: int) -> int:
        raw_val = source.get(var_name, "").strip() or str(default_val)
        try:
            hours = int(raw_val)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name}: {raw_val!r}") from exc
        if not (1 <= hours <= max_val):
            raise ConfigError(f"{var_name} out of bounds (1..{max_val}): {hours}")
        return hours

    kev_hours = _parse_hours("CHIEF_PATCH_SLA_KEV_HOURS", 48, 168)
    crit_epss_hours = _parse_hours("CHIEF_PATCH_SLA_CRITICAL_EPSS_HOURS", 72, 336)
    crit_cvss_hours = _parse_hours("CHIEF_PATCH_SLA_CRITICAL_CVSS_HOURS", 168, 720)
    high_hours = _parse_hours("CHIEF_PATCH_SLA_HIGH_HOURS", 336, 1440)
    medium_hours = _parse_hours("CHIEF_PATCH_SLA_MEDIUM_HOURS", 720, 2160)
    low_hours = _parse_hours("CHIEF_PATCH_SLA_LOW_HOURS", 2160, 4320)

    ordered = (kev_hours, crit_epss_hours, crit_cvss_hours, high_hours, medium_hours, low_hours)
    if list(ordered) != sorted(ordered):
        raise ConfigError(
            "patch SLA tiers must be monotonically non-decreasing "
            f"(kev <= critical_epss <= critical_cvss <= high <= medium <= low): {ordered}"
        )

    def _parse_prob(var_name: str, default_val: str) -> float:
        raw_val = source.get(var_name, "").strip() or default_val
        try:
            prob = float(raw_val)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name}: {raw_val!r}") from exc
        if not (0.0 < prob <= 1.0):
            raise ConfigError(f"{var_name} must be in (0.0, 1.0]: {prob}")
        return prob

    epss_high = _parse_prob("CHIEF_PATCH_SLA_EPSS_HIGH_THRESHOLD", "0.50")
    epss_elevated = _parse_prob("CHIEF_PATCH_SLA_EPSS_ELEVATED_THRESHOLD", "0.10")
    if epss_elevated > epss_high:
        raise ConfigError(
            f"CHIEF_PATCH_SLA_EPSS_ELEVATED_THRESHOLD ({epss_elevated}) cannot exceed "
            f"CHIEF_PATCH_SLA_EPSS_HIGH_THRESHOLD ({epss_high})"
        )

    raw_kpi = source.get("CHIEF_PATCH_SLA_KPI_MIN_KEV_PCT", "").strip() or "100.0"
    try:
        kpi_min_kev_pct = float(raw_kpi)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_PATCH_SLA_KPI_MIN_KEV_PCT: {raw_kpi!r}") from exc
    if kpi_min_kev_pct != 100.0:
        raise ConfigError(
            f"CHIEF_PATCH_SLA_KPI_MIN_KEV_PCT must be 100.0 (KPI kev_findings_patched_within_sla_pct >= 100): {kpi_min_kev_pct}"
        )

    default_wf_id = (
        "/plt/epss-kev-patch-sla/platform-security-resilience/mvp-1/patch-sla-prioritizer/v01/prioritize-patch-queue"
    )
    workflow_id_pattern = (source.get("CHIEF_PATCH_SLA_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_PATCH_SLA_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-131",
        "kev_sla_hours": kev_hours,
        "critical_epss_sla_hours": crit_epss_hours,
        "critical_cvss_sla_hours": crit_cvss_hours,
        "high_sla_hours": high_hours,
        "medium_sla_hours": medium_hours,
        "low_sla_hours": low_hours,
        "epss_high_threshold": epss_high,
        "epss_elevated_threshold": epss_elevated,
        "kpi_min_kev_pct": kpi_min_kev_pct,
        "workflow_id_pattern": workflow_id_pattern,
    }


def eol_tracking_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for [FS-ISAC #6] EOL tracking of runtimes, frameworks, and components (PLT-132 / UC-PLT-08)."""
    source = os.environ if env is None else env

    def _parse_bool(var_name: str, default_val: bool) -> bool:
        raw_val = source.get(var_name, "").strip().lower()
        if raw_val == "":
            return default_val
        if raw_val in ("1", "true", "yes", "on"):
            return True
        if raw_val in ("0", "false", "no", "off"):
            return False
        raise ConfigError(f"invalid {var_name} (expected boolean): {raw_val!r}")

    enabled = _parse_bool("CHIEF_EOL_TRACKING_ENABLED", True)
    dry_run = _parse_bool("CHIEF_EOL_DRY_RUN", False)

    raw_window = source.get("CHIEF_EOL_WARNING_WINDOW_DAYS", "").strip() or "90"
    try:
        warning_window_days = int(raw_window)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_EOL_WARNING_WINDOW_DAYS: {raw_window!r}") from exc
    if not (1 <= warning_window_days <= 730):
        raise ConfigError(
            f"CHIEF_EOL_WARNING_WINDOW_DAYS out of bounds (1..730): {warning_window_days}"
        )

    raw_kpi = source.get("CHIEF_EOL_KPI_MIN_KNOWN_PCT", "").strip() or "100.0"
    try:
        kpi_min_known_eol_pct = float(raw_kpi)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_EOL_KPI_MIN_KNOWN_PCT: {raw_kpi!r}") from exc
    if kpi_min_known_eol_pct != 100.0:
        raise ConfigError(
            "CHIEF_EOL_KPI_MIN_KNOWN_PCT must be 100.0 "
            f"(KPI components_with_known_eol_date_pct >= 100): {kpi_min_known_eol_pct}"
        )

    configured_projects = {
        str(meta["project"]).upper() for meta in DEFAULTS["kaneo"]["expected_owners"].values()
    }
    default_kaneo_project = (source.get("CHIEF_EOL_DEFAULT_KANEO_PROJECT") or "PLT").strip().upper()
    if default_kaneo_project not in configured_projects:
        raise ConfigError(
            f"invalid CHIEF_EOL_DEFAULT_KANEO_PROJECT (must be in {sorted(configured_projects)}): "
            f"{default_kaneo_project!r}"
        )

    default_wf_id = (
        "/plt/eol-tracking/platform-security-resilience/mvp-1/eol-tracker/v01/evaluate-component-eol"
    )
    workflow_id_pattern = (source.get("CHIEF_EOL_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_EOL_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-132",
        "warning_window_days": warning_window_days,
        "kpi_min_known_eol_pct": kpi_min_known_eol_pct,
        "default_kaneo_project": default_kaneo_project,
        "dry_run": dry_run,
        "workflow_id_pattern": workflow_id_pattern,
    }


def github_polling_intake_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for GitHub polling intake into Kaneo cards (PLT-208 / UC-PLT-92)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_GH_INTAKE_ENABLED", "").strip().lower()
    if raw_enabled == "":
        enabled = True
    elif raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_GH_INTAKE_ENABLED (expected boolean): {raw_enabled!r}")

    allowed_pool = {"OWNER", "MEMBER", "COLLABORATOR"}
    raw_assoc = source.get("CHIEF_GH_INTAKE_ALLOWED_ASSOCIATIONS", "").strip()
    if raw_assoc == "":
        allowed_associations = ("OWNER", "MEMBER", "COLLABORATOR")
    else:
        tokens = [tok.strip().upper() for tok in raw_assoc.split(",") if tok.strip()]
        if not tokens:
            raise ConfigError("CHIEF_GH_INTAKE_ALLOWED_ASSOCIATIONS must not be empty")
        invalid = [tok for tok in tokens if tok not in allowed_pool]
        if invalid:
            raise ConfigError(
                f"invalid CHIEF_GH_INTAKE_ALLOWED_ASSOCIATIONS entries {invalid!r}; "
                f"allowed subset is {sorted(allowed_pool)}"
            )
        deduped: list[str] = []
        for tok in tokens:
            if tok not in deduped:
                deduped.append(tok)
        allowed_associations = tuple(deduped)

    def _bounded_int(var_name: str, default_str: str, low: int, high: int) -> int:
        raw = source.get(var_name, "").strip() or default_str
        try:
            val = int(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name} (expected integer): {raw!r}") from exc
        if not (low <= val <= high):
            raise ConfigError(f"{var_name} out of bounds ({low}..{high}): {val}")
        return val

    rate_limit_floor = _bounded_int("CHIEF_GH_INTAKE_RATE_LIMIT_FLOOR", "100", 1, 5000)
    page_size = _bounded_int("CHIEF_GH_INTAKE_PAGE_SIZE", "50", 1, 100)
    max_pages_per_sweep = _bounded_int("CHIEF_GH_INTAKE_MAX_PAGES_PER_SWEEP", "10", 1, 50)

    default_wf_id = (
        "/plt/external-intake/github-polling-intake/mvp-1/poll-issues-to-cards/v01/sweep-intake"
    )
    workflow_id_pattern = (source.get("CHIEF_GH_INTAKE_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_GH_INTAKE_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-208",
        "allowed_associations": allowed_associations,
        "rate_limit_floor": rate_limit_floor,
        "page_size": page_size,
        "max_pages_per_sweep": max_pages_per_sweep,
        "workflow_id_pattern": workflow_id_pattern,
    }


def pr_conflict_resolution_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for PR conflict detection and resolution agent (PLT-209 / UC-PLT-93)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_PR_CONFLICT_ENABLED", "").strip().lower()
    if raw_enabled == "":
        enabled = True
    elif raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_PR_CONFLICT_ENABLED (expected boolean): {raw_enabled!r}")

    base_branch = (source.get("CHIEF_PR_CONFLICT_BASE_BRANCH") or "main").strip()
    if not re.match(r"^[A-Za-z0-9._/-]{1,64}$", base_branch):
        raise ConfigError(f"invalid CHIEF_PR_CONFLICT_BASE_BRANCH: {base_branch!r}")

    raw_timeout = source.get("CHIEF_PR_CONFLICT_TEST_TIMEOUT_S", "").strip() or "120"
    try:
        test_timeout_seconds = int(raw_timeout)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_PR_CONFLICT_TEST_TIMEOUT_S: {raw_timeout!r}") from exc
    if not (1 <= test_timeout_seconds <= 1800):
        raise ConfigError(f"CHIEF_PR_CONFLICT_TEST_TIMEOUT_S out of bounds (1..1800): {test_timeout_seconds}")

    marker_prefix = (source.get("CHIEF_PR_CONFLICT_MARKER_PREFIX") or "chief-pr-conflict").strip()
    if not re.match(r"^[a-z0-9][a-z0-9_-]{1,63}$", marker_prefix):
        raise ConfigError(f"invalid CHIEF_PR_CONFLICT_MARKER_PREFIX: {marker_prefix!r}")

    default_wf_id = (
        "/plt/pull-request-conflict-handling/conflict-resolution-agent/"
        "mvp-1/resolve-conflicting-pull-request/v01/resolve-conflict"
    )
    workflow_id_pattern = (source.get("CHIEF_PR_CONFLICT_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_PR_CONFLICT_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    sanitized_git_env = {
        "PATH": source.get("PATH") or "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "LC_ALL": "C.UTF-8",
    }

    return {
        "enabled": enabled,
        "card_id": "PLT-209",
        "base_branch": base_branch,
        "max_agent_calls_per_pair": 1,
        "test_timeout_seconds": test_timeout_seconds,
        "comment_marker_prefix": marker_prefix,
        "workflow_id_pattern": workflow_id_pattern,
        "sanitized_git_env": sanitized_git_env,
    }


def function_targeted_fix_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for function-level targeted fix workflow (PLT-217 / UC-PLT-101)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_TARGETED_FIX_ENABLED", "").strip().lower()
    if raw_enabled == "":
        enabled = True
    elif raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_TARGETED_FIX_ENABLED (expected boolean): {raw_enabled!r}")

    def _bounded_int(var_name: str, default_str: str, low: int, high: int) -> int:
        raw = source.get(var_name, "").strip() or default_str
        try:
            val = int(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name} (expected integer): {raw!r}") from exc
        if not (low <= val <= high):
            raise ConfigError(f"{var_name} out of bounds ({low}..{high}): {val}")
        return val

    max_helpers = _bounded_int("CHIEF_TARGETED_FIX_MAX_HELPERS", "3", 0, 10)
    max_model_calls = _bounded_int("CHIEF_TARGETED_FIX_MAX_MODEL_CALLS", "2", 1, 5)
    max_tokens = _bounded_int("CHIEF_TARGETED_FIX_MAX_TOKENS", "40000", 1000, 200000)

    marker_prefix = (source.get("CHIEF_TARGETED_FIX_MARKER_PREFIX") or "chief-targeted-fix").strip()
    if not re.match(r"^[a-z0-9][a-z0-9_-]{1,63}$", marker_prefix):
        raise ConfigError(f"invalid CHIEF_TARGETED_FIX_MARKER_PREFIX: {marker_prefix!r}")

    default_wf_id = (
        "/plt/targeted-fix/function-scoped-fix/mvp-1/fix-single-symbol/v01/verify-symbol-scope"
    )
    workflow_id_pattern = (source.get("CHIEF_TARGETED_FIX_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_TARGETED_FIX_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-217",
        "max_helpers": max_helpers,
        "max_model_calls": max_model_calls,
        "max_tokens": max_tokens,
        "comment_marker_prefix": marker_prefix,
        "workflow_id_pattern": workflow_id_pattern,
    }


def evpnc_loyalty_invoicing_tc_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for [TEST-P1-12] EV_PNC_loyalty & EV_PNC_invoicing Testcontainers Kafka+Postgres gate (PLT-94 / UC-PLT-52)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_EVPNC_TC_ENABLED", "").strip().lower()
    if raw_enabled == "":
        enabled = True
    elif raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_EVPNC_TC_ENABLED (expected boolean): {raw_enabled!r}")

    raw_java = source.get("CHIEF_EVPNC_TC_JAVA_MAJOR", "").strip() or "25"
    try:
        target_java_major = int(raw_java)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_EVPNC_TC_JAVA_MAJOR: {raw_java!r}") from exc
    if target_java_major != 25:
        raise ConfigError(f"CHIEF_EVPNC_TC_JAVA_MAJOR must be Java 25 LTS: {target_java_major}")

    def _pinned_image(var_name: str, default_img: str) -> str:
        img = (source.get(var_name) or default_img).strip()
        if not img or ":" not in img or img.endswith(":latest"):
            raise ConfigError(f"invalid {var_name} (must pin explicit non-latest version tag): {img!r}")
        return img

    postgres_image = _pinned_image("CHIEF_EVPNC_TC_POSTGRES_IMAGE", "postgres:17-alpine")
    kafka_image = _pinned_image("CHIEF_EVPNC_TC_KAFKA_IMAGE", "apache/kafka-native:3.9.0")

    raw_await = source.get("CHIEF_EVPNC_TC_AWAIT_TIMEOUT_S", "").strip() or "15"
    try:
        await_timeout_seconds = int(raw_await)
    except ValueError as exc:
        raise ConfigError(f"invalid CHIEF_EVPNC_TC_AWAIT_TIMEOUT_S: {raw_await!r}") from exc
    if not (1 <= await_timeout_seconds <= 120):
        raise ConfigError(f"CHIEF_EVPNC_TC_AWAIT_TIMEOUT_S out of bounds (1..120): {await_timeout_seconds}")

    default_wf_id = (
        "/plt/testcontainers-integration-gate/platform-walking-skeletons/"
        "mvp-1/loyalty-invoicing-testcontainers/v01/enforce-container-integration"
    )
    workflow_id_pattern = (source.get("CHIEF_EVPNC_TC_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_EVPNC_TC_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-94",
        "target_java_major": target_java_major,
        "postgres_image": postgres_image,
        "kafka_image": kafka_image,
        "await_timeout_seconds": await_timeout_seconds,
        "workflow_id_pattern": workflow_id_pattern,
    }


def per_card_economics_ledger_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for per-card CI, agent, and inference economics ledger (PLT-221 / UC-PLT-105)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_ECON_LEDGER_ENABLED", "").strip().lower()
    if raw_enabled == "":
        enabled = True
    elif raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_ECON_LEDGER_ENABLED (expected boolean): {raw_enabled!r}")

    def _bounded_int(var_name: str, default_str: str, low: int, high: int) -> int:
        raw = source.get(var_name, "").strip() or default_str
        try:
            val = int(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name} (expected integer): {raw!r}") from exc
        if not (low <= val <= high):
            raise ConfigError(f"{var_name} out of bounds ({low}..{high}): {val}")
        return val

    push_cap_per_pr = _bounded_int("CHIEF_ECON_PUSH_CAP_PER_PR", "3", 1, 20)
    ci_duration_cap_seconds = _bounded_int("CHIEF_ECON_CI_DURATION_CAP_S", "1200", 60, 7200)
    review_rounds_cap = _bounded_int("CHIEF_ECON_REVIEW_ROUNDS_CAP", "2", 1, 10)

    band_token_caps = {
        "S1": _bounded_int("CHIEF_ECON_TOKEN_CAP_S1", "30000", 1000, 2000000),
        "S2": _bounded_int("CHIEF_ECON_TOKEN_CAP_S2", "60000", 1000, 2000000),
        "S3": _bounded_int("CHIEF_ECON_TOKEN_CAP_S3", "120000", 1000, 2000000),
        "S4": _bounded_int("CHIEF_ECON_TOKEN_CAP_S4", "240000", 1000, 2000000),
    }

    marker_prefix = (source.get("CHIEF_ECON_MARKER_PREFIX") or "chief-economics-breach").strip()
    if not re.match(r"^[a-z0-9][a-z0-9_-]{1,63}$", marker_prefix):
        raise ConfigError(f"invalid CHIEF_ECON_MARKER_PREFIX: {marker_prefix!r}")

    default_wf_id = (
        "/plt/agent-economics/per-card-budget-ledger/"
        "mvp-1/record-card-economics/v01/record-dispatch-ledger"
    )
    workflow_id_pattern = (source.get("CHIEF_ECON_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_ECON_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-221",
        "push_cap_per_pr": push_cap_per_pr,
        "ci_duration_cap_seconds": ci_duration_cap_seconds,
        "review_rounds_cap": review_rounds_cap,
        "band_token_caps": band_token_caps,
        "comment_marker_prefix": marker_prefix,
        "workflow_id_pattern": workflow_id_pattern,
    }


def installation_docs_walkthrough_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for clean-room installation docs walkthrough (PLT-223 / UC-PLT-107)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_DOCS_WALKTHROUGH_ENABLED", "").strip().lower()
    if raw_enabled == "":
        enabled = True
    elif raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_DOCS_WALKTHROUGH_ENABLED (expected boolean): {raw_enabled!r}")

    guide_path = (source.get("CHIEF_DOCS_GUIDE_PATH") or "docs/installation-and-setup.md").strip()
    if (
        not guide_path
        or guide_path.startswith("/")
        or ".." in guide_path.split("/")
        or "\\\\" in guide_path
        or "/Users/" in guide_path
        or "/home/" in guide_path
    ):
        raise ConfigError(f"invalid CHIEF_DOCS_GUIDE_PATH (expected relative repo path): {guide_path!r}")

    def _bounded_int(var_name: str, default_str: str, low: int, high: int) -> int:
        raw = source.get(var_name, "").strip() or default_str
        try:
            val = int(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name} (expected integer): {raw!r}") from exc
        if not (low <= val <= high):
            raise ConfigError(f"{var_name} out of bounds ({low}..{high}): {val}")
        return val

    command_timeout_seconds = _bounded_int("CHIEF_DOCS_CMD_TIMEOUT_S", "30", 5, 300)
    max_total_seconds = _bounded_int("CHIEF_DOCS_MAX_TOTAL_S", "90", 10, 600)

    default_wf_id = (
        "/plt/operator-onboarding/installation-setup-docs/"
        "mvp-1/verify-clean-room-install/v01/run-doc-walkthrough"
    )
    workflow_id_pattern = (source.get("CHIEF_DOCS_WORKFLOW_ID") or default_wf_id).strip()
    segments = [seg for seg in workflow_id_pattern.split("/") if seg]
    if not workflow_id_pattern.startswith("/") or len(segments) != 7:
        raise ConfigError(
            f"invalid CHIEF_DOCS_WORKFLOW_ID (expected 7-segment path): {workflow_id_pattern!r}"
        )

    return {
        "enabled": enabled,
        "card_id": "PLT-223",
        "guide_path": guide_path,
        "command_timeout_seconds": command_timeout_seconds,
        "max_total_seconds": max_total_seconds,
        "workflow_id_pattern": workflow_id_pattern,
        "runtime_path": source.get("PATH", "/usr/bin:/bin"),
    }


def installation_docs_bootstrap_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return required named config/secret presence for PLT-223 clean-room bootstrap."""
    source = os.environ if env is None else env
    return {
        "CHIEF_TEMPORAL_NAMESPACE": source.get("CHIEF_TEMPORAL_NAMESPACE", "").strip(),
        "CHIEF_KANEO_API_KEY": source.get("CHIEF_KANEO_API_KEY", "").strip(),
        "CHIEF_GITHUB_APP_KEY": source.get("CHIEF_GITHUB_APP_KEY", "").strip(),
        "CHIEF_AUDIT_HMAC_KEY": source.get("CHIEF_AUDIT_HMAC_KEY", "").strip(),
    }


def agentevents_projection_view_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for masked read-only AgentEvents projection view (PLT-240 / UC-PLT-123)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_AGENTEVENTS_VIEW_ENABLED", "").strip().lower()
    if raw_enabled == "":
        enabled = True
    elif raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_AGENTEVENTS_VIEW_ENABLED (expected boolean): {raw_enabled!r}")

    namespace = (source.get("CHIEF_AGENTEVENTS_NAMESPACE") or "orch").strip()
    if not re.match(r"^[a-z0-9][a-z0-9_-]{1,63}$", namespace):
        raise ConfigError(f"invalid CHIEF_AGENTEVENTS_NAMESPACE: {namespace!r}")

    workflow_id_prefix = (source.get("CHIEF_AGENTEVENTS_WORKFLOW_PREFIX") or "shadow-harness-events-").strip()
    if not re.match(r"^[a-z0-9][a-z0-9_-]{1,63}-$", workflow_id_prefix):
        raise ConfigError(f"invalid CHIEF_AGENTEVENTS_WORKFLOW_PREFIX: {workflow_id_prefix!r}")

    bind_host = (source.get("CHIEF_AGENTEVENTS_BIND_HOST") or "::1").strip()

    def _bounded_int(var_name: str, default_str: str, low: int, high: int) -> int:
        raw = source.get(var_name, "").strip() or default_str
        try:
            val = int(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name} (expected integer): {raw!r}") from exc
        if not (low <= val <= high):
            raise ConfigError(f"{var_name} out of bounds ({low}..{high}): {val}")
        return val

    bind_port = _bounded_int("CHIEF_AGENTEVENTS_BIND_PORT", "0", 0, 65535)
    timeout_seconds = _bounded_int("CHIEF_AGENTEVENTS_TIMEOUT_S", "20", 5, 120)
    max_batch_events = _bounded_int("CHIEF_AGENTEVENTS_MAX_BATCH_EVENTS", "32", 1, 256)

    return {
        "enabled": enabled,
        "card_id": "PLT-240",
        "namespace": namespace,
        "workflow_id_prefix": workflow_id_prefix,
        "bind_host": bind_host,
        "bind_port": bind_port,
        "timeout_seconds": timeout_seconds,
        "max_batch_events": max_batch_events,
    }


def agent_host_disk_emergency_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for agent-host Tier 3 disk emergency GC (PLT-290)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_DISK_GC_ENABLED", "").strip().lower()
    if raw_enabled == "":
        enabled = True
    elif raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_DISK_GC_ENABLED (expected boolean): {raw_enabled!r}")

    def _bounded_float(var_name: str, default_str: str, low: float, high: float) -> float:
        raw = source.get(var_name, "").strip() or default_str
        try:
            val = float(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name} (expected float): {raw!r}") from exc
        if not (low <= val <= high):
            raise ConfigError(f"{var_name} out of bounds ({low}..{high}): {val}")
        return round(val, 2)

    def _bounded_int(var_name: str, default_str: str, low: int, high: int) -> int:
        raw = source.get(var_name, "").strip() or default_str
        try:
            val = int(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name} (expected integer): {raw!r}") from exc
        if not (low <= val <= high):
            raise ConfigError(f"{var_name} out of bounds ({low}..{high}): {val}")
        return val

    tier2_used_pct = _bounded_float("CHIEF_DISK_GC_TIER2_PCT", "88.0", 50.0, 98.0)
    tier3_used_pct = _bounded_float("CHIEF_DISK_GC_TIER3_PCT", "95.0", 60.0, 99.5)
    resume_below_pct = _bounded_float("CHIEF_DISK_GC_RESUME_BELOW_PCT", "90.0", 40.0, 98.0)

    if tier2_used_pct >= tier3_used_pct:
        raise ConfigError(
            f"CHIEF_DISK_GC_TIER2_PCT ({tier2_used_pct}) must be < CHIEF_DISK_GC_TIER3_PCT ({tier3_used_pct})"
        )
    if resume_below_pct >= tier3_used_pct:
        raise ConfigError(
            f"CHIEF_DISK_GC_RESUME_BELOW_PCT ({resume_below_pct}) must be < CHIEF_DISK_GC_TIER3_PCT ({tier3_used_pct})"
        )

    stale_workspace_hours = _bounded_int("CHIEF_DISK_GC_STALE_WORKSPACE_HOURS", "2", 1, 720)
    stale_steplog_hours = _bounded_int("CHIEF_DISK_GC_STALE_STEPLOG_HOURS", "6", 1, 720)

    return {
        "enabled": enabled,
        "card_id": "PLT-290",
        "tier2_used_pct": tier2_used_pct,
        "tier3_used_pct": tier3_used_pct,
        "resume_below_pct": resume_below_pct,
        "stale_workspace_hours": stale_workspace_hours,
        "stale_steplog_hours": stale_steplog_hours,
    }


def disk_emergency_admission_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return Twelve-Factor settings for Tier 3 disk-emergency dispatch admission circuit-breaker (PLT-806)."""
    source = os.environ if env is None else env

    raw_enabled = source.get("CHIEF_DISK_ADMISSION_ENABLED", "").strip().lower()
    if raw_enabled == "":
        enabled = True
    elif raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    else:
        raise ConfigError(f"invalid CHIEF_DISK_ADMISSION_ENABLED (expected boolean): {raw_enabled!r}")

    def _bounded_float(var_name: str, default_str: str, low: float, high: float) -> float:
        raw = source.get(var_name, "").strip() or default_str
        try:
            val = float(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid {var_name} (expected float): {raw!r}") from exc
        if not (low <= val <= high):
            raise ConfigError(f"{var_name} out of bounds ({low}..{high}): {val}")
        return round(val, 2)

    block_at_used_pct = _bounded_float("CHIEF_DISK_ADMISSION_BLOCK_PCT", "95.0", 60.0, 99.9)
    resume_below_pct = _bounded_float("CHIEF_DISK_ADMISSION_RESUME_BELOW_PCT", "90.0", 40.0, 99.0)
    if resume_below_pct >= block_at_used_pct:
        raise ConfigError(
            f"CHIEF_DISK_ADMISSION_RESUME_BELOW_PCT ({resume_below_pct}) must be < CHIEF_DISK_ADMISSION_BLOCK_PCT ({block_at_used_pct})"
        )

    hold_paths = _parse_csv_tokens(
        source.get("CHIEF_DISK_ADMISSION_HOLD_PATHS", ""),
        ("/var/lib/agent-host-gc/dispatch-hold", "/var/lib/agent-host-gc/tier3-pause"),
    )
    mount_path = source.get("CHIEF_DISK_ADMISSION_MOUNT", "").strip() or "/"
    latch_path = source.get("CHIEF_DISK_ADMISSION_LATCH_PATH", "").strip()

    return {
        "enabled": enabled,
        "card_id": "PLT-806",
        "block_at_used_pct": block_at_used_pct,
        "resume_below_pct": resume_below_pct,
        "hold_marker_paths": hold_paths,
        "mount_path": mount_path,
        "latch_path": latch_path,
    }
