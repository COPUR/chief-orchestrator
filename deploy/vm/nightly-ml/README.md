# Nightly ML Training Systemd Timer (PLT-165)

Portable Linux VM systemd system unit and timer for the nightly ML training pipeline (`UC-PLT-62 / PLT-FS-13 / PLT-F95`), following `INTERFACE.md` and `DATA_SOURCE.md`.

## Files
- `nightly_prep.py`, `nightly_train.py`, `nightly_backend.py`: byte-identical DS pipeline scripts.
- `launch.py`, `status.py`: INTERFACE step 2 remote Colab launch & status polling scripts.
- `nightly.sh`: pinned locked eval v2 SHA-256 verification (start and end, no env override), `flock` overlap guard, 10-unit guard, L4-only, and guaranteed `colab stop --session` teardown trap.
- `nightly-ml-training.service`: system oneshot unit (`User=__NIGHTLY_ML_USER__` and `Environment=PATH=` filled at install; zero personal usernames in repo).
- `nightly-ml-training.timer`: daily `01:00:00 Europe/Istanbul`, `Persistent=false`.

## Installation (owner-approved cutover only)
Install into `/opt/agent-host/nightly-ml` (never overwrite the live orchestrator runtime's `mask.py`, and never commit `name_rules.json`, data, eval, or rule files):
```bash
NIGHTLY_USER="$(id -un)"
NIGHTLY_HOME="$HOME"
sudo install -d /opt/agent-host/nightly-ml/src/orchestrator
sudo install -m 0755 deploy/vm/nightly-ml/nightly.sh /opt/agent-host/nightly-ml/nightly.sh
sudo install -m 0644 deploy/vm/nightly-ml/nightly_prep.py /opt/agent-host/nightly-ml/nightly_prep.py
sudo install -m 0644 deploy/vm/nightly-ml/nightly_train.py /opt/agent-host/nightly-ml/nightly_train.py
sudo install -m 0644 deploy/vm/nightly-ml/nightly_backend.py /opt/agent-host/nightly-ml/nightly_backend.py
sudo install -m 0644 deploy/vm/nightly-ml/launch.py /opt/agent-host/nightly-ml/launch.py
sudo install -m 0644 deploy/vm/nightly-ml/status.py /opt/agent-host/nightly-ml/status.py
sudo install -m 0644 src/orchestrator/nightly_ml.py /opt/agent-host/nightly-ml/src/orchestrator/nightly_ml.py
sudo install -m 0644 src/orchestrator/mask.py /opt/agent-host/nightly-ml/src/orchestrator/mask.py
printf '' | sudo tee /opt/agent-host/nightly-ml/src/orchestrator/__init__.py >/dev/null
sed -e "s|__NIGHTLY_ML_USER__|${NIGHTLY_USER}|g" -e "s|__NIGHTLY_ML_HOME__|${NIGHTLY_HOME}|g" \
  deploy/vm/nightly-ml/nightly-ml-training.service | sudo tee /etc/systemd/system/nightly-ml-training.service >/dev/null
sudo install -m 0644 deploy/vm/nightly-ml/nightly-ml-training.timer /etc/systemd/system/nightly-ml-training.timer
sudo systemctl daemon-reload
```

## Enabling the Timer (owner approval required)
Do **not** enable the timer during CI or automated PR verification. When the owner approves activation:
```bash
sudo systemctl enable --now nightly-ml-training.timer
sudo systemctl list-timers nightly-ml-training.timer
```

## Leak findings

Preparation redacts matched content when a leak gate finds a match, or drops the record if redaction cannot be proven safe.
The full triple gate is then run again, and records with surviving matches are dropped.
The same remediation runs if the pre-upload gate finds a match in prepared training data.
Local value-free reports are written to `leak_report.json` (and, if needed, `upload_leak_report.json`) in the run directory,
outside the upload bundle. Findings also appear in the service log and the existing run notification.
Scanner failures, locked-evaluation integrity failures, and findings in immutable upload files still prevent an upload.
Locked evaluation data and keep-or-revert rules are not changed by this remediation.

## L4 assignment retries
Colab L4 assignment retries transient failures for up to 12 minutes, using exponential backoff with jitter.
Each backoff is capped at 120 seconds. No other GPU or CPU runtime is requested.
Retries preserve the Colab CLI notebook hash so an uncertain assignment can be reconciled.
If the assignment budget expires, the run releases any runtime belonging to that assignment,
does not start training, and sends a notification with the failure reason.
Runtime and assignment exceptions are logged with the exception type and a redacted message.
