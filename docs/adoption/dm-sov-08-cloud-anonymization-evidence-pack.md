# DM-SOV 8/14 — Cloud Anonymization & Rented Runtime Run Evidence Pack (`ORCH-42`)

- **Traceability**: `ORCH-42` / `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-42`
- **Epic**: Decision-Model Data Sovereignty (`DM-SOV 8/14`, empirical evidence audit of historical cloud-masking and rented GPU runs)
- **Implementation Module**: `src/orchestrator/decision_llm/cloud_anonymization_evidence.py` (configured solely via `cfg["cloud_anonymization_evidence"]` in `src/orchestrator/config.py`)
- **Governance Rule**: Every mandatory control is marked strictly **`evidenced`** or **`not_evidenced`** from real run artifacts; `gate_article_claims()` blocks claiming any `not_evidenced` control as active in published articles or external summaries.

---

## 1. Audited Source Artifacts

1. **`EL-86` Cloud-Masking Pipeline & Read-Only Audit Records** (`colab-pipeline/run3/export.sh`, `colab-pipeline/run3/launch1.py`, `colab-pipeline/run3/run_stage1.py`, `colab-pipeline/orch17-pipeline/mask.py` `colab-mask-0.1`, and `EL-89` audit summary of `colab-masked/run3/leak_report.json` & `stage1.log`).
2. **Rented L4 Training & Hardened VM Run Records** (`colab-data/SHA256SUMS.mac`, `colab-data/SHA256SUMS.vm`, `colab-data/run4data/build_stats.json`, `colab-data/run4-results/train.log`, `colab-data/run4-results/results.json`, `colab-data/run5-bundle/run5_driver.sh`, `colab-data/run5-bundle/launch5.py`, `colab-data/run5-out/driver.log`, `colab-data/run5-out/train.log`, `colab-data/run5-out.SHA256SUMS`, `colab-data/nightly-runs/*/bundle/IN.SHA256SUMS`, `deploy/vm/nightly-ml/nightly.sh`, and `src/orchestrator/nightly_ml.py`).

---

## 2. Six-Control Evidence Matrix (`evidenced` vs. `not_evidenced`)

### 2.1 Phase A — `EL-86` Cloud-Side Anonymization Run (`el86_run3_cloud_masking_as_ran`)

When masking (`colab-mask-0.1`) executed *inside* the rented Colab CPU runtime on `el86-export.tar.gz`:

| Control ID | Status | Concrete Evidence from Run Records & Scripts | Verified Gap / Reason Where `not_evidenced` | Article Active Claim Allowed? |
|---|---|---|---|---|
| `secret_file_exclusion` | **`evidenced`** | `run3/export.sh:34` excluded `.env`, `*token*`, `*secret*`, `*credential*`, `*keychain*`, `*password*`, and `*.(pem\|key\|p12\|pfx\|keystore\|jks)` before `tar`; `mask.py:19-25,210-237` re-enforced `SECRET_FILE` on `extract` and `iter_files` (`skipped_secret_or_unsafe: 0` in `run3`). | None — exclusion by filename selection ran both before archiving and during extraction. | **`true`** |
| `exact_uploaded_file_list` | **`not_evidenced`** | `run3/launch1.py:5-6` reassembled `part_a? -> el86-export.tar.gz` and printed `sha256` on stdout inside Colab; `mask.py` wrote post-mask `MANIFEST.json`. | Neither `list.txt` nor a signed pre-upload SHA-256 manifest of the uploaded raw archive members was retained in permanent run records (`ORCH-36` remediates prospectively). | **`false`** |
| `transport_security` | **`evidenced`** | `google-colab-cli==0.8.1` (`colab_cli/client.py:Prod`) uses `https://colab.research.google.com`, `https://colab.pa.googleapis.com`, and `https://colaboratory.googleapis.com` over TLS for all `upload`, `exec`, and `download` calls. | Note: TLS in transit is evidenced; client-side envelope encryption with customer-managed keys (`DM-SOV 3/14`) was **not** active and must remain roadmap-only. | **`true`** *(TLS transport only)* |
| `runtime_teardown` | **`not_evidenced`** | `run3/launch1.py`, `launch2.py`, and `run_stage1.py` launched detached `nohup` jobs without an automated `colab stop` `EXIT` trap or logged termination timestamp. | `EL-89` read-only audit recorded *"Runtime wiped after pull-back: NOT VERIFIED — no wipe step was found in the reviewed scripts."* | **`false`** |
| `no_data_left_behind` | **`not_evidenced`** | `run3/run_stage1.py:18-42` extracted raw transcripts into `/content/work/raw` and built `/content/work/masked*`, pulling back `stage1_out.tgz` and `masked3.tar.gz` without deleting `/content/work/raw`. | No post-run deletion or zero-remaining-file verification ran on `/content` before VM expiration (`ORCH-39` remediates prospectively). | **`false`** |
| `owner_only_access` | **`not_evidenced`** | Single-user OAuth keyring sign-in on the host (`colab-vm`) was used to allocate the session. | No per-run cloud IAM ACL snapshot, approved-region check, or MFA attestation artifact was captured from the rented runtime (`ORCH-38` remediates prospectively). | **`false`** |

### 2.2 Phase B — Hardened Local-Prep & Rented L4 Runs (`el122_run5_and_nightly_l4_hardened`)

After moving masking + the triple leak gate locally prior to upload (`run4`, `EL-122 run5`, and `PLT-165` nightly L4):

| Control ID | Status | Concrete Evidence & Verified SHA-256 Digests | Verified Gap / Reason Where `not_evidenced` | Article Active Claim Allowed? |
|---|---|---|---|---|
| `secret_file_exclusion` | **`evidenced`** | `src/orchestrator/nightly_ml.py:865-975` (`build_upload_bundle`) stages only whitelisted training scripts, locked eval, `keep_or_revert_v2.json`, champion weights, and masked `train_sft.jsonl`/`dpo.jsonl`, gated by `mask.py` + `gitleaks` + extended/name rules before `colab new`. `run4data/build_stats.json` (`sha256: f5a9a9a7f0d8d31cc980337db3e30da696aaef12b02f9b12be8e4df2bd355bfe`). | None. | **`true`** |
| `exact_uploaded_file_list` | **`evidenced`** | `run5-out/driver.log` (`sha256: c4e1c89cb932056537cfcf0bc9fee307caffdb0a6b7a499ad01d5eb7c51cd141`) logs exact `parts/r5part_00`..`parts/r5part_10` uploads and `launch5.py` verifies `run5_in.tgz` (`sha256: 32ad4e76762d55d4361fc2568c8cb44886acf4a6bedd9d7b04130f10c93344da`) + inner member digests; `nightly-runs/20261231T220006Z/bundle/IN.SHA256SUMS` pins `in.tgz` (`d045a45f...`) and `in.part000`..`in.part011`. | Four-eyes HMAC signature (`ORCH-36`) is still prospective until wired into the live systemd timer. | **`true`** *(exact file list & SHA-256s)* |
| `transport_security` | **`evidenced`** | `google-colab-cli==0.8.1` HTTPS/TLS transport + remote SHA-256 verification on arrival (`launch.py:12` `sha256sum -c IN.SHA256SUMS`); `run5-out/train.log` (`sha256: 51a0368c66b975ad81b59fe0099fd2e7ae04abe33d1a8ccc7cd09ff9fafdcc0c`). | Client-side encryption at rest with owner keys (`DM-SOV 3/14`) remains roadmap-only. | **`true`** *(HTTPS/TLS + SHA-256 integrity)* |
| `runtime_teardown` | **`evidenced`** | `run5-out/driver.log` records `[colab] Stopping session 'el122-run5'... [colab] Session terminated.` and `2026-12-24T08:32:07Z units_after: Usage rate: 0.00/hr Active assignments: 0`; `deploy/vm/nightly-ml/nightly.sh:45-64` + `src/orchestrator/nightly_ml.py:1145` enforce `trap cleanup EXIT` and `finally: adapter.delete_runtime(runtime_id)`. | None for session termination. | **`true`** |
| `no_data_left_behind` | **`not_evidenced`** | `run5_driver.sh` and `nightly_ml.py` terminate the ephemeral runtime (`Active assignments: 0`), releasing the provider container. | Neither `run5` nor historical `nightly-runs` captured an in-session overwrite/delete + zero-remaining-files listing of `/content` before `colab stop`, and the cloud provider issues no media-sanitization proof (`ORCH-39` closes in-session zero-file verification once wired live). | **`false`** |
| `owner_only_access` | **`not_evidenced`** | Host OAuth token sits in a `0600` single-user file and `NIGHTLY_ML_DRY_RUN_DRIVE=1` skips shared Drive writes. | No machine-verifiable cloud IAM sharing (`owner_only`), approved-region attestation, or MFA proof was logged from the remote Colab runtime during `run4`/`run5` (`ORCH-38` closes this gate once wired live). | **`false`** |

---

## 3. Article Update Rules (Enforced by `gate_article_claims`)

No decision-model article manuscript lives inside `COPUR/chief-orchestrator` (external article drafts referenced in `DM-SOV 13/14` & `14/14` live off-repo and are maintained by the owner). Whenever any decision-model article, architecture brief, or external summary is updated from this evidence pack, `gate_article_claims()` enforces:

1. **Permitted as evidenced (`active_in_run`)**:
   - **Secret-file exclusion** by filename/extension pattern + pre-upload triple leak-scan gate (`0` findings required).
   - **TLS transport security** (`HTTPS`) and **end-to-end `SHA-256` bundle integrity** (plus **exact uploaded file & chunk lists** and **automatic `colab stop` runtime teardown** for post-`EL-122` / `PLT-165` runs).
2. **Forbidden as active claims (`not_evidenced` — must stay labelled `roadmap` or `target architecture`)**:
   - **Verified zero data left behind on remote cloud storage** (until `ORCH-39` pre-teardown zero-file verification evidence is captured on live runs; provider disk sanitization remains outside tenant visibility).
   - **Cryptographically attested owner-only cloud IAM sharing, approved-region pinning, and MFA** on historical Colab runs (until `ORCH-38` runtime sovereignty attestation is active in production runs).
   - **Exact pre-upload file manifest on the historical `EL-86` cloud-masking run** and **client-side encryption with customer-held keys (`DM-SOV 3/14`)**.
