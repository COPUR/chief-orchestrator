# Platform independence: services + choreography (Ali, 9 Dec 2026 10:23 Dubai)

> "Bunları Mac osx agnostic ve platform independent yap, sadece servisler kareografi"

The orchestration no longer depends on macOS or launchd. Every part is a **service** that interacts with the others only through
Temporal (workflows, signals, schedules) and the append-only event store: choreography, no service calls another directly.

## Services (one image, one entrypoint)

| service | kind | module | queue | profile | default |
|---|---|---|---|---|---|
| den | worker | orchestrator.worker | chief-den (den-sweep schedule, ChiefWorkflow) | essential | on |
| security-cve | worker | orchestrator.rescan_worker | security-cve (cve-rescan schedule 02:30 Dubai) | essential | on |
| release | worker | orchestrator.worker | release | release | off: lanes still run on chief-<slug> (no duplicate pollers) |
| janitor | worker | orchestrator.janitor_worker | ops-janitor | janitor | off until feature/disk-janitor lands the module |
| web | web | orchestrator.web (authN + RBAC kept) | - | gui | opt-in |

* Registry: `services:` in the one config loader (`src/orchestrator/config.py` defaults, `config/orchestrator.yaml`).
* Run anywhere: `python -m orchestrator.service run <name>` (exit 78 = disabled / module missing, 2 = unknown).
* Health: `python -m orchestrator.health <name>`: a worker is healthy only if Temporal answers **and** lists a poller from this
  host (`pid@hostname`) on its queue; web is healthy when HTTP answers < 500. Used by Docker HEALTHCHECK, Compose and k8s probes.

## Image (`deploy/Dockerfile`)
`python:3.13-slim` pinned by digest; gh, gitleaks, trivy, osv-scanner, 0security, foxguard pinned by version and verified with
`sha256sum -c deploy/tools.sha256`; requirements.txt pinned; user `chief` (uid 10001); no secrets, no host paths. Code and config
are root-owned and unwritable for the service user (all capabilities dropped, no-new-privileges); only /app/var (state volume),
/cache (named volume), /locks, tmpfs /tmp and tmpfs HOME are writable. (`read_only: true` is not used: Compose then refuses
`environment:` secrets, which would force secrets into host files.)

## Compose (`deploy/compose.yaml`) and Kubernetes (`deploy/k8s/base`)
* Same network as chief-orch-temporal (`agent-squads_default`, external), Temporal at `chief-orch-temporal:7233`.
* `restart: unless-stopped`, `init: true`, `no-new-privileges`, `cap_drop: [ALL]`, mem 2g / 2 CPUs per service.
* Profiles: services without a profile are essential and start by default (restart-runbook rule); `gui`, `release`, `janitor`
  are opt-in (`bin/services.sh up --profile gui`).
* GUI published on `127.0.0.1:8765` only.
* Kustomize base: Deployments for den, security-cve, web; non-root, read-only root, all capabilities dropped, exec probes,
  ConfigMap overlay, Secret `chief-orch-secrets` created out of band (vault / External Secrets). No hostPath.

## Config and secrets
* One loader: `config.py` + `CHIEF_CONFIG` + `CHIEF_CONFIG_OVERLAY` (containers: `deploy/config/container.yaml`), `CHIEF_PLATFORM`.
  The overlay has no `~`, `/Users` or `Library` paths. `web.host` may leave loopback only when the platform is `container`.
* Secrets (`platform.secrets`): read on the host by the platform adapter (keychain on darwin, `CHIEF_SECRET_<NAME>` env or files
  on linux) inside `bin/services.sh` only, handed to Compose as `secrets: {environment: ...}` and mounted at `/run/secrets/<name>`.
  Never in argv, files, images or git; masked in logs. Postgres for the release store is reached over TCP (`release.pg_host`) with
  the password in `PGPASSWORD` of the psql child only.

## Platform adapter (`src/orchestrator/platforms`)
Interface: `resources()` (load, memory free %, swap), `guard()` (the mac_guard JSON contract, fails closed), `disk()`, `secret()`,
`describe()` (incl. supervisor), `with_runner()`. Implementations `darwin` (sysctl/memory_pressure or the tuned mac_guard.sh,
keychain), `linux` (/proc, env/files), `container` (cgroup v2 memory/swap limits + /proc, /run/secrets). Chosen by
`platform.kind` (`auto` detects). The core (activities, workflows, worker, web, auth, release, service, health) never imports an
OS-specific module: enforced by a subprocess test. One contract test suite runs every adapter against the same expectations.
CLI: `python -m orchestrator.platforms guard|describe|export-env`.

## launchd: optional legacy (darwin only)
`launchd.py`, `bin/launchd.sh` and their tests stay (never deleted) as an optional host-process fallback on macOS. **No new
launchd job is ever added.** Switch-over: once container den and security-cve are healthy and polling the real queues,
`bin/launchd.sh uninstall` removes the two `com.copur.chief-orch.*` LaunchAgents; plist backups stay in `var/launchd-backups/`.

## Operations
```
bin/services.sh build            # platform guard first; one image only
bin/services.sh up               # essential services (den, security-cve); waits for healthy
bin/services.sh up --profile gui # + web GUI on 127.0.0.1:8765
bin/services.sh ps | health | down
```

## Known capability gaps (need a decision, not silently worked around)
1. `cve-rescan` with `images.running: true` lists running images through the Docker socket. Mounting `/var/run/docker.sock` into a
   service is root-equivalent on the host; not done. Options: a read-only socket proxy service, or images listed by policy.
   `policy/cve-rescan.yaml` changes need Ali's yes.
2. Kaneo card workflows still use `docker exec` against the Kaneo DB container; as a service they should use the Kaneo API/DB over
   the network (next step).
3. In a container the guard sees the Docker VM / cgroup, not the Mac's swap. The host guard still runs before build and up.
4. A configured guard script (`paths.mac_guard`) still wins on a host; containers set it to null and use the adapter.

## Tests
* Unit: `test_platform_contract_units`, `test_services_units`, `test_deploy_units`, `test_platform_entrypoints_units`.
* Journey: `tests/journey/test_services_journey.py`: compose up essential (own project + own queues) -> healthy -> den
  SweepWorkflow executed by the container worker (history identity `@<container hostname>`) -> worker killed -> RestartCount up ->
  healthy again and polling -> down.
