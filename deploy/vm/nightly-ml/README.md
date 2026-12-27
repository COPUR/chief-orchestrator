# Nightly ML Training Systemd Timer (PLT-165)

Portable Linux VM systemd user unit and timer for the nightly ML training pipeline (`UC-PLT-62 / PLT-FS-13 / PLT-F95`).

## Files
- `nightly-ml-training.service`: oneshot service invoking `deploy/vm/nightly-ml/nightly.sh`.
- `nightly-ml-training.timer`: schedules daily execution at `01:00:00 Europe/Istanbul` with `Persistent=false`.
- `nightly.sh`: pinned locked eval v2 SHA-256 verification (start and end, no env override), `flock` overlap guard, Pro+ unit budget guard (default `10`), and guaranteed runtime teardown trap.

## Installation (owner-approved cutover only)
```bash
mkdir -p ~/.config/systemd/user
cp deploy/vm/nightly-ml/nightly-ml-training.service ~/.config/systemd/user/
cp deploy/vm/nightly-ml/nightly-ml-training.timer ~/.config/systemd/user/
systemctl --user daemon-reload
```

## Dry-Run Verification (0 Colab units)
```bash
bash deploy/vm/nightly-ml/nightly.sh --dry-run
```

## Enabling the Timer (owner approval required)
Do **not** enable the timer during CI or automated PR verification. When the owner approves activation:
```bash
systemctl --user enable --now nightly-ml-training.timer
systemctl --user list-timers nightly-ml-training.timer
```
