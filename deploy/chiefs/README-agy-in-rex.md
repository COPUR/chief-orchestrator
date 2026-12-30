# Chief agy runs inside Rex sessions (EL-127)

Owner, 24 Dec 2026 14:32 TSI: "agy seflere buradan baglansin".

- `agy-in-rex` replaces `agy` in `/opt/agent-host/bin/agy_dispatch.sh`. It runs agy in a new tab of the
  family's Rex session `chief-<family>` (chief-plt, chief-den, chief-con, chief-opf, chief-msf, chief-lend, chief-cbdc),
  shows the live output there, and returns agy's stdout (JSON), stderr and exit code to the dispatch unchanged.
- If Rex is not running or cannot start the tab, agy runs directly, so dispatch never breaks. `AGY_IN_REX=0` disables Rex.
- After agy exits, the tab becomes an interactive shell so the owner can step in. The last 8 finished run tabs per session are kept.
- The Rex terminal gets the worker's SSH_CONNECTION and CHIEF_* variables (agy needs SSH_CONNECTION); secret-looking
  variable names are never passed with --env.
- Install / status / uninstall: `sudo bash deploy/chiefs/setup-agy-in-rex.sh install|status|uninstall` (idempotent,
  atomic replace of agy_dispatch.sh, restarts no worker).
- Attach: Rex app on Mac or iPhone, server `agent-host.tail2fc9d0.ts.net:7297` over Tailscale (owner-only), pick the
  chief-<family> session.
