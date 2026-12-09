# Docker socket proxy: design only (NOT built, NOT deployed)

Status: design + red contract tests (`tests/contract/docker_proxy/`). Deploying is part of the EL-45 container switchover and
needs Ali's call on Docker socket access. Decision 9 Dec 2026 11:25 Dubai: write the limited proxy design; don't deploy it.

## Why
Mounting `/var/run/docker.sock` into a service is root-equivalent on the host (create a privileged container, bind-mount `/`).
The container services (artifact-steward = `janitor`, CVE rescan = `security-cve`) must never hold that socket. They talk to a
tiny proxy instead; the proxy is the only thing mounted with the real socket, and it enforces an allow-list per caller.

## Shape
* One small service `docker-proxy` (Python stdlib, same image, `python -m orchestrator.dockerproxy`), non-root, all capabilities
  dropped, read-only root, no network except its own sockets. It reads the real socket (read-only bind of the socket file).
* **One listening unix socket per role**, in a volume shared only with that role's service: `/run/docker-proxy/steward.sock`
  (mounted into `janitor`) and `/run/docker-proxy/cve-scan.sock` (mounted into `security-cve`). The role is the socket, not a
  header the client can forge. Unknown role = no socket = denied.
* Default deny. A request is allowed only if method + normalised path + query match a rule for that role.
* Audit: every denied request and every allowed mutation is logged (masked) to the steward audit store pattern (append-only).

## Endpoints
Docker Engine API paths; an optional `/v1.NN` version prefix is stripped before matching.

| Endpoint | steward | cve-scan | Constraint |
|---|---|---|---|
| `GET /_ping`, `GET /version` | yes | yes | |
| `GET /images/json` | yes | yes | read |
| `GET /images/{id}/json` (inspect) | yes | yes | read |
| `GET /images/{id}/get` (export tarball for Trivy/osv) | no | yes | read-only, large; cve-scan only |
| `GET /containers/json` | yes | yes | read (list running images) |
| `GET /containers/{id}/json` (inspect) | yes | no | needed for `State.FinishedAt` age |
| `GET /system/df` | yes | no | Disk tab |
| `DELETE /images/{id}` | yes | no | by id/digest only, `force` absent or 0 |
| `DELETE /containers/{id}` | yes | no | `v=0` mandatory (never its volumes), `force` absent or 0 |
| `POST /build/prune` | yes | no | `keep-storage` mandatory, `all`/`filters` limited |

Everything else is **denied**, in particular: every `exec` call, container create/start/stop/kill/restart/update/rename/attach/
archive/export/logs, `POST /images/create|load|{id}/push|tag`, build, commit, volumes (any method, including DELETE and prune),
networks, swarm/secrets/configs/services/nodes, plugins, `/system/prune`, `/containers/prune`, `/images/prune`, events, auth,
session, `/grpc`, any connection upgrade (`Connection: Upgrade`, `Upgrade:`, hijack) and any body over 64 KiB.

### What this means for the steward as built (0.1.0)
`steward/docker_api.py` also uses `POST /containers/{id}/exec` + `/exec/{id}/start` + `GET /exec/{id}/json` (DinD prune and runner
`_temp` clean). Exec is **not** allowed through the proxy (it is arbitrary command execution in a container). Therefore in
proxy mode those two modules (`dind_volumes`, `runner_work`) are served by the runner post-job hook
(`docs/runner-post-job-hook.md`, runs inside the runner) and are disabled in the steward (`enabled: false` for the container
platform table). A red contract test pins this: `test_steward_client_only_uses_allowed_endpoints`.

## Path hygiene (all tested)
Reject `//`, `..`, `%2e`/`%2f` encodings, NUL, control characters, absolute-URI request targets, uppercase method tricks, `HEAD`/`OPTIONS`
on mutating paths, and duplicate or repeated query keys. Match on the decoded, normalised path; forward the normalised path only.

## Out of scope / later
mTLS or TCP listeners (unix sockets only), Kubernetes (there the steward uses the CRI/kubelet API instead; no socket exists),
a rootless Docker alternative.

## Tests (red until built)
`tests/contract/docker_proxy/test_policy_contract.py` drives `orchestrator.dockerproxy.policy.decide(role, method, target,
headers=None, body_len=0) -> Decision(allow, reason)`. They live outside `tests/unit|functional|integration` so the green suites
stay green; they are added to the regression manifest when the proxy lands. They are real failing tests, not `xfail`.
