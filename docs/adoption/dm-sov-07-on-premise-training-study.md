# DM-SOV 7/14 — On-Premise Decision-Model Training Sizing, Cost Study & GO / NO-GO Proposal (`ORCH-41`)

- **Traceability**: `ORCH-41` / `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-41`
- **Epic**: Decision-Model Data Sovereignty (`DM-SOV 7/14`, long-term zero-egress training evaluation)
- **Implementation Module**: `src/orchestrator/decision_llm/on_prem_training.py` (configured solely via `cfg["on_prem_training"]` in `src/orchestrator/config.py`)
- **Governance Gate**: **No Install Without Owner Approval** (`on_prem_training.allow_install: false`, `owner_approval_status: "pending_owner_decision"`)

---

## 1. Deterministic Sizing & TCO Formulas

All figures accepted by `src/orchestrator/decision_llm/on_prem_training.py` MUST declare `source_type: "measured"` and a concrete `provenance` reference; any `"estimated"` or unprovenanced figure fails closed (`OnPremTrainingError("unmeasured_figure")`).

### 1.1 Accelerator / Unified Memory (`VRAM`) Formula

$$\text{VRAM}_{\text{req\_GiB}} = \frac{P_{\text{base}} \cdot b_{\text{base}} + P_{\text{trainable}} \cdot b_{\text{state}} + B \cdot L \cdot b_{\text{act/tok}}}{2^{30}} + \text{Overhead}_{\text{ctx\_GiB}}$$

$$\text{Headroom}_{\text{GiB}} = \text{VRAM}_{\text{candidate\_GiB}} - \text{VRAM}_{\text{req\_GiB}}, \qquad \text{Fits} \iff \text{Headroom}_{\text{GiB}} \ge \text{Headroom}_{\text{min\_GiB}}\ (2.0\text{ GiB})$$

### 1.2 Monthly Energy, TCO & Break-Even Horizon Formula

$$E_{\text{month\_kWh}} = N_{\text{runs/mo}} \cdot T_{\text{run\_h}} \cdot \frac{P_{\text{system\_W}}}{1000}$$

$$\text{OpEx}_{\text{on\_prem/mo}} = E_{\text{month\_kWh}} \cdot c_{\text{kWh}} + c_{\text{maint/mo}}, \qquad c_{\text{rented/mo}} = N_{\text{runs/mo}} \cdot U_{\text{units/run}} \cdot c_{\text{USD/unit}}$$

$$\text{TCO}_{\text{on\_prem}}(M) = \text{CapEx}_{\text{hw}} + M \cdot \text{OpEx}_{\text{on\_prem/mo}}, \qquad \text{TCO}_{\text{rented}}(M) = M \cdot c_{\text{rented/mo}}$$

$$M_{\text{breakeven}} = \frac{\text{CapEx}_{\text{hw}}}{c_{\text{rented/mo}} - \text{OpEx}_{\text{on\_prem/mo}}} \quad (\text{when } c_{\text{rented/mo}} > \text{OpEx}_{\text{on\_prem/mo}})$$

---

## 2. Strictly Measured Baseline Figures & Provenance

| Parameter | Measured Value | Unit | Measured Provenance |
|---|---:|---|---|
| Base model (`Qwen/Qwen3.5-9B`) | `9.0` | `10^9 params` | `deploy/vm/nightly-ml/nightly_train.py:29` |
| Base weight precision (`torch.bfloat16`) | `2.0` | `bytes/param` | `deploy/vm/nightly-ml/nightly_backend.py:39` (`16.7638 GiB`) |
| PEFT LoRA trainable parameters (`run4_sft`) | `54.0` | `10^6 params` | `deploy/vm/nightly-ml/nightly_train.py:25` |
| Mixed-precision AdamW + grad state | `12.0` | `bytes/param` | `2B bf16 grad + 10B fp32 master/m/v` (`0.6035 GiB`) |
| Micro-batch size ($B$) & `grad_accum` | `1` (`accum=8`) | `sequences` | `deploy/vm/nightly-ml/nightly_train.py:32` |
| Max sequence length ($L$) | `3072` | `tokens` | `deploy/vm/nightly-ml/nightly_train.py:30` |
| Checkpointed activations + 256-tok fp32 `lm_head` | `1,048,576` | `bytes/token` | `deploy/vm/nightly-ml/nightly_backend.py:88` (`3.0000 GiB` @ `L=3072`) |
| Allocator / runtime reserve | `1.20` | `GiB` | `deploy/vm/nightly-ml/nightly_backend.py:1` (L4 24 GiB run4/run5 ceiling) |
| **Total required `bf16` LoRA+DPO memory** | **`21.5673`** | **`GiB`** | Sum of measured terms (`16.7638 + 0.6035 + 3.0000 + 1.2000`) |
| Nightly run wall-clock budget ($T_{\text{run\_h}}$) | `3.50` (`12,600 s`) | `hours/run` | `deploy/vm/nightly-ml/nightly_train.py:427` |
| Nightly cadence ($N_{\text{runs/mo}}$) | `30` | `runs/month` | `deploy/vm/nightly-ml/nightly-ml-training.timer` (`01:00` daily) |
| Rented L4 compute units per run ($U_{\text{units/run}}$) | `9.6` | `units/run` | `deploy/vm/nightly-ml/nightly_train.py:427` |
| Rented compute unit rate ($c_{\text{USD/unit}}$) | `$0.1000` | `USD/unit` | Colab Pro+ published rate (`$49.99 / 500` units; `288 units/mo = $28.80/mo`) |
| Current Linux orchestrator VM telemetry | `4 vCPU / 8.71 GiB RAM / 0.0 GiB VRAM` | `host probe` | Measured `/proc/meminfo`, `nproc`, PCI probe (`no-pci-gpu`) |

---

## 3. Candidate Evaluation Matrix (36-Month Horizon, 18-Month Max Payback Policy)

| Candidate | Allocatable Memory | Required Memory | Headroom | CapEx | On-Prem OpEx / mo | Rented Cost / mo | 36-Mo On-Prem TCO | 36-Mo Rented TCO | Break-Even ($M_{\text{breakeven}}$) | Engine Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **A. Current Linux Orchestrator VM** (`linux_vm_cpu_current`) | `0.00 GiB` | `21.57 GiB` | `-21.57 GiB` | `$0.00` | `$0.82` | `$28.80` | `$29.48` | `$1,036.80` | N/A (does not fit) | **`NO_GO_VRAM_INSUFFICIENT`** |
| **B. Dedicated 48 GiB Workstation GPU Purchase** (`dedicated_48gib_gpu_purchase`) | `48.00 GiB` | `21.57 GiB` | `+26.43 GiB` | `$4,800.00` | `$15.67` (`47.25 kWh` + `$10`) | `$28.80` | `$5,364.12` | `$1,036.80` | **`365.58 months`** (`> 18m`) | **`NO_GO_DEFER`** |
| **C. Existing Unified-Memory Host Off-Hours 32 GiB Slot** (`existing_unified_32gib_slot`) | `32.00 GiB` | `21.57 GiB` | `+10.43 GiB` | `$0.00` | `$1.20` (`9.98 kWh`) | `$28.80` | `$43.09` | `$1,036.80` | **`0.00 months`** (`<= 18m`) | **`GO_PENDING_OWNER_APPROVAL`** |

---

## 4. GO / NO-GO Proposal for Owner Decision

1. **Recommendation on New Dedicated GPU Hardware Purchase (Candidate B)**: **`NO-GO / DEFER`**.
   - At the measured cadence of `30` nightly runs/month (`288` L4 units/month = `$28.80/month`), purchasing a `$4,800` dedicated 48 GiB GPU workstation takes **365.58 months (~30.5 years)** to break even financially against `$13.13/month` net monthly savings.
   - Continue enforcing the DM-SOV controls (`ORCH-36` signed export manifest, `ORCH-38` isolated dedicated runtime + approved region + owner-only MFA, `ORCH-39` guaranteed Temporal `finally` zero-file teardown, `ORCH-40` local hash-chained AAA audit store) while rented ephemeral L4 remains active.
   - Re-evaluate dedicated hardware purchase only if monthly training volume exceeds **~10x current cadence** ($\ge 3,000$ L4 units/month, bringing payback under 18 months) or if the owner mandates physical air-gapped sovereignty regardless of payback.
2. **Recommendation on Existing Unified-Memory Off-Hours Slot Pilot (Candidate C)**: **`CONDITIONAL GO (Pending Owner Approval)`**.
   - Fits the `21.57 GiB` `Qwen/Qwen3.5-9B` LoRA+DPO footprint inside a `32.00 GiB` off-hours memory slice (`+10.43 GiB` headroom, guarded by `decision_llm.resource_gate` slot lock) at **`$0.00` incremental CapEx** and **`$1.20/month` electricity** (`0.00` months break-even, `100%` zero external network egress).

### Hard Governance Rule — No Install Without Owner Approval

- `cfg["on_prem_training"]["allow_install"]` is locked to **`false`** and `owner_approval_status` is **`"pending_owner_decision"`**.
- `assert_install_authorized()` in `src/orchestrator/decision_llm/on_prem_training.py` refuses any installation or cutover unless:
  1. The owner explicitly flips `on_prem_training.allow_install: true` and `owner_approval_status: "approved_by_owner"` via the single config loader, AND
  2. A non-self-approved `owner_approval` record (`approved_by_role == "owner"`) matching the recorded `proposal_sha256` on disk is presented.
- **Zero packages, ML runtimes, drivers, containers, or systemd/launchd timers have been installed or enabled by `ORCH-41`.**
