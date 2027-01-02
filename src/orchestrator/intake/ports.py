"""Ports and adapters (the owner, 9 Dec 2026 13:45: "Farklı adaptörler ile expand edebilirim input ve output").

* SourcePort (input): turns an external system into canonical WorkItems (poll and/or verified webhook).
* SinkPort (output): delivers a status update (write-back to a work item's origin) or a canonical Report.

Both interfaces are versioned (PORT_VERSION, semver major must match). Adapters are found in a plugin registry fed by
(1) the built-in registry below, (2) Python entry points in the groups `chief_orchestrator.sources` and
`chief_orchestrator.sinks`, and (3) modules listed in config `intake.plugins.modules` that call register_source /
register_sink on import. Each configured instance is enabled per adapter in the single config loader. Adding an adapter
needs no change here or anywhere in the core: write the class, register it, add a config entry, pass the contract kit.
"""
from __future__ import annotations
import abc, dataclasses, importlib, importlib.metadata, subprocess, time
from .. import config as C
from ..mask import mask

PORT_VERSION = "1.0"
ENTRY_POINT_GROUPS = {"source": "chief_orchestrator.sources", "sink": "chief_orchestrator.sinks"}
PAYLOAD_TYPES = ("status", "report")


class PortError(RuntimeError):
    pass


class SinkRefused(PermissionError):
    """A sink refused a write (RBAC, payload type, live write not permitted for this adapter)."""


@dataclasses.dataclass
class AdapterContext:
    """Everything an adapter may use. Adapters never read config files, env vars or the keychain themselves."""
    config: dict                      # the loaded config (read-only by convention)
    intake: dict                      # config.intake(c): resolved families, store dir, http client options
    secrets: object                   # SecretReader
    http: object = None               # factory(base, headers) -> JsonClient
    run: object = subprocess.run      # subprocess runner (Kaneo read path), injectable in tests
    store: object = None              # IntakeStore
    clock: object = time.time


@dataclasses.dataclass
class PollResult:
    items: list
    cursor: object = None


class _Adapter(abc.ABC):
    port_version = PORT_VERSION
    name = ""                          # registry name (config `adapter:`)
    options_defaults: dict = {}

    def __init__(self, ctx: AdapterContext, options: dict, instance: str = ""):
        self.ctx, self.instance = ctx, instance or self.name
        self.options = {**self.options_defaults, **(options or {})}
        self.validate_options(self.options)

    def validate_options(self, options: dict) -> None:      # override to refuse bad options (raise config.ConfigError)
        return None

    def describe(self) -> dict:
        return {"name": self.name, "instance": self.instance, "port_version": self.port_version, "kind": self.kind}


class SourcePort(_Adapter):
    kind = "source"
    supports_poll = False
    supports_webhook = False

    @abc.abstractmethod
    def poll(self, cursor) -> PollResult:
        """Items changed since cursor and the next cursor. Must be idempotent and must never write to the source."""

    def verify_webhook(self, headers: dict, body: bytes) -> bool:
        return False                   # default deny: an adapter without webhook auth accepts nothing

    def parse_webhook(self, body: bytes) -> list:
        return []


class SinkPort(_Adapter):
    kind = "sink"
    accepts: tuple = ()                # subset of PAYLOAD_TYPES
    local_only = False                 # True: writes only local files, allowed in dry run (file / json / email drafts)

    @abc.abstractmethod
    def render(self, payload: dict) -> dict:
        """Pure preview of exactly what would be written: {target, body, ...}. No I/O."""

    @abc.abstractmethod
    def deliver(self, payload: dict, rendered: dict) -> dict:
        """Perform the write (create/comment/append only, never delete). Returns {action, target, ...}."""


class Registry:
    def __init__(self):
        self._d = {"source": {}, "sink": {}}

    def register(self, kind, name, cls):
        if kind not in self._d:
            raise PortError(f"unknown port kind {kind}")
        base = SourcePort if kind == "source" else SinkPort
        if not (isinstance(cls, type) and issubclass(cls, base)):
            raise PortError(f"{name}: {cls!r} does not implement {base.__name__}")
        if not C.ADAPTER_RE.match(name or ""):
            raise PortError(f"bad adapter name {name!r}")
        if str(cls.port_version).split(".")[0] != PORT_VERSION.split(".")[0]:
            raise PortError(f"{name}: port version {cls.port_version} is incompatible with {PORT_VERSION}")
        if kind == "sink" and (not cls.accepts or not set(cls.accepts) <= set(PAYLOAD_TYPES)):
            raise PortError(f"{name}: sink must accept a subset of {PAYLOAD_TYPES}")
        prev = self._d[kind].get(name)
        if prev is not None and prev is not cls:
            raise PortError(f"{kind} adapter {name!r} is already registered by {prev.__module__}")
        self._d[kind][name] = cls
        return cls

    def get(self, kind, name):
        try:
            return self._d[kind][name]
        except KeyError:
            raise PortError(f"no {kind} adapter named {name!r} (registered: {sorted(self._d[kind])})") from None

    def names(self, kind):
        return sorted(self._d[kind])

    def discover(self, entry_points=None, modules=()):
        """Load plugins: entry points (if given or enabled) and config-listed modules. Returns what was loaded."""
        loaded = []
        for mod in modules:
            importlib.import_module(mod); loaded.append(mod)
        eps = entry_points if entry_points is not None else importlib.metadata.entry_points
        for kind, group in ENTRY_POINT_GROUPS.items():
            for ep in eps(group=group):
                self.register(kind, ep.name, ep.load()); loaded.append(f"{group}:{ep.name}")
        return loaded


REGISTRY = Registry()
BUILTIN_MODULES = ("orchestrator.intake.adapters.kaneo", "orchestrator.intake.adapters.jira",
                   "orchestrator.intake.adapters.figma", "orchestrator.intake.adapters.local")


def register_source(name):
    return lambda cls: REGISTRY.register("source", name, cls)


def register_sink(name):
    return lambda cls: REGISTRY.register("sink", name, cls)


def load_builtins():
    for m in BUILTIN_MODULES:
        importlib.import_module(m)


def build(ctx: AdapterContext, registry: Registry = None, entry_points=None) -> dict:
    """Instantiate every ENABLED source and sink from config. Unknown adapters fail loudly (config error)."""
    reg = registry or REGISTRY
    load_builtins()
    pl = ctx.intake["plugins"]
    reg.discover(entry_points=entry_points if (entry_points is not None or pl["entry_points"]) else (lambda group: []),
                 modules=pl["modules"])
    out = {"sources": {}, "sinks": {}}
    for kind, key in (("source", "sources"), ("sink", "sinks")):
        for inst, spec in ctx.intake[key].items():
            if not spec.get("enabled"):
                continue
            cls = reg.get(kind, spec["adapter"])
            try:
                out[key][inst] = cls(ctx, {k: v for k, v in spec.items() if k not in ("enabled", "adapter")}, instance=inst)
            except C.ConfigError:
                raise
            except Exception as e:
                raise C.ConfigError(f"intake.{key}.{inst}: {mask(str(e))[:200]}") from None
    return out


def audience_allowed(identity: dict, audience: str, sink_options: dict, c: dict) -> bool:
    """RBAC by audience: the sink must list the audience and the identity must hold its role (default deny)."""
    role = c["reports"]["audience_roles"].get(audience)
    roles = set((identity or {}).get("roles") or [])
    return bool(role) and audience in (sink_options.get("audiences") or []) and (role in roles or "report.admin" in roles)


def emit(sink: SinkPort, payload: dict, identity: dict, dry_run: bool, c: dict) -> dict:
    """The one gate every sink write goes through: payload type, RBAC by audience for reports, dry run, audit-ready record."""
    ptype = payload.get("type")
    if ptype not in sink.accepts:
        raise SinkRefused(f"sink {sink.instance} does not accept {ptype!r} payloads")
    if ptype == "report" and not audience_allowed(identity, payload.get("audience"), sink.options, c):
        raise SinkRefused(f"sink {sink.instance}: {(identity or {}).get('user')!r} may not deliver the {payload.get('audience')!r} report")
    rendered = sink.render(payload)
    base = {"sink": sink.instance, "adapter": sink.name, "type": ptype, "target": rendered.get("target")}
    if dry_run and not sink.local_only:
        return {**base, "action": "would_write", "dry_run": True, "preview": mask(str(rendered.get("body", "")))[:2000]}
    res = sink.deliver(payload, rendered)
    return {**base, **res, "dry_run": False}
