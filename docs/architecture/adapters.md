# Adding a source or a sink adapter

Ali, 9 Dec 2026 13:45 Dubai: "Farklı adaptörler ile expand edebilirim input ve output (raporlar)". Inputs and outputs are
ports; adding an adapter needs **no change to the core** (`intake/core.py`, `intake/workflows.py`, `intake/activities.py`).

## Ports (version 1.0, `src/orchestrator/intake/ports.py`)

| Port | Must implement | May implement | Contract |
|---|---|---|---|
| `SourcePort` | `poll(cursor) -> PollResult(items, cursor)` | `verify_webhook(headers, body)` (default: False = deny), `webhook_items(body)`, `validate_options` | items are canonical `WorkItem`s; poll is idempotent for the same cursor; GET/POST/PUT only |
| `SinkPort` | `render(payload)` (pure), `deliver(payload, rendered)` | `accepts` (`status`, `report`), `local_only`, `validate_options` | `deliver` runs only when not dry run (local-only sinks always write locally); report audiences are checked by `ports.emit` |

Adapters receive an `AdapterContext` (config, resolved intake config, secret reader, HTTP client factory, subprocess runner,
store, clock). They **never** read config files, environment variables or the keychain themselves.

## Steps

1. Write the adapter class and register it:

```python
from orchestrator.intake.ports import PollResult, SourcePort, register_source
from orchestrator.intake import model as M


@register_source("trello")                      # the `adapter:` value in config
class TrelloSource(SourcePort):
    name = "trello"
    supports_poll = True
    options_defaults = {"board": "", "token_secret": "chief.orch.trello-token"}

    def validate_options(self, o):
        if not o["board"]:
            from orchestrator.config import ConfigError
            raise ConfigError("trello source needs a board")

    def poll(self, cursor):
        cl = self.ctx.http("https://api.trello.com", {"Authorization": "OAuth " + self.ctx.secrets.require(self.options["token_secret"])})
        cards = cl.get(f"/1/boards/{self.options['board']}/cards")
        return PollResult([M.WorkItem("trello", c["id"], title=c["name"], description=c.get("desc", ""),
                                      acceptance=M.extract_gherkin(c.get("desc", "")), kpis=M.parse_kpis(c.get("desc", "")))
                           for c in cards], cursor)
```

2. Make it discoverable without touching the core: either list its module in `intake.plugins.modules` in
   `config/orchestrator.yaml`, or publish it as a Python entry point in group `chief_orchestrator.sources` (sinks:
   `chief_orchestrator.sinks`) and set `intake.plugins.entry_points: true`.
3. Add its config block (disabled) to `intake.sources` or `intake.sinks` in `config/orchestrator.yaml`; defaults and
   validation stay in `config.py` through `validate_options`.
4. Store its secret under a `chief.orch.<name>` secret name (vault or keychain; container: `/run/secrets`). Add the name to
   `config/intake.env.example` (no value) and to `deploy/intake/compose.yaml` `secrets:`.
5. Write the tests (below), run `bin/measure.sh`, then add the component to `docs/architecture/inventory.yaml` and a diagram.

## Test skeleton (contract kit)

```python
import pytest
from orchestrator.intake import contract_kit as K


class TestTrelloSourceContract(K.SourcePortContract):
    adapter_name = "trello"

    @pytest.fixture(autouse=True)
    def _srv(self):
        self.srv = K.FakeHttp({("GET", "/1/boards/b1/cards"): [{"id": "c1", "name": "Export", "desc": "..."}]})
        yield

    def make_source(self, tmp_path):
        ...                                  # build the adapter with a context whose http factory uses self.srv

    def transport_calls(self):
        return self.srv.calls
```

The kit checks registration and port version, canonical items, idempotent polling, no DELETE/PATCH, default-deny
webhooks, refinement of incomplete items, no secret in any output, pure `render`, no I/O in dry run, refusal of payload
types the sink does not accept, report audience RBAC and that nothing is ever deleted.

## RBAC and secrets checklist

- [ ] Disabled by default; enabling needs config **and** its secret (missing secret = clear `SecretMissing`, adapter stays off).
- [ ] No secret value in code, tests, fixtures, logs or errors; tests use `contract_kit.SECRET_SENTINEL`.
- [ ] Inbound webhooks verify a signature or passcode in constant time; unsigned calls are refused and audited.
- [ ] Only GET, POST and PUT; never delete anything upstream.
- [ ] Backs off on 429/5xx (Retry-After honoured, capped).
- [ ] Sinks: external writes happen only when `intake.dry_run` is false; report sinks list the audiences they accept.
- [ ] No paid API and no cloud model; anything model-like must be local and off by default.
- [ ] New tests appended to `regression/chief-orch.manifest`; nothing deleted, skipped or weakened.
