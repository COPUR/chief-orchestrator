# Artifact lifecycle inventory (Step 1, measured 2026-12-09 10:20 Dubai)

Read-only measurement (`du`, `docker system df -v`, `git status`). Rules live in `config/artifact-lifecycle.yaml`, loaded only by `config.py`.
Principle (Ali, 9 Dec 10:15-10:17): an artifact is deleted by the **lifecycle event that makes it obsolete**, by an always-on Temporal workflow in the
persistent `com.copur.chief-orch.*` workers; the nightly sweep and the 30 GiB threshold are only a safety net. Anything without a rule is flagged, never deleted.

**Where the bytes are.** Data volume 926 GiB, 22 GiB free. Docker Desktop's `Docker.raw` = **65.6 GiB** on disk (111 GiB apparent). Inside it: images 28.3 GB
(11.6 GB reclaimable), volumes 39.5 GB, container layers 13.1 GB, build cache 1.4 GB. Next: `~/.cache` 47 GiB (32 GiB of it local models), `~/.gradle` 8 GiB,
`~/Library/Caches` 8 GiB (trivy 3.3), `~/.local` 6.1 GiB (CodeQL 3.3), `grok-handover` 15 GiB (backups 5.3), `~/.lima` 9.2 GiB. Agent git worktrees are small (2.7 GiB total, 62 of them).

| Stack / module | Size now | Producer (workflow / agent) | Owner key (repo/branch/SHA/PR/package) | Event that makes it obsolete | Action |
|---|---|---|---|---|---|
| **git_worktree** | 2.7 GiB (62 under `grok-handover/worktrees`; only `book-skills-econ-meta` has uncommitted changes (17 files); 23 have no upstream branch, so they count as unpushed and are protected) | agents, `git worktree add` in `grok-handover/worktrees`, `squad-worktrees` | git remote + branch + HEAD; PR via `gh pr list --head` | PR closed/merged AND clean AND pushed | auto (guards) |
| **gradle** (build/, .gradle) | worktree outputs 0.33 GiB; `~/.gradle` 8.0 GiB (caches 3.35, wrapper 3.58, jdks 0.84, daemon 0.15) | Gradle builds in ELMS/CBDC/OPF/MSF/LEND worktrees, runners | worktree path to branch/PR; caches global | PR closed/merged -> that worktree's build outputs; head pushed -> previous head's; global caches aged out by tick | auto |
| **node** (node_modules, .next, dist, coverage, npm cache) | `.next` 58 MiB, npm cache 1.04 GiB, home node_modules 0.38 GiB | npm/pnpm/Next builds (OPF dash-ui, DEN, PLT) | worktree to branch/PR; lockfile hash | PR closed/merged; **lockfile changed** -> old node_modules; tick -> npm cache > 30 d | auto |
| **python** (venvs, uv, caches) | uv cache 6.18 GiB; `den-x-test/venv` 1.93 GiB; `~/.cache/*-venv` 2.5 GiB; orchestrator `.venv` 227 MiB (live runtime: protected) | pytest/uv in orchestrator, jeff, den-x-test, shift-left | worktree to branch; lockfile hash | PR closed -> in-worktree venvs; lockfile changed -> old venv; tick -> uv cache > 30 d, orphan `*-venv` | auto (runtime venvs protected) |
| **docker_images** | 28.3 GB, 76 images; **11.6 GB reclaimable**: dangling `<none>` ~6.2 GB (2.95 GB runner layer, 1.3 GB, 756 MB...), stale Docker-Desktop k8s v1.32/v1.34 images ~3.6 GB, old kindest/node 1.34 1.3 GB, old keycloak 23.0.7 0.73 GB | `docker build`/compose per repo (`<repo>-dev-app:local`, `deliverable-*`, `den31-probe`), runners | **no repo/branch/SHA labels today** (only compose labels): Step 2 adds `org.copur.*` | PR closed/merged -> its labelled images; head pushed -> previous head's images; **package verified** -> older package images except rollback pins and last N=3 verified; **package rolled back** -> its images unless pinned | auto for labelled; **unlabelled/dangling: Ali approval** |
| **buildx_cache** | 1.36 GB (39 entries, all reclaimable) | docker buildx/compose builds | by builder | CI job done / head pushed -> cache over 2 GB cap, oldest first | auto |
| **dind_volumes** | **`ci-runners_dind-den` 23.76 GiB** | DEN runner's isolated Docker daemon (full compose stacks per CI run) | DEN CI jobs | CI job done -> dangling images/build cache inside the DinD daemon (`docker system prune` run inside it; volume itself never removed: Docker volumes are denylisted) | **approval, plan only** |
| **runner_work** (_work, toolcache) | work volumes 1.97 GiB (den 1.61, plt 0.21, elms 0.07...); toolcache 3.78 GiB (elms 2.22, plt 1.08, den 0.48) | self-hosted runners (compose project `ci-runners`) | job -> repo/PR via runner env | CI job done -> that job's `_work/<repo>` and temp (post-job hook inside the container); tick -> toolcache versions unused > 30 d | auto (via hook; runner config untouched until Ali installs it) |
| **codeql_db** | bundle 3.32 GiB (`~/.local/share/codeql/codeql-bundle-v2.25.6`); per-PR databases currently live only under runner `_work` | CodeQL analyze in CI, shift-left scans | PR + head SHA | head pushed -> previous head's DB; PR closed -> all its DBs; scanner DB updated -> older bundles (keep 1) | auto |
| **scanner_db** | trivy db 1.83 + java-db 1.49 GiB; osv-db 475 MiB (`~/.cache/shift-left`, `grok-handover/var`); SBOMs/reports per PR | trivy, osv-scanner, gitleaks, shift-left gate | scanner + generation | **scanner DB updated** -> previous generation; PR closed -> its SBOMs/reports | auto |
| **kind** | 0 clusters now; `kindest/node` images 2.6 GiB | shift-left PR gate (ephemeral kind) | cluster name -> PR/job | **CI job done** -> its cluster immediately; PR closed -> any leftover | auto (clusters); unused node images approval |
| **release_package** | `chief-orchestrator/var/mirrors` 270 MiB; packages/exports ~0.1 MiB | release workflows (build/verify/rollback) | package id -> repo, source SHA | **package verified** -> older packages beyond last N=3, never rollback-pinned/baseline; **rolled back** -> that package's build output unless pinned | auto |
| **logs** | orchestrator/handover logs 1.6 MiB; `~/Library/Logs` 1.45 GiB (other apps) | workers, runners, dev stacks | by file | tick -> own logs > 14 d (rotate). `~/Library/Logs` report only | auto (own logs only) |
| Stopped containers | 43 exited + 1 created, writable layers ~0.16 GB | compose dev/demo stacks (`*-dev-*`, `deliverable-*`) stopped since 2-3 days | compose project label | stack stopped > N days; PR closed -> its project | auto (non-essential only, never DBs' volumes) |
| Docker volumes (data) | 39.5 GB total; DB/data volumes (agent-squads_postgres_data, mongodb, redpanda...) ~2.9 GB | stacks | n/a | **never deleted** (denylist) | denied |
| **local_models** | huggingface 31.97 GiB, lmstudio 3.16, den-voice-synth 4.62 | model downloads | n/a | n/a | **report only** |
| **vm_disks** | Docker.raw 65.64 GiB, `~/.lima` colima 5.03 + fbx-ci 4.63 GiB | Docker Desktop, lima | n/a | n/a; note: freeing space *inside* Docker returns it to macOS only after the VM disk is trimmed/compacted | **report only** |
| **backups** | `grok-handover/backups/docker-vz-20261207` 5.29 GiB | manual | n/a | n/a | **report only** |
| Temporal history | lives in `agent-squads-postgres-1` (db `temporal`) | Temporal | namespace `agentops` | retention via Temporal namespace policy, not file deletion | denied (database) |

## Needs Ali's OK (reported only, nothing deleted)
- DinD volume `ci-runners_dind-den` 23.76 GiB (prune inside the DinD daemon after DEN jobs).
- Unused/unlabelled Docker images: **11.6 GB** reclaimable now (dangling ~6.2 GB, stale Docker-Desktop k8s images ~3.6 GB, old kindest/node and keycloak 23).
- Local models (32 GiB HF + LM Studio), lima VMs (9.7 GiB), docker-vz backup (5.3 GiB) are only ever reported.

## Gaps this inventory exposed (feeds Steps 2-3)
1. Images carry no repo/branch/SHA/PR/package labels (only compose labels), so precise cleanup is impossible today: Step 2 stamps `org.copur.*` labels and writes `.artifact-manifest.json` per build dir.
2. Per-PR CodeQL databases and SBOMs are not stored anywhere addressable; they live in runner `_work` and are removed by the CI-job-done event.
3. Docker.raw does not shrink by itself: the janitor reports "Docker VM free space" separately from "macOS free space".

## Design decisions fixed by Ali's steering (10:15-10:23), applied in the next steps
- **Event-driven, always-on**: handlers run in the persistent `com.copur.chief-orch.*` workers (no new launchd jobs, no manual trigger). Events: PR closed/merged, head pushed, CI job done, `PackageVerified`/`RolledBack`, scanner DB updated, lockfile changed, inventory tick. Nightly sweep + 30 GiB threshold = safety net.
- **Unknown artifacts**: the periodic inventory diffs disk usage against `config/artifact-lifecycle.yaml`; paths/producers without a rule are flagged in the GUI and a report, never auto-deleted.
- **Modular**: one `ArtifactCollector` plugin interface (`discover`, `classify_owner`, `obsolete_on`, `plan(event)`, `delete(plan)`); one module per stack (the `modules:` keys above); a registry enables them from the YAML. The core wraps every delete with the denylist, rollback-pin protection, mac_guard check and audit log, so modules cannot bypass them. A dummy-module test proves "new stack = new module + tests, zero core changes".
- **Platform independent**: the janitor is a container service reacting only to Temporal events. Paths and resource probes come from a platform adapter (darwin | linux | container) chosen in `config.py` (`CHIEF_PLATFORM` or detection); the YAML uses logical `${vars}` resolved per platform (already implemented and tested). Docker is reached through the Docker/OCI API socket (`${docker_socket}`), not CLI scraping. Contract tests run each module against fake filesystem trees on the linux and darwin adapters.
