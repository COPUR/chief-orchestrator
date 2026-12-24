#!/usr/bin/env bash
# Reproducible Linux VM setup for chief-orchestrator workers and single-poller intake (UC-PLT-03).
# Portable Linux VM configuration.
set -euo pipefail

CFG_DIR="${CHIEF_VM_CFG_DIR:-/opt/agent-host/chief-orch-config}"
CFG_FILE="$CFG_DIR/orchestrator.vm.yaml"
mkdir -p "$CFG_DIR"

cat > "$CFG_FILE" <<'YAML'
temporal:
  target: "127.0.0.1:7233"
  namespace: "agentops"

vm_dispatch:
  enabled: true
  script_path: "/opt/agent-host/bin/agy_dispatch.sh"
  kaneo_secret_file: "/etc/agent-host/kaneo-orchestrator.env"
  kaneo_base_url: "http://127.0.0.1:5173"
  hold_dir: "~/grok-handover/locks"
  families: [DEN, PLT, CON, MSF, OPF, CBDC, LEND, ELMS, AGAP, FBX, XBF]

intake:
  queue: "intake"
  colocate_on: chief-plt
  handoff:
    mode: "chief_enqueue"
  families:
    CON:
      chief: "CON"
      kaneo_project: "CON"
      queue: "chief-con"
      chief_workflow_id: "chief-CON"
      repo: "COPUR/consent-management-service"
    LEND:
      chief: "LEND"
      kaneo_project: "ELMS"
      queue: "chief-lend"
      chief_workflow_id: "chief-LEND"
      repo: "COPUR/p2p-lending-platform"
    PLT:
      chief: "PLT"
      kaneo_project: "PLT"
      queue: "chief-plt"
      chief_workflow_id: "chief-PLT"
      repo: "COPUR/chief-orchestrator"
    OPF:
      chief: "OPF"
      kaneo_project: "OPF"
      queue: "chief-opf"
      chief_workflow_id: "chief-OPF"
      repo: "COPUR/open-finance-platform"
    MSF:
      chief: "MSF"
      kaneo_project: "MSF"
      queue: "chief-msf"
      chief_workflow_id: "chief-MSF"
      repo: "COPUR/merchant-settlement-fees"
YAML

echo "Wrote $CFG_FILE (single VM poller: colocate_on=chief-plt; families=CON,LEND/ELMS,PLT,OPF,MSF; DEN excluded)"
