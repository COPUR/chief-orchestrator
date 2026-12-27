---
id: sizing
name: "Sizing with COSMIC function points and story points"
description: "Use when estimating the size of a backlog item, card, feature or work package, or when choosing between Story Points and COSMIC Function Points (CFP, ISO 19761) for grooming, velocity, measuring output/quality trend, outsourcing earned value, or literature-based effort estimation."
paths:
  - "**/*"
always_apply: true
roles:
  - chief
  - business-architect
  - drafter
  - subagent_worker
  - gate_a_checker
  - gate_b_reviewer
---
# Sizing with COSMIC Function Points (CFP) and Story Points (SP)

Use Story Points and CFP together, at different points of the flow, rather than treating one as a substitute for the other. SP is subjective and relative; CFP (ISO 19761 / COSMIC) is an objective, repeatable functional-size standard.

## Which metric, when
- **Story Points (SP)** — subjective, fast, relative. Use for backlog grooming and for splitting user stories into right-sized slices in sizing meetings, and for a single squad's velocity and capacity planning. Do **not** use SP as an absolute measure to compare across teams or for contracts; it has no standard and is estimated intuitively, so it drifts between people and teams.
- **COSMIC Function Points (CFP)** — objective, standard (ISO 19761), repeatable. Use to measure the **amount and quality trend of a squad's delivered output** over time, for **outsourcing / contract earned value and deliverable sizing**, and as the input to **literature-based effort estimation**.

## Measuring CFP (ISO 19761 / COSMIC)
1. Identify the **functional processes** — each is triggered by one event or user action.
2. For each functional process, count its **data movements**, of four types: **Entry (E)**, **Exit (X)**, **Read (R)**, **Write (W)**. Each data movement counts as 1 CFP.
3. CFP of a process = sum of its E/X/R/W movements (a functional process has at least 2). CFP of the item = sum over all its functional processes.
4. CFP measures **functional size only** — it excludes technical, quality and other non-functional effort. Pair it with effort estimation; never equate CFP with effort or with difficulty.

## Effort estimation from CFP (simple linear regression)
- Model: **Effort = β0 + (β1 × CFP)**, where β0 is the fixed per-item cost and β1 is the marginal cost per CFP.
- **Calibrate β0 and β1 on your own historical `(CFP, actual effort)` pairs.** Report R² and the slope p-value so the model's strength is auditable.
- Reference industry example (illustrative only, always recalibrate locally): β0 ≈ 1.8, β1 ≈ 0.92, R² ≈ 0.78, slope p ≈ 0.0001.
- Treat the point estimate as advisory: plot CFP vs effort and inspect for outliers and non-linearity before trusting it. A high R² alone is not enough.

## Recording a size estimate on a card / work item
- State the **CFP with its breakdown** (the functional processes and their E/X/R/W counts) so it is auditable and readable by a customer, not an unexplained number.
- If SP is also used, state it **separately** and label it as grooming/velocity-only, not a cross-team or contractual absolute.
- Always cite the method (COSMIC / ISO 19761) next to the number so the estimate is meaningful and traceable to established literature.

## Reference
Ertaban, Gezgin, Bağrıyanık (Turkcell), Albey (Özyeğin), Karahoca (Bahçeşehir) — "Using COSMIC Function Points and Story Points Together in Agile Frameworks" / "Çevik Yöntemlerde Cosmic İşlev Puanı ve Hikaye Puanının Birlikte Kullanımı".
