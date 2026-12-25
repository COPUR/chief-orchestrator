#!/usr/bin/env bash
# setup-chief-workers.sh - reproducible setup of the Chief Orchestrator family workers inside the Lima VM "agent-host".
# Ali, 24 Dec 2026 08:20 TSİ: new families' workers run in the Linux VM; no new services on the Mac.
# Ali, 24 Dec 2026 08:20 TSİ: the Linux machine must be portable later; apart from hardware, dependency services
# should be as few as almost none. So code, venv, config and units all live in the VM; nothing is read from the Mac
# at run time (no macOS credentials, no Mac paths).
#
# Usage (inside the VM: sudo /opt/agent-host/bin/setup-chief-workers.sh [cmd]):
#   install   deploy code from the bundle, build the venv, write the VM config, install the unit, enable+start families
#   deploy    code + venv only
#   config    write the VM-local config only
#   units     install the systemd template and enable+start the family workers
#   remotes   point chief working clones at GitHub (VM GitHub App credential helper)
#   status    units + Temporal pollers per queue
#   chiefs    start the idle ChiefWorkflow (wip 1) of each live family if it is not running
# Ali, 24 Dec 2026 08:13 TSİ: all families live. LIVE_FAMILIES get live: true and CHIEF_PROFILE=live.
# CBDC stays dry run until its new repo and BA use-case mapping exist (Ali 24 Dec 2026 ~15:01 TSİ).
# DEN has no unit here: its worker and Kaneo intake still run on the Mac (launchd com.copur.chief-orch.den).
set -euo pipefail
CMD="${1:-install}"
RUNTIME=/opt/agent-host/chief-orch-runtime
CFGDIR=/opt/agent-host/chief-orch-config
CFG=$CFGDIR/orchestrator.vm.yaml
BUNDLE=${BUNDLE:-/home/alicopur.guest/agent-work/vm-bootstrap-20261224/chief-orchestrator.bundle}
SHA=${SHA:-bc60152c337f0ccc7bbc5de563df9d16674f0b64}
RUN_USER=${RUN_USER:-alicopur}
FAMILIES=${FAMILIES:-"con opf msf lend cbdc plt"}
LIVE_FAMILIES=${LIVE_FAMILIES-"con opf msf lend plt"}
UNIT=/etc/systemd/system/chief-orch-worker@.service
UI=${TEMPORAL_UI:-http://127.0.0.1:8233}

need_root() { [ "$(id -u)" = 0 ] || { echo "run as root (sudo) inside the VM" >&2; exit 2; }; }

deploy() {
  need_root
  id "$RUN_USER" >/dev/null
  if [ ! -d "$RUNTIME/.git" ]; then
    [ -f "$BUNDLE" ] || { echo "bundle not found: $BUNDLE" >&2; exit 3; }
    install -d -o "$RUN_USER" -g "$RUN_USER" "$RUNTIME"
    sudo -u "$RUN_USER" git clone -q "$BUNDLE" "$RUNTIME" 2>/dev/null || true
    sudo -u "$RUN_USER" git -C "$RUNTIME" fetch -q "$BUNDLE" '+refs/*:refs/bundle/*'
  fi
  sudo -u "$RUN_USER" git -C "$RUNTIME" checkout -q --detach "$SHA"
  echo "code: $(git -C "$RUNTIME" rev-parse HEAD)"
  if [ ! -x "$RUNTIME/.venv/bin/python" ]; then sudo -u "$RUN_USER" python3.12 -m venv "$RUNTIME/.venv"; fi
  sudo -u "$RUN_USER" timeout 300 "$RUNTIME/.venv/bin/pip" install -q --disable-pip-version-check -r "$RUNTIME/requirements.txt"
  install -d -o "$RUN_USER" -g "$RUN_USER" "$RUNTIME/var"
  sudo -u "$RUN_USER" "$RUNTIME/.venv/bin/python" -c 'import temporalio, yaml; print("venv ok")'
}

generate_vm_config() {
  local src="$1" dst="$2" py="${3:-$RUNTIME/.venv/bin/python}" existing="${4:-${EXISTING_CFG:-}}"
  "$py" - "$src" "$dst" "$existing" "$LIVE_FAMILIES" $FAMILIES <<'PY'
import os, sys, yaml
src, dst, existing, live, fams = sys.argv[1], sys.argv[2], sys.argv[3], set(sys.argv[4].split()), set(sys.argv[5:])
doc = yaml.safe_load(open(src))
doc["temporal"] = {"target": "127.0.0.1:7233", "namespace": "agentops"}
done = []
by_slug = {}
for r in doc["repos"]:
    by_slug[r["slug"]] = r
    if r["slug"] in fams:
        r["enabled"] = True
        r["live"] = r["slug"] in live
        if not r.get("test_command"):
            r["test_runner"] = "manifest"
        done.append(r["slug"])
missing = fams - set(done)
if missing:
    sys.exit("families not in config: %s" % sorted(missing))
kaneo_proj = {"con": "CON", "lend": "ELMS", "plt": "PLT", "opf": "OPF", "msf": "MSF"}
intake_families = {}
for slug in ("con", "lend", "plt", "opf", "msf"):
    r = by_slug.get(slug)
    if r and r.get("repo"):
        fam = slug.upper()
        intake_families[fam] = {
            "chief": fam,
            "kaneo_project": kaneo_proj[slug],
            "queue": f"chief-{slug}",
            "chief_workflow_id": f"chief-{fam}",
            "repo": r["repo"],
        }
intake = doc.setdefault("intake", {})
intake["colocate_on"] = "chief-den"
intake.setdefault("handoff", {})["mode"] = "chief_enqueue"
intake["families"] = intake_families
profiles = doc.setdefault("profiles", {})
if isinstance(profiles.get("live"), dict):
    profiles["live"].pop("intake", None)

ex = yaml.safe_load(open(existing)) if existing and os.path.isfile(existing) else {}
if not isinstance(ex, dict):
    ex = {}

ex_den = (ex.get("profiles") or {}).get("den")
if isinstance(ex_den, dict):
    profiles["den"] = ex_den
else:
    profiles["den"] = {
        "kaneo": {"writes_enabled": True},
        "intake": {
            "dry_run": False,
            "colocate_on": "chief-den",
            "handoff": {"mode": "chief_enqueue"},
            "poll": {"max_items": 500},
            "sources": {
                "kaneo": {
                    "enabled": True,
                    "projects": ["DEN"],
                    "statuses": ["to-do"],
                    "via": "api",
                    "poll_interval_s": 90,
                }
            },
        },
    }

pbq = dict(ex.get("profile_by_queue") or {})
pbq["chief-den"] = "den"
doc["profile_by_queue"] = pbq

if isinstance(ex.get("gate_a"), dict):
    doc["gate_a"] = ex["gate_a"]
else:
    doc["gate_a"] = {
        "roles": {
            "drafter": {"provider": "role-provider-a", "model": "role-model-draft", "effort": "medium"},
            "gate_a_checker": {"provider": "role-provider-b", "model": "role-model-check", "effort": "high"},
            "subagent_worker": {"provider": "role-provider-a", "model": "role-model-work", "effort": "high"},
        }
    }

hdr = ("# VM-local config for the agent-host family workers (generated by /opt/agent-host/bin/setup-chief-workers.sh).\n"
       "# Source: committed config/orchestrator.yaml. Changes: non-DEN families enabled: true, live per LIVE_FAMILIES,\n"
       "# test_runner: manifest until each family has a real test_command. Temporal 127.0.0.1:7233 / agentops (in this VM).\n"
       "# vm_dispatch.enabled: true (ORCH-82): the orchestrator dispatches family orders to the chiefs in this VM.\n")
with open(dst, "w") as f:
    f.write(hdr)
    yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True)
    f.write("vm_dispatch:\n  enabled: true\n  timeout_s: 930\n  families: [DEN, PLT, PLT-BA, BDAT-BA, CON, MSF, OPF, CBDC, LEND, ELMS, AGAP, FBX, XBF]\n")
PY
}

config() {
  need_root
  install -d -m 0755 "$CFGDIR"
  generate_vm_config "$RUNTIME/config/orchestrator.yaml" "$CFG.new" "$RUNTIME/.venv/bin/python" "$CFG"
  chmod 0644 "$CFG.new"
  ( cd "$RUNTIME" && sudo -u "$RUN_USER" env PYTHONPATH=src CHIEF_CONFIG="$CFG.new" CHIEF_PROFILE=none .venv/bin/python - <<'PY'
from orchestrator import config as C
c = C.load()
print("temporal:", c["temporal"])
for r in c["repos"]:
    print("  %-5s queue=%-12s enabled=%s live=%s runner=%s" % (r["slug"], r["queue"], r["enabled"], r["live"], r["test_runner"]))
PY
  )
  mv -f "$CFG.new" "$CFG"
  echo "config: $CFG"
}

units() {
  need_root
  cat > "$UNIT" <<UNIT_EOF
[Unit]
Description=Chief Orchestrator worker for family %i (queue chief-%i), live flag and profile set by setup-chief-workers.sh
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$RUNTIME
Environment=PYTHONPATH=$RUNTIME/src
Environment=CHIEF_CONFIG=$CFG
Environment=CHIEF_PROFILE=none
Environment=CHIEF_QUEUE=chief-%i
Environment=PATH=/home/alicopur.guest/.local/bin:/opt/agent-host/bin:/usr/local/bin:/usr/bin:/bin
Environment="SSH_CONNECTION=127.0.0.1 0 127.0.0.1 0"
Environment=HOME=/home/alicopur.guest
ExecStart=$RUNTIME/.venv/bin/python -u -m orchestrator.worker
Restart=on-failure
RestartSec=10
NoNewPrivileges=yes
MemoryMax=1G

[Install]
WantedBy=multi-user.target
UNIT_EOF
  chmod 0644 "$UNIT"
  systemctl daemon-reload
  for f in $FAMILIES; do
    local dd=/etc/systemd/system/chief-orch-worker@$f.service.d
    if [[ " $LIVE_FAMILIES " == *" $f "* ]]; then
      install -d -m 0755 "$dd"
      printf '[Service]\nEnvironment=CHIEF_PROFILE=live\n' > "$dd/live.conf"
    else
      rm -f "$dd/live.conf"
    fi
  done
  systemctl daemon-reload
  for f in $FAMILIES; do systemctl enable "chief-orch-worker@$f.service"; systemctl restart "chief-orch-worker@$f.service"; done
  sleep 8
  chiefs
  status
}

chiefs() {
  ( cd "$RUNTIME" && sudo -u "$RUN_USER" env PYTHONPATH=src CHIEF_CONFIG="$CFG" CHIEF_PROFILE=none .venv/bin/python - $LIVE_FAMILIES <<'PY'
import asyncio, sys
from temporalio.exceptions import WorkflowAlreadyStartedError
from orchestrator.client import connect

async def main():
    c = await connect()
    for f in sys.argv[1:]:
        fam = f.upper()
        try:
            await c.start_workflow("ChiefWorkflow", {"chief": fam, "wip": 1, "queue": []}, id="chief-" + fam, task_queue="chief-" + f)
            print("ChiefWorkflow chief-%s started (idle, wip 1)" % fam)
        except WorkflowAlreadyStartedError:
            print("ChiefWorkflow chief-%s already running" % fam)
asyncio.run(main())
PY
  )
}

remotes() {
  # 24 Dec 2026 ~13:55 TSİ (Ali 13:18 TSİ "Linux'dan GitHub commitleri aksın"): chief working clones in the VM push to
  # GitHub, not to a local path. origin = https://github.com/COPUR/chief-orchestrator.git; credentials come from the VM GitHub App
  # helper git-credential-ghapp (linux-agent-host-pilot). Push feature branches only; never main, never force-push.
  # The deployed runtime /opt/agent-host/chief-orch-runtime is left as deployed.
  local gh_url=https://github.com/COPUR/chief-orchestrator.git
  sudo -u "$RUN_USER" git config --global credential.https://github.com.helper /opt/agent-host/bin/git-credential-ghapp
  local d cur
  for d in /home/alicopur.guest/agent-work/*/*/ /home/alicopur.guest/agent-work/*/*/*/; do
    [ -e "$d/.git" ] || continue
    cur=$(sudo -u "$RUN_USER" git -C "$d" remote get-url origin 2>/dev/null || echo "")
    case "$cur" in
      /opt/agent-host/chief-orch-runtime|*/agent-work/PLT/chief-orchestrator)
        sudo -u "$RUN_USER" git -C "$d" remote set-url origin "$gh_url"
        echo "origin -> $gh_url : $d (was $cur)" ;;
      "") ;;
      *) echo "origin kept ($cur): $d" ;;
    esac
  done
}

status() {
  for f in $FAMILIES; do
    printf '%-26s %s/%s restarts=%s\n' "chief-orch-worker@$f" "$(systemctl is-enabled chief-orch-worker@$f 2>&1)" \
      "$(systemctl is-active chief-orch-worker@$f 2>&1)" "$(systemctl show -p NRestarts --value chief-orch-worker@$f)"
  done
  for q in chief-den $(for f in $FAMILIES; do echo chief-$f; done); do
    echo "## $q"
    for t in 1 2; do
      curl -s "$UI/api/v1/namespaces/agentops/task-queues/$q?taskQueueType=$t" \
        | python3 -c 'import sys,json; d=json.load(sys.stdin); p=d.get("pollers") or []; print("  type'"$t"'", [(x["identity"], x["lastAccessTime"]) for x in p] or "no pollers")' 2>/dev/null || echo "  type$t: query failed"
    done
  done
}

case "$CMD" in
  install) deploy; config; units; remotes ;;
  deploy) deploy ;;
  config) config ;;
  generate-config) generate_vm_config "${2:?src}" "${3:?dst}" "${4:-python3}" "${5:-}" ;;
  units) units ;;
  remotes) remotes ;;
  status) status ;;
  chiefs) chiefs ;;
  *) echo "usage: $0 install|deploy|config|generate-config <src> <dst> [py]|units|remotes|status|chiefs" >&2; exit 2 ;;
esac
