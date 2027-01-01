# Legacy Unreviewed (`PR`-less) Main-Branch Commits Inventory — Preserve History (`PLT-67`)

- **Card**: `PLT-67` (`iqw0r6h8wcr9a8e51wzfbbkn`)
- **Linked Human Decision Card**: `DEC-41` (`Proposed` — closure belongs exclusively to `product-owner`)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-67` · `UC-PLT-42` / `PLT-FS-07` / `PLT-F50`
- **Workflow ID Pattern**: `/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/unreviewed-main-commits/v01/inventory-legacy-commits`
- **Read-Only Scan Baseline**: `2026-12-03` (`UTC+3`) across `20` EV PnC repositories (`96` commits total)
- **Enforcement Module**: `src/orchestrator/legacy_prless_inventory.py` (`orchestrator.config.legacy_prless_inventory_env`)

---

## 1. Governance Decision & Non-Deletion Invariants (`2026-12-03`)

1. **Future Direct Pushes Forbidden**: All changes to `main` across every EV PnC repository MUST enter through a reviewed Pull Request merged by `cicd-agent` or `product-owner` (`OPS-RULES` Rule 5).
2. **Historical Commits Are Never Deleted (`silinmez`)**: None of the `96` historical commits listed below may be deleted or force-pushed (`PRLESS_INV_HISTORY_DELETION_FORBIDDEN`). Any revert requires a separate `Accepted` `DEC-<n>` decision by `product-owner` (`PRLESS_INV_REVERT_REQUIRES_SEPARATE_PO_DEC`).
3. **Epistemic Honesty (`doğrulanamadı`)**: Whenever a commit record is incomplete or unverified, it MUST be explicitly marked `doğrulanamadı` rather than guessed.
4. **`DEC-41` Remains Open for `product-owner`**: This inventory satisfies `PLT-67` and attaches the verified 20-repository / 96-commit evidence note without closing `DEC-41` (`PRLESS_INV_ONLY_PO_CAN_CLOSE_DEC`).

---

## 2. Per-Repository Summary (`20` Repositories, `96` Commits)

| Repository | PR-less Commit Count | Latest PR-less Short SHA |
| :--- | :---: | :--- |
| `COPUR/EV_PNC_docs` | `7` | `1529ef3` |
| `COPUR/EV_PNC_infra` | `6` | `8d2b54e` |
| `COPUR/EV_PNC_infra-modules` | `5` | `f00e29f` |
| `COPUR/EV_PNC_simulator` | `4` | `9c46fb9` |
| `COPUR/EV_PNC_ocpi-model` | `6` | `4877a05` |
| `COPUR/EV_PNC_ocpi-emsp` | `5` | `c96f957` |
| `COPUR/EV_PNC_hub-contracts` | `4` | `c0c42d9` |
| `COPUR/EV_PNC_hub-gateway` | `4` | `c834fce` |
| `COPUR/EV_PnC_Consent_contracts` | `9` | `de3297d` |
| `COPUR/EV_PnC_Consent_registry` | `5` | `5d32cfd` |
| `COPUR/EV_PnC_Consent_decision` | `6` | `fef9bf6` |
| `COPUR/EV_PnC_Consent_docs` | `6` | `9e53d08` |
| `COPUR/EV_PnC_Consent_testkit` | `4` | `66ffb59` |
| `COPUR/EV_PnC_Consent_infra` | `5` | `9eb3fba` |
| `COPUR/EV_PNC_telemetry` | `4` | `98e3770` |
| `COPUR/EV_PNC_pilot-analytics` | `4` | `ce31fe3` |
| `COPUR/EV_PNC_planner` | `3` | `a9d5b9b` |
| `COPUR/EV_PNC_payments` | `3` | `1194bd0` |
| `COPUR/EV_PNC_invoicing` | `3` | `b6bb6d1` |
| `COPUR/EV_PNC_loyalty` | `3` | `1ec7d58` |

---

## 3. Full 96-Commit Read-Only Inventory (`UTC+3`)

| # | Repository | Short SHA | Timestamp (`UTC+3`) | Author Role | Subject | Commit Link |
| :---: | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `COPUR/EV_PNC_docs` | `1529ef3` | `2026-12-02 06:37:37 UTC+3` | `owner` | chore(arch): enforce ADR-0021/0022/0023 guardrails and port docs/packaging validators to Go 1.27 | [1529ef3](https://github.com/COPUR/EV_PNC_docs/commit/1529ef3e63291430e318f3dfbf56e9f3656f98d8) |
| 2 | `COPUR/EV_PNC_docs` | `bee0700` | `2026-11-30 12:12:48 UTC+3` | `owner` | docs(architecture): render PlantUML SVGs, embed diagrams, and align ADR-0020/X-12 docs | [bee0700](https://github.com/COPUR/EV_PNC_docs/commit/bee0700515ede8618afea96f99f5330ca7116960) |
| 3 | `COPUR/EV_PNC_docs` | `aea4d3f` | `2026-11-30 11:47:15 UTC+3` | `owner` | docs(governance): record ADR-0020 Turkiye dual-region Managed K8s baseline (P1-02) | [aea4d3f](https://github.com/COPUR/EV_PNC_docs/commit/aea4d3fda04e90c43f89e70d86d7a4befba69b53) |
| 4 | `COPUR/EV_PNC_docs` | `d633960` | `2026-11-30 11:11:08 UTC+3` | `owner` | docs(architecture): add 9-pillar sync/async PlantUML blueprint and RFC 8594 API versioning & sunset policy | [d633960](https://github.com/COPUR/EV_PNC_docs/commit/d633960e31a1d85bc5b2b64f2571a9b114266a32) |
| 5 | `COPUR/EV_PNC_docs` | `40ee49e` | `2026-11-30 01:55:36 UTC+3` | `owner` | docs(platform): add ADRs, vehicle integration, pilot specs, packaging check, and MkDocs setup | [40ee49e](https://github.com/COPUR/EV_PNC_docs/commit/40ee49e07b25f3cc1ba14d00717aac2a5ed54e49) |
| 6 | `COPUR/EV_PNC_docs` | `71b235c` | `2026-10-25 09:55:16 UTC+3` | `owner` | Add starter README | [71b235c](https://github.com/COPUR/EV_PNC_docs/commit/71b235c23329cf82d2c249be3ad9f6e97d3449ab) |
| 7 | `COPUR/EV_PNC_docs` | `669b49f` | `2026-10-25 09:55:12 UTC+3` | `owner` | Initial commit | [669b49f](https://github.com/COPUR/EV_PNC_docs/commit/669b49fbe8040cedd03a1db01386d13b841a26d6) |
| 8 | `COPUR/EV_PNC_infra` | `8d2b54e` | `2026-12-02 06:39:55 UTC+3` | `owner` | chore(arch): port platform infra validator to Go 1.27 (ADR-0021 zero-Python) | [8d2b54e](https://github.com/COPUR/EV_PNC_infra/commit/8d2b54ec4278f1082a0a7d38c7a8ea77d5674043) |
| 9 | `COPUR/EV_PNC_infra` | `c6d1912` | `2026-11-30 12:13:15 UTC+3` | `owner` | docs(readme): document ADR-0020 P1-02 dual-region baseline, TR-17 runbook, and infra checks | [c6d1912](https://github.com/COPUR/EV_PNC_infra/commit/c6d19127dc56e9011920563d5629cab40899c932) |
| 10 | `COPUR/EV_PNC_infra` | `6f03582` | `2026-11-30 11:47:19 UTC+3` | `owner` | docs(runbooks): record P1-02 dual-region baseline and TR-17 static egress onboarding | [6f03582](https://github.com/COPUR/EV_PNC_infra/commit/6f03582fc8ad35b78ec1f8aff223edd9eb7b867f) |
| 11 | `COPUR/EV_PNC_infra` | `649f998` | `2026-11-30 01:55:41 UTC+3` | `owner` | feat(infra): add Terraform envs, egress allowlist, Vault partitions, ArgoCD ApplicationSet, and SLO rules | [649f998](https://github.com/COPUR/EV_PNC_infra/commit/649f9986f792a7ae2e4ed841fd186f5f007deb73) |
| 12 | `COPUR/EV_PNC_infra` | `e1f8a2a` | `2026-10-25 09:55:30 UTC+3` | `owner` | Add starter README | [e1f8a2a](https://github.com/COPUR/EV_PNC_infra/commit/e1f8a2a934a0f051ae14a5a1c05c1f51df7dfdc7) |
| 13 | `COPUR/EV_PNC_infra` | `5215219` | `2026-10-25 09:55:27 UTC+3` | `owner` | Initial commit | [5215219](https://github.com/COPUR/EV_PNC_infra/commit/52152194f43a01d4bf751bffd55fa965ba0a72dd) |
| 14 | `COPUR/EV_PNC_infra-modules` | `f00e29f` | `2026-12-02 06:25:47 UTC+3` | `owner` | refactor(infra-modules): port governance CLIs to Go 1.27 and enforce zero-Python gate (ADR-0021) | [f00e29f](https://github.com/COPUR/EV_PNC_infra-modules/commit/f00e29f8dac1ac64220e071509e8bd3d220c6e66) |
| 15 | `COPUR/EV_PNC_infra-modules` | `118a0e3` | `2026-11-30 11:10:56 UTC+3` | `owner` | feat(observability): add shared OTel Collector Helm values and Grafana sync/async API gateway dashboard | [118a0e3](https://github.com/COPUR/EV_PNC_infra-modules/commit/118a0e3056e0168f7d966d8f8d56b46d752e48f9) |
| 16 | `COPUR/EV_PNC_infra-modules` | `cebbc74` | `2026-11-29 20:46:51 UTC+3` | `owner` | feat(infra-modules): add Terraform/Helm modules, packaging checks, reusable CI workflows, and build-artifact audit guardrails | [cebbc74](https://github.com/COPUR/EV_PNC_infra-modules/commit/cebbc745ef14507ed58454941e86cf067812a0b2) |
| 17 | `COPUR/EV_PNC_infra-modules` | `eabc734` | `2026-10-25 09:55:24 UTC+3` | `owner` | Add starter README | [eabc734](https://github.com/COPUR/EV_PNC_infra-modules/commit/eabc7349c71b494f961d81df16f8416de071075c) |
| 18 | `COPUR/EV_PNC_infra-modules` | `be54a3e` | `2026-10-25 09:55:20 UTC+3` | `owner` | Initial commit | [be54a3e](https://github.com/COPUR/EV_PNC_infra-modules/commit/be54a3e0ff8227e3043c7ae0ca1a655abe986b4e) |
| 19 | `COPUR/EV_PNC_simulator` | `9c46fb9` | `2026-12-02 07:08:25 UTC+3` | `owner` | feat(sim): migrate EV_PNC_simulator to Go 1.27 (ADR-0021 Zero-Python) | [9c46fb9](https://github.com/COPUR/EV_PNC_simulator/commit/9c46fb9c0408cb901800b66577b52eab841dc7cb) |
| 20 | `COPUR/EV_PNC_simulator` | `0e5290d` | `2026-11-30 02:03:39 UTC+3` | `owner` | feat(simulator): implement Hubject/GIREVE/CPO/vehicle mocks, TLS harness, tests, and CI | [0e5290d](https://github.com/COPUR/EV_PNC_simulator/commit/0e5290dbf96ce2fc5494d175a9206f24121e1269) |
| 21 | `COPUR/EV_PNC_simulator` | `0744398` | `2026-10-25 09:56:08 UTC+3` | `owner` | Add starter README | [0744398](https://github.com/COPUR/EV_PNC_simulator/commit/074439842bfa11fba4ba14d19054294fe76ee779) |
| 22 | `COPUR/EV_PNC_simulator` | `55f350f` | `2026-10-25 09:56:04 UTC+3` | `owner` | Initial commit | [55f350f](https://github.com/COPUR/EV_PNC_simulator/commit/55f350f1283620c14aa2808e841f9bebfbd70f41) |
| 23 | `COPUR/EV_PNC_ocpi-model` | `4877a05` | `2026-12-02 06:50:58 UTC+3` | `owner` | chore(arch): migrate OCPI schema/code generators to Go 1.27 and drop Python bindings (ADR-0021) | [4877a05](https://github.com/COPUR/EV_PNC_ocpi-model/commit/4877a05213629099047b65e5aa1746366e4b6b7e) |
| 24 | `COPUR/EV_PNC_ocpi-model` | `12ed5ce` | `2026-12-01 20:53:25 UTC+3` | `owner` | fix(build): make tools/gen_python.sh sed replacement portable across macOS and Linux | [12ed5ce](https://github.com/COPUR/EV_PNC_ocpi-model/commit/12ed5ce91354f65068303d049206b528a2644546) |
| 25 | `COPUR/EV_PNC_ocpi-model` | `ee26270` | `2026-11-30 12:13:01 UTC+3` | `owner` | docs(readme): document ADR-0012 rev 0.4 zero-Kotlin bindings and X-03 Avro roadmap | [ee26270](https://github.com/COPUR/EV_PNC_ocpi-model/commit/ee262705c3a4ae2b443c476d0475fa730d527bac) |
| 26 | `COPUR/EV_PNC_ocpi-model` | `8ae5aaf` | `2026-11-30 02:06:15 UTC+3` | `owner` | feat(ocpi-model): add OCPI 2.2.1/2.3 schemas, AsyncAPI contracts, Java/Python/Go codegen, and CI | [8ae5aaf](https://github.com/COPUR/EV_PNC_ocpi-model/commit/8ae5aafd6980b79ff482798b1d0ddc83d0b73466) |
| 27 | `COPUR/EV_PNC_ocpi-model` | `570f4c8` | `2026-10-25 09:55:38 UTC+3` | `owner` | Add starter README | [570f4c8](https://github.com/COPUR/EV_PNC_ocpi-model/commit/570f4c84b337e0a73867b3bf1366ebfc3db2d7d6) |
| 28 | `COPUR/EV_PNC_ocpi-model` | `296e1e3` | `2026-10-25 09:55:34 UTC+3` | `owner` | Initial commit | [296e1e3](https://github.com/COPUR/EV_PNC_ocpi-model/commit/296e1e31c666c015f3b51111e64ac92a400af0b9) |
| 29 | `COPUR/EV_PNC_ocpi-emsp` | `c96f957` | `2026-12-02 07:20:59 UTC+3` | `owner` | chore(ci): pin EV_PNC_infra-modules @f00e29f8 & enforce forbid-python=true | [c96f957](https://github.com/COPUR/EV_PNC_ocpi-emsp/commit/c96f957198e11d42495d431550a3e892e5269bd1) |
| 30 | `COPUR/EV_PNC_ocpi-emsp` | `e75d04c` | `2026-11-30 12:13:04 UTC+3` | `owner` | docs(readme): note ADR-0012 rev 0.4 zero-Kotlin alignment and Apache-2.0 license | [e75d04c](https://github.com/COPUR/EV_PNC_ocpi-emsp/commit/e75d04c40d3e63701aad82423cffba67833c5ef8) |
| 31 | `COPUR/EV_PNC_ocpi-emsp` | `c0466f3` | `2026-11-30 02:04:40 UTC+3` | `owner` | feat(emsp): implement Spring Boot OCPI eMSP service, P1-P3 modules, tests, and CI | [c0466f3](https://github.com/COPUR/EV_PNC_ocpi-emsp/commit/c0466f3973949653f3f1478ad81eef92c106e6fa) |
| 32 | `COPUR/EV_PNC_ocpi-emsp` | `ba49504` | `2026-10-25 09:55:46 UTC+3` | `owner` | Add starter README | [ba49504](https://github.com/COPUR/EV_PNC_ocpi-emsp/commit/ba49504c3b9e688332cd21d10554bbb1bf7bd364) |
| 33 | `COPUR/EV_PNC_ocpi-emsp` | `5f3edc4` | `2026-10-25 09:55:42 UTC+3` | `owner` | Initial commit | [5f3edc4](https://github.com/COPUR/EV_PNC_ocpi-emsp/commit/5f3edc4bcc0567c8f8d0394afd83dde1f09dd93e) |
| 34 | `COPUR/EV_PNC_hub-contracts` | `c0c42d9` | `2026-12-02 06:45:55 UTC+3` | `owner` | chore(arch): migrate hub-contracts drift & profile validators to Go 1.27 (ADR-0021 zero-Python) | [c0c42d9](https://github.com/COPUR/EV_PNC_hub-contracts/commit/c0c42d9f2830f4e92dd4879219d4b3b8aeb1f2f8) |
| 35 | `COPUR/EV_PNC_hub-contracts` | `faf145c` | `2026-11-30 02:06:18 UTC+3` | `owner` | feat(hub-contracts): add Hubject OICP/OPCP and GIREVE specs, profiles, BDD features, and drift CI | [faf145c](https://github.com/COPUR/EV_PNC_hub-contracts/commit/faf145c4da73b04e43d334450fba14a727e3a6d4) |
| 36 | `COPUR/EV_PNC_hub-contracts` | `ffd46a3` | `2026-10-25 09:55:52 UTC+3` | `owner` | Add starter README | [ffd46a3](https://github.com/COPUR/EV_PNC_hub-contracts/commit/ffd46a3dd0cdc8026e0820bd955a034755f72cfe) |
| 37 | `COPUR/EV_PNC_hub-contracts` | `7307005` | `2026-10-25 09:55:49 UTC+3` | `owner` | Initial commit | [7307005](https://github.com/COPUR/EV_PNC_hub-contracts/commit/7307005f17fcd572be3a5da6bc6062cc1157d7a3) |
| 38 | `COPUR/EV_PNC_hub-gateway` | `c834fce` | `2026-12-02 07:20:41 UTC+3` | `owner` | chore(ci): pin EV_PNC_infra-modules @f00e29f8 & enforce forbid-python=true | [c834fce](https://github.com/COPUR/EV_PNC_hub-gateway/commit/c834fcebeb9b0f44a271cd11eb9c58edf195978b) |
| 39 | `COPUR/EV_PNC_hub-gateway` | `bf26634` | `2026-11-30 02:06:21 UTC+3` | `owner` | feat(hub-gateway): implement Hubject/GIREVE/OCHP hub gateway adapters, outbox, tests, and CI | [bf26634](https://github.com/COPUR/EV_PNC_hub-gateway/commit/bf2663489e903dad304f558677228089fdc06a92) |
| 40 | `COPUR/EV_PNC_hub-gateway` | `a713d4c` | `2026-10-25 09:56:00 UTC+3` | `owner` | Add starter README | [a713d4c](https://github.com/COPUR/EV_PNC_hub-gateway/commit/a713d4c6cefae60661faf00e6177b6ee18ca5cb9) |
| 41 | `COPUR/EV_PNC_hub-gateway` | `3090e69` | `2026-10-25 09:55:56 UTC+3` | `owner` | Initial commit | [3090e69](https://github.com/COPUR/EV_PNC_hub-gateway/commit/3090e69728382971bd3f8978cca287b4391066f4) |
| 42 | `COPUR/EV_PnC_Consent_contracts` | `de3297d` | `2026-12-02 06:43:37 UTC+3` | `owner` | chore(arch): migrate Consent contracts & Avro validator to Java 26 + Gradle (ADR-0021 zero-Python) | [de3297d](https://github.com/COPUR/EV_PnC_Consent_contracts/commit/de3297d9ec11eac401019ef8c543e6101109abaa) |
| 43 | `COPUR/EV_PnC_Consent_contracts` | `023a28b` | `2026-11-30 12:12:52 UTC+3` | `owner` | docs(readme): remove Kotlin per ADR-0012 rev 0.4 and document Avro BACKWARD_TRANSITIVE schemas | [023a28b](https://github.com/COPUR/EV_PnC_Consent_contracts/commit/023a28b302089dcd322651dd9fcdb4a891cfee82) |
| 44 | `COPUR/EV_PnC_Consent_contracts` | `a7fc130` | `2026-11-30 11:10:38 UTC+3` | `owner` | feat(avro): add Apicurio BACKWARD_TRANSITIVE Avro schemas and compatibility validator for consent topics | [a7fc130](https://github.com/COPUR/EV_PnC_Consent_contracts/commit/a7fc130ba4adce27245ba574e84fa97c142460d8) |
| 45 | `COPUR/EV_PnC_Consent_contracts` | `b7a50cb` | `2026-11-30 02:03:03 UTC+3` | `owner` | feat(contracts): align AsyncAPI events, contract validation, CI workflow, and governance metadata | [b7a50cb](https://github.com/COPUR/EV_PnC_Consent_contracts/commit/b7a50cb514703941de4c111bda0018803bf38d9b) |
| 46 | `COPUR/EV_PnC_Consent_contracts` | `7a83334` | `2026-11-17 23:56:47 UTC+3` | `owner` | feat(contracts): align OpenAPI and AsyncAPI contracts with notices, rights, and propagation | [7a83334](https://github.com/COPUR/EV_PnC_Consent_contracts/commit/7a83334eca36e35ffc9589d7bbecbebbb78ce560) |
| 47 | `COPUR/EV_PnC_Consent_contracts` | `37ba98a` | `2026-11-17 22:36:46 UTC+3` | `owner` | chore(contracts): add comprehensive .gitignore and remove cached pyc artifacts | [37ba98a](https://github.com/COPUR/EV_PnC_Consent_contracts/commit/37ba98a48797a691612095bad2124a4c10b45aba) |
| 48 | `COPUR/EV_PnC_Consent_contracts` | `31f9ab2` | `2026-11-17 21:48:26 UTC+3` | `owner` | feat: implement Workstream 1 API contracts, async events, and JSON schemas | [31f9ab2](https://github.com/COPUR/EV_PnC_Consent_contracts/commit/31f9ab29012bd84ab72c134dd4265c7d599f60dd) |
| 49 | `COPUR/EV_PnC_Consent_contracts` | `42687ae` | `2026-10-25 10:54:29 UTC+3` | `owner` | Add starter README | [42687ae](https://github.com/COPUR/EV_PnC_Consent_contracts/commit/42687ae84b106d036aedc16217f7b902056874c0) |
| 50 | `COPUR/EV_PnC_Consent_contracts` | `d22a374` | `2026-10-25 10:54:26 UTC+3` | `owner` | Initial commit | [d22a374](https://github.com/COPUR/EV_PnC_Consent_contracts/commit/d22a374bf302f2849f008252ecbaeba52037a7fe) |
| 51 | `COPUR/EV_PnC_Consent_registry` | `5d32cfd` | `2026-12-02 07:21:36 UTC+3` | `owner` | chore(ci): pin EV_PNC_infra-modules @f00e29f8 & enforce forbid-python=true | [5d32cfd](https://github.com/COPUR/EV_PnC_Consent_registry/commit/5d32cfd9e6bc6e8f786c0e52438faff974cb6b92) |
| 52 | `COPUR/EV_PnC_Consent_registry` | `418ea9d` | `2026-11-30 12:12:58 UTC+3` | `owner` | docs(readme): align Gradle/Checkstyle details and Apache-2.0 license status | [418ea9d](https://github.com/COPUR/EV_PnC_Consent_registry/commit/418ea9d75d3f2479753e23376d0b1eff2f7b7819) |
| 53 | `COPUR/EV_PnC_Consent_registry` | `721977a` | `2026-11-30 02:04:08 UTC+3` | `owner` | feat(registry): implement Spring Boot consent registry service, migrations, tests, and CI | [721977a](https://github.com/COPUR/EV_PnC_Consent_registry/commit/721977aac0e13c9965aaa2e3bf213791b319a469) |
| 54 | `COPUR/EV_PnC_Consent_registry` | `7c105bf` | `2026-10-25 10:54:37 UTC+3` | `owner` | Add starter README | [7c105bf](https://github.com/COPUR/EV_PnC_Consent_registry/commit/7c105bf6bb432d539e9efa0a7bb471184cb87ceb) |
| 55 | `COPUR/EV_PnC_Consent_registry` | `66e17b4` | `2026-10-25 10:54:33 UTC+3` | `owner` | Initial commit | [66e17b4](https://github.com/COPUR/EV_PnC_Consent_registry/commit/66e17b479684c0e1f9f7d5a7f7b891857a85eb7b) |
| 56 | `COPUR/EV_PnC_Consent_decision` | `fef9bf6` | `2026-12-02 07:21:51 UTC+3` | `owner` | chore(ci): pin EV_PNC_infra-modules @f00e29f8 & enforce forbid-python=true | [fef9bf6](https://github.com/COPUR/EV_PnC_Consent_decision/commit/fef9bf6dcc0da6325ac7f39c76e9dccd19b115d5) |
| 57 | `COPUR/EV_PnC_Consent_decision` | `ed4f053` | `2026-11-30 12:12:56 UTC+3` | `owner` | docs(readme): document ApiObservabilityAndSunsetFilter RFC 8594 Sunset and correlation headers | [ed4f053](https://github.com/COPUR/EV_PnC_Consent_decision/commit/ed4f053230bade9b1e05a00fafef9c03ceda91ff) |
| 58 | `COPUR/EV_PnC_Consent_decision` | `de13f8f` | `2026-11-30 11:10:43 UTC+3` | `owner` | feat(observability,sunset): add X-Request-ID/traceparent and RFC 8594 Deprecation/Sunset filter to PDP | [de13f8f](https://github.com/COPUR/EV_PnC_Consent_decision/commit/de13f8f33dcb5bcaaee235ba49a18ec5dafeb4a4) |
| 59 | `COPUR/EV_PnC_Consent_decision` | `e6c731d` | `2026-11-30 02:04:11 UTC+3` | `owner` | feat(decision): implement fail-closed consent PDP service, revocation consumer, tests, and CI | [e6c731d](https://github.com/COPUR/EV_PnC_Consent_decision/commit/e6c731de67406a099bbf197542356a17b0fc0e74) |
| 60 | `COPUR/EV_PnC_Consent_decision` | `b317a48` | `2026-10-25 10:54:45 UTC+3` | `owner` | Add starter README | [b317a48](https://github.com/COPUR/EV_PnC_Consent_decision/commit/b317a485c938ab41df3b9bc6ad7f4fa76c58ffe1) |
| 61 | `COPUR/EV_PnC_Consent_decision` | `02af02b` | `2026-10-25 10:54:41 UTC+3` | `owner` | Initial commit | [02af02b](https://github.com/COPUR/EV_PnC_Consent_decision/commit/02af02b7693176a449f7f9a1682fd63f685457e4) |
| 62 | `COPUR/EV_PnC_Consent_docs` | `9e53d08` | `2026-12-02 06:39:51 UTC+3` | `owner` | chore(arch): port consent docs validator to Go 1.27 (ADR-0021 zero-Python) | [9e53d08](https://github.com/COPUR/EV_PnC_Consent_docs/commit/9e53d08f71eb79db399f5c1cc66206ab86d98da7) |
| 63 | `COPUR/EV_PnC_Consent_docs` | `cc72c0a` | `2026-11-30 12:12:50 UTC+3` | `owner` | docs(consent): render PlantUML SVGs, embed diagrams, and align ADR-0012/Avro docs | [cc72c0a](https://github.com/COPUR/EV_PnC_Consent_docs/commit/cc72c0abd0e2858a3fe6867143c0756dfcb4ab24) |
| 64 | `COPUR/EV_PnC_Consent_docs` | `2f870de` | `2026-11-30 11:47:17 UTC+3` | `owner` | docs(compliance): record TR-05 provisional engineering sign-off and DPO pre-prod gate | [2f870de](https://github.com/COPUR/EV_PnC_Consent_docs/commit/2f870de627952e1fb9eff98dd83857781786de98) |
| 65 | `COPUR/EV_PnC_Consent_docs` | `2ed07f4` | `2026-11-30 01:55:34 UTC+3` | `owner` | docs(consent): add ADRs, architecture diagrams, KVKK matrix, threat model, and CI validation | [2ed07f4](https://github.com/COPUR/EV_PnC_Consent_docs/commit/2ed07f4256235fdd85367eb58251fca1dd7a61e2) |
| 66 | `COPUR/EV_PnC_Consent_docs` | `4fcdd18` | `2026-10-25 10:54:23 UTC+3` | `owner` | Add starter README | [4fcdd18](https://github.com/COPUR/EV_PnC_Consent_docs/commit/4fcdd18b2e6332f44a2867e9bf00b04fae6685a4) |
| 67 | `COPUR/EV_PnC_Consent_docs` | `fa6cf8e` | `2026-10-25 10:54:20 UTC+3` | `owner` | Initial commit | [fa6cf8e](https://github.com/COPUR/EV_PnC_Consent_docs/commit/fa6cf8e1557f805e351befa3681cb77ae334ff8d) |
| 68 | `COPUR/EV_PnC_Consent_testkit` | `66ffb59` | `2026-12-02 07:21:59 UTC+3` | `owner` | chore(ci): pin EV_PNC_infra-modules @f00e29f8 & enforce forbid-python=true | [66ffb59](https://github.com/COPUR/EV_PnC_Consent_testkit/commit/66ffb590ad5f96b974bfd3011b2b8a0715c5e1b9) |
| 69 | `COPUR/EV_PnC_Consent_testkit` | `41207b6` | `2026-11-30 02:04:14 UTC+3` | `owner` | feat(testkit): add Cucumber BDD consent lifecycle, rights, SLA, and decision gate suite | [41207b6](https://github.com/COPUR/EV_PnC_Consent_testkit/commit/41207b6ba36cbba78bf5596eb5f680e17a7aca31) |
| 70 | `COPUR/EV_PnC_Consent_testkit` | `2c13ed2` | `2026-10-25 10:54:59 UTC+3` | `owner` | Add starter README | [2c13ed2](https://github.com/COPUR/EV_PnC_Consent_testkit/commit/2c13ed2c60ec12c101e7602545a2d0109761a322) |
| 71 | `COPUR/EV_PnC_Consent_testkit` | `5bba153` | `2026-10-25 10:54:55 UTC+3` | `owner` | Initial commit | [5bba153](https://github.com/COPUR/EV_PnC_Consent_testkit/commit/5bba153cf604619d4c7d3ddb409d6dd3d3a9dde2) |
| 72 | `COPUR/EV_PnC_Consent_infra` | `9eb3fba` | `2026-12-02 06:40:00 UTC+3` | `owner` | chore(arch): port consent infra validator to Go 1.27 (ADR-0021 zero-Python) | [9eb3fba](https://github.com/COPUR/EV_PnC_Consent_infra/commit/9eb3fba9daba1c95e52460334d6017460b27bdf1) |
| 73 | `COPUR/EV_PnC_Consent_infra` | `e28faca` | `2026-11-30 12:13:18 UTC+3` | `owner` | docs(readme): document ADR-0020 P1-02 dual-DC DR runbook and infra checks | [e28faca](https://github.com/COPUR/EV_PnC_Consent_infra/commit/e28faca85aef27bbffbf767fb369979e6fab59e3) |
| 74 | `COPUR/EV_PnC_Consent_infra` | `495c049` | `2026-11-30 01:55:39 UTC+3` | `owner` | feat(infra): add Terraform envs, ArgoCD ApplicationSet, Helm values, DR runbook, and CI validation | [495c049](https://github.com/COPUR/EV_PnC_Consent_infra/commit/495c049bfb3e2c9ffac1d9b38c758ac0eba2f14c) |
| 75 | `COPUR/EV_PnC_Consent_infra` | `7b332c1` | `2026-10-25 10:54:51 UTC+3` | `owner` | Add starter README | [7b332c1](https://github.com/COPUR/EV_PnC_Consent_infra/commit/7b332c1c4fd854e14d371d6e3d295a0a5244e072) |
| 76 | `COPUR/EV_PnC_Consent_infra` | `db26510` | `2026-10-25 10:54:48 UTC+3` | `owner` | Initial commit | [db26510](https://github.com/COPUR/EV_PnC_Consent_infra/commit/db26510903f381c0e27f41be1828d5a342ad41a4) |
| 77 | `COPUR/EV_PNC_telemetry` | `98e3770` | `2026-12-02 07:19:15 UTC+3` | `owner` | chore(ci): pin EV_PNC_infra-modules @f00e29f8 & enforce forbid-python=true | [98e3770](https://github.com/COPUR/EV_PNC_telemetry/commit/98e377082df31fef8acd9873bffad12ffebe0cc1) |
| 78 | `COPUR/EV_PNC_telemetry` | `4b1e588` | `2026-11-30 02:03:33 UTC+3` | `owner` | feat(telemetry): implement telemetryd, corridor-index, OCPP/OCPI ingest, tests, and CI | [4b1e588](https://github.com/COPUR/EV_PNC_telemetry/commit/4b1e5889ca45084e7ffea1a6db6b58cf8732af21) |
| 79 | `COPUR/EV_PNC_telemetry` | `bc7850c` | `2026-10-25 09:56:16 UTC+3` | `owner` | Add starter README | [bc7850c](https://github.com/COPUR/EV_PNC_telemetry/commit/bc7850cd4d7f25733325c2042de51b7b7cf4dd53) |
| 80 | `COPUR/EV_PNC_telemetry` | `01bb625` | `2026-10-25 09:56:12 UTC+3` | `owner` | Initial commit | [01bb625](https://github.com/COPUR/EV_PNC_telemetry/commit/01bb625e1786dceb8fa24ca43f988522f100cf87) |
| 81 | `COPUR/EV_PNC_pilot-analytics` | `ce31fe3` | `2026-12-02 06:56:13 UTC+3` | `owner` | chore(arch): migrate EV_PNC_pilot-analytics to Java 26 + Spring Boot 4.1.2 Hexagonal/DDD (ADR-0021) | [ce31fe3](https://github.com/COPUR/EV_PNC_pilot-analytics/commit/ce31fe3cff8e67561e69c6ddbb25296ab008654e) |
| 82 | `COPUR/EV_PNC_pilot-analytics` | `b603fec` | `2026-11-30 02:03:36 UTC+3` | `owner` | feat(analytics): implement pilot KPI measurement, A/B assignment, evidence tooling, and CI | [b603fec](https://github.com/COPUR/EV_PNC_pilot-analytics/commit/b603fecedc0e763fd2a685ba817c162cf6aca489) |
| 83 | `COPUR/EV_PNC_pilot-analytics` | `751c0da` | `2026-10-25 09:56:23 UTC+3` | `owner` | Add starter README | [751c0da](https://github.com/COPUR/EV_PNC_pilot-analytics/commit/751c0da35f50ab5a707beaf47156905d262009e7) |
| 84 | `COPUR/EV_PNC_pilot-analytics` | `f99c491` | `2026-10-25 09:56:19 UTC+3` | `owner` | Initial commit | [f99c491](https://github.com/COPUR/EV_PNC_pilot-analytics/commit/f99c491da764786033879f2ecbab0519f6811df5) |
| 85 | `COPUR/EV_PNC_planner` | `a9d5b9b` | `2026-12-02 07:10:11 UTC+3` | `owner` | chore(security): bump builder to golang:1.27.1-alpine & pin workflows (@f00e29f8) | [a9d5b9b](https://github.com/COPUR/EV_PNC_planner/commit/a9d5b9b7da30bb1774ab3dace91833a432ce4b07) |
| 86 | `COPUR/EV_PNC_planner` | `af5ceb9` | `2026-11-30 12:13:07 UTC+3` | `owner` | docs(readme): document X-12 Wave 2 Go optimizer endpoints and ev.trip outbox | [af5ceb9](https://github.com/COPUR/EV_PNC_planner/commit/af5ceb921d1b97d1bd3d2f53a3c3ecc863fe47cd) |
| 87 | `COPUR/EV_PNC_planner` | `1b19824` | `2026-11-30 11:26:59 UTC+3` | `owner` | feat(x-12): initial production-grade EV_PNC_planner service with SDLC and DevSecOps guardrails | [1b19824](https://github.com/COPUR/EV_PNC_planner/commit/1b19824b11d09816ef2f8e881a1db61d0f04e5e5) |
| 88 | `COPUR/EV_PNC_payments` | `1194bd0` | `2026-12-02 07:21:07 UTC+3` | `owner` | chore(ci): pin EV_PNC_infra-modules @f00e29f8 & enforce forbid-python=true | [1194bd0](https://github.com/COPUR/EV_PNC_payments/commit/1194bd0a7785137f587ef5617607fc504ef5bb3d) |
| 89 | `COPUR/EV_PNC_payments` | `c2b8ce8` | `2026-11-30 12:13:09 UTC+3` | `owner` | docs(readme): document X-12 Wave 2 Java 26 / Spring Boot 4.1.2 status and Apache-2.0 license | [c2b8ce8](https://github.com/COPUR/EV_PNC_payments/commit/c2b8ce86be3cc40af5cb1e8d9381150856715a35) |
| 90 | `COPUR/EV_PNC_payments` | `d870b93` | `2026-11-30 11:27:10 UTC+3` | `owner` | feat(x-12): initial production-grade EV_PNC_payments service with SDLC and DevSecOps guardrails | [d870b93](https://github.com/COPUR/EV_PNC_payments/commit/d870b930ce6bc125016ff774b39eb598c650e880) |
| 91 | `COPUR/EV_PNC_invoicing` | `b6bb6d1` | `2026-12-02 07:21:21 UTC+3` | `owner` | chore(ci): pin EV_PNC_infra-modules @f00e29f8 & enforce forbid-python=true | [b6bb6d1](https://github.com/COPUR/EV_PNC_invoicing/commit/b6bb6d1411597d12bcf27c18cb7c5a192aa4d38f) |
| 92 | `COPUR/EV_PNC_invoicing` | `d5d6695` | `2026-11-30 12:13:13 UTC+3` | `owner` | docs(readme): document X-12 Wave 2 Java 26 / Spring Boot 4.1.2 status and Apache-2.0 license | [d5d6695](https://github.com/COPUR/EV_PNC_invoicing/commit/d5d6695ba1325511f16f6bd13f460786ef6f2dd5) |
| 93 | `COPUR/EV_PNC_invoicing` | `b192582` | `2026-11-30 11:27:33 UTC+3` | `owner` | feat(x-12): initial production-grade EV_PNC_invoicing service with SDLC and DevSecOps guardrails | [b192582](https://github.com/COPUR/EV_PNC_invoicing/commit/b1925820f9b3ee63cc95ec2ea6cf11eb97716941) |
| 94 | `COPUR/EV_PNC_loyalty` | `1ec7d58` | `2026-12-02 07:21:14 UTC+3` | `owner` | chore(ci): pin EV_PNC_infra-modules @f00e29f8 & enforce forbid-python=true | [1ec7d58](https://github.com/COPUR/EV_PNC_loyalty/commit/1ec7d58bc8785bfd46ba9debdf5b0e9cc1ecc79d) |
| 95 | `COPUR/EV_PNC_loyalty` | `c818be2` | `2026-11-30 12:13:11 UTC+3` | `owner` | docs(readme): document X-12 Wave 2 Java 26 / Spring Boot 4.1.2 status and Apache-2.0 license | [c818be2](https://github.com/COPUR/EV_PNC_loyalty/commit/c818be2d450e40719855728e1cc5b7b0fa72027e) |
| 96 | `COPUR/EV_PNC_loyalty` | `bc3e089` | `2026-11-30 11:27:22 UTC+3` | `owner` | feat(x-12): initial production-grade EV_PNC_loyalty service with SDLC and DevSecOps guardrails | [bc3e089](https://github.com/COPUR/EV_PNC_loyalty/commit/bc3e0893924cdfde65f6106c45ea564d3a5f5ecc) |
