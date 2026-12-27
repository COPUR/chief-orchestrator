# Nightly ML Training Systemd Timer (PLT-165)

Portable Linux VM systemd system unit and timer for the nightly ML training pipeline (`UC-PLT-62 / PLT-FS-13 / PLT-F95`).

## Files
- `nightly-ml-training.service`: system oneshot unit with `WorkingDirectory=/opt/agent-host/chief-orch-runtime` and `ExecStart=/opt/agent-host/chief-orch-runtime/deploy/vm/nightly-ml/nightly.sh`.
- `nightly-ml-training.timer`: schedules daily execution at `01:00:00 Europe/Istanbul` with `Persistent=false`.
- `nightly.sh`: pinned locked eval v2 SHA-256 verification (start and end, no env override), `flock` overlap guard, Pro+ unit budget guard (default `10`), and guaranteed `colab stop --session` teardown trap.

## Installation (owner-approved cutover only)
Copy `nightly.sh`, `src/orchestrator/nightly_ml.py`, and `src/orchestrator/mask.py` into the runtime tree and install the system units under `/etc/systemd/system/`:
```bash
sudo install -d /opt/agent-host/chief-orch-runtime/deploy/vm/nightly-ml /opt/agent-host/chief-orch-runtime/src/orchestrator
sudo install -m 0755 deploy/vm/nightly-ml/nightly.sh /opt/agent-host/chief-orch-runtime/deploy/vm/nightly-ml/nightly.sh
sudo install -m 0644 src/orchestrator/nightly_ml.py /opt/agent-host/chief-orch-runtime/src/orchestrator/nightly_ml.py
sudo install -m 0644 src/orchestrator/mask.py /opt/agent-host/chief-orch-runtime/src/orchestrator/mask.py
sudo install -m 0644 deploy/vm/nightly-ml/nightly-ml-training.service /etc/systemd/system/nightly-ml-training.service
sudo install -m 0644 deploy/vm/nightly-ml/nightly-ml-training.timer /etc/systemd/system/nightly-ml-training.timer
sudo systemctl daemon-reload
```

## Dry-Run Verification (0 Colab units)
Verifies pinned locked eval v2 SHA-256 (start & end) and imports `orchestrator.nightly_ml` and `orchestrator.mask`:
```bash
bash /opt/agent-host/chief-orch-runtime/deploy/vm/nightly-ml/nightly.sh --dry-run
```

## Enabling the Timer (owner approval required)
Do **not** enable the timer during CI or automated PR verification. When the owner approves activation:
```bash
sudo systemctl enable --now nightly-ml-training.timer
sudo systemctl list-timers nightly-ml-training.timer
```
