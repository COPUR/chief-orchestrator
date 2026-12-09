"""The canonical WorkItem every source adapter produces. Strict validation: a structurally invalid item is refused
(ValidationError); a valid item without a family, a linted Gherkin acceptance or success KPIs is `needs_refinement` and is
never dispatched."""
from __future__ import annotations
import dataclasses, hashlib, json, re, urllib.parse
from . import gherkin_lint

SCHEMA_VERSION = "1.0"
SOURCES_RE = re.compile(r"^[a-z][a-z0-9_-]{0,40}$")
SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._/#@-]{0,199}$")
PRIORITIES = ("highest", "high", "medium", "low", "lowest")
OPS = (">=", "<=", "==", "!=", ">", "<")
NUMERIC_OPS = (">=", "<=", ">", "<")
LIMITS = {"title": 200, "description": 20000, "acceptance": 50000}
FIGMA_RE = re.compile(r"https://(?:www\.)?figma\.com/(?:file|design|proto|board)/([A-Za-z0-9]{10,64})(?:/[^\s?#)\]]*)?(?:\?[^\s)\]]*)?")
GHERKIN_FENCE = re.compile(r"```(?:gherkin|feature|cucumber)[^\n]*\n(.*?)```|\{code:(?:gherkin|feature)[^}]*\}(.*?)\{code\}", re.S | re.I)
KPI_FENCE = re.compile(r"```kpis?[^\n]*\n(.*?)```", re.S | re.I)
KPI_LINE = re.compile(r"^\s*(?:[-*]\s*)?(?:kpi\s*:\s*)?([A-Za-z][\w.%/-]{0,63})\s*(>=|<=|==|!=|>|<)\s*(\S[^\n]{0,63}?)\s*$", re.I)
KPI_PREFIXED = re.compile(r"^\s*(?:[-*]\s*)?kpi\s*:", re.I)


class ValidationError(ValueError):
    pass


@dataclasses.dataclass
class KPI:
    measure: str
    op: str
    target: object

    def to_dict(self):
        return {"measure": self.measure, "op": self.op, "target": self.target}


def _num(v):
    try:
        f = float(str(v).rstrip("%"))
        return int(f) if f.is_integer() and "." not in str(v) else f
    except ValueError:
        return None


def parse_kpi(d) -> KPI:
    if isinstance(d, KPI):
        return d
    if isinstance(d, str):
        m = KPI_LINE.match(d)
        if not m:
            raise ValidationError(f"not a KPI line (measure op target): {d[:80]!r}")
        d = {"measure": m.group(1), "op": m.group(2), "target": m.group(3)}
    if not isinstance(d, dict):
        raise ValidationError("a KPI must be {measure, op, target}")
    measure, op, target = str(d.get("measure", "")).strip(), str(d.get("op", "")).strip(), d.get("target")
    if not re.match(r"^[A-Za-z][\w.%/-]{0,63}$", measure):
        raise ValidationError(f"KPI measure {measure!r} is invalid")
    if op not in OPS:
        raise ValidationError(f"KPI op {op!r} must be one of {OPS}")
    if target is None or str(target).strip() == "":
        raise ValidationError(f"KPI {measure}: target is required")
    n = _num(target)
    return KPI(measure, op, n if n is not None else str(target).strip()[:64])


def parse_kpis(text: str) -> list:
    """KPIs from a ```kpi fenced block (one per line) or from `KPI: measure op target` lines. Nothing is guessed."""
    out = []
    if not text:
        return out
    blocks = KPI_FENCE.findall(text)
    lines = [l for b in blocks for l in b.splitlines() if l.strip()] or [l for l in text.splitlines() if KPI_PREFIXED.match(l)]
    for l in lines:
        m = KPI_LINE.match(l)
        if m:
            out.append(parse_kpi({"measure": m.group(1), "op": m.group(2), "target": m.group(3)}))
    return out


def extract_gherkin(text: str) -> str:
    """Gherkin from a fenced ```gherkin / {code:gherkin} block, else from the first `Feature:` line to the end."""
    if not text:
        return ""
    m = GHERKIN_FENCE.search(text)
    if m:
        return (m.group(1) or m.group(2) or "").strip() + "\n"
    lines = text.splitlines()
    for i, l in enumerate(lines):
        if re.match(r"^\s*(?:@\S+\s+)*Feature:", l) or (re.match(r"^\s*@\S+", l) and i + 1 < len(lines) and lines[i + 1].strip().startswith("Feature:")):
            body = []
            for x in lines[i:]:
                if x.strip().startswith("```"):
                    break
                body.append(x)
            return "\n".join(body).strip() + "\n"
    return ""


def figma_ref(url: str, **extra) -> dict:
    m = FIGMA_RE.fullmatch(str(url).strip())
    if not m:
        raise ValidationError(f"design ref is not a Figma file/design URL: {str(url)[:120]!r}")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    node = (q.get("node-id") or [None])[0]
    ref = {"url": url.strip(), "file_key": m.group(1), "node_id": node.replace("-", ":") if node else None}
    for k in ("name", "image_url", "status", "version"):
        if extra.get(k) is not None:
            ref[k] = str(extra[k])[:500]
    return ref


def figma_refs_in(text: str) -> list:
    return [figma_ref(m.group(0)) for m in FIGMA_RE.finditer(text or "")]


def _link(u):
    p = urllib.parse.urlparse(str(u))
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ValidationError(f"link is not an http(s) URL: {str(u)[:120]!r}")
    return str(u)[:500]


@dataclasses.dataclass
class WorkItem:
    source: str
    source_id: str
    title: str = ""
    description: str = ""
    family: str | None = None
    kaneo_project: str | None = None
    chief: str | None = None
    acceptance: str = ""
    kpis: list = dataclasses.field(default_factory=list)
    design_refs: list = dataclasses.field(default_factory=list)
    links: list = dataclasses.field(default_factory=list)
    priority: str = "medium"
    requester: dict = dataclasses.field(default_factory=dict)
    metadata: dict = dataclasses.field(default_factory=dict)

    def __post_init__(self):
        if not SOURCES_RE.match(str(self.source or "")):
            raise ValidationError(f"source {self.source!r} is not a valid adapter name")
        if not SOURCE_ID_RE.match(str(self.source_id or "")):
            raise ValidationError(f"source_id {self.source_id!r} is missing or has unsafe characters")
        for f, n in LIMITS.items():
            v = getattr(self, f) or ""
            if not isinstance(v, str):
                raise ValidationError(f"{f} must be text")
            if len(v) > n:
                raise ValidationError(f"{f} is longer than {n} characters")
            setattr(self, f, v)
        self.title = self.title.strip()
        self.priority = str(self.priority or "medium").lower()
        if self.priority not in PRIORITIES:
            raise ValidationError(f"priority must be one of {PRIORITIES}")
        if self.family is not None:
            self.family = str(self.family).strip().upper() or None
        self.kpis = [parse_kpi(k) for k in (self.kpis or [])]
        self.design_refs = [figma_ref(r.get("url", ""), **{k: v for k, v in r.items() if k != "url"}) if isinstance(r, dict) else figma_ref(r) for r in (self.design_refs or [])]
        self.links = [_link(u) for u in (self.links or [])]
        if not isinstance(self.requester, dict) or not isinstance(self.metadata, dict):
            raise ValidationError("requester and metadata must be objects")
        self.requester = {str(k)[:40]: str(v)[:200] for k, v in self.requester.items()}

    @property
    def id(self) -> str:
        return "wi-" + hashlib.sha256(f"{self.source}\x1f{self.source_id}".encode()).hexdigest()[:16]

    def content(self) -> dict:
        return {"title": self.title, "description": self.description, "family": self.family, "acceptance": self.acceptance,
                "kpis": [k.to_dict() for k in self.kpis], "design_refs": self.design_refs, "links": self.links,
                "priority": self.priority, "kaneo_project": self.kaneo_project, "chief": self.chief}

    @property
    def idempotency_key(self) -> str:
        blob = json.dumps({"source": self.source, "source_id": self.source_id, **self.content()}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    def to_dict(self) -> dict:
        return {"schema": SCHEMA_VERSION, "id": self.id, "idempotency_key": self.idempotency_key, "source": self.source,
                "source_id": self.source_id, **self.content(), "requester": self.requester, "metadata": self.metadata}

    @classmethod
    def from_dict(cls, d: dict) -> "WorkItem":
        if not isinstance(d, dict):
            raise ValidationError("work item must be an object")
        names = {f.name for f in dataclasses.fields(cls)}
        unknown = set(d) - names - {"schema", "id", "idempotency_key"}
        if unknown:
            raise ValidationError(f"unknown work item fields: {sorted(unknown)}")
        return cls(**{k: v for k, v in d.items() if k in names})


def check_kpis(kpis) -> dict:
    problems = []
    ks = []
    for k in kpis or []:
        try:
            ks.append(parse_kpi(k))
        except ValidationError as e:
            problems.append(str(e))
    if not ks and not problems:
        problems.append("success KPIs are required (measure op target), e.g. coverage >= 85")
    for k in ks:
        if k.op in NUMERIC_OPS and not isinstance(k.target, (int, float)):
            problems.append(f"KPI {k.measure} {k.op} needs a numeric target, got {k.target!r}")
    return {"ok": not problems, "count": len(ks), "problems": problems}


def validate(item: WorkItem, families: dict) -> dict:
    """{status: ready | needs_refinement, problems, lint, kpis}. Only `ready` may be dispatched."""
    problems = []
    if not item.title:
        problems.append("title is required")
    if not item.family:
        problems.append(f"product family is required (one of {sorted(families)})")
    elif item.family not in families:
        problems.append(f"unknown product family {item.family!r} (one of {sorted(families)})")
    lint = gherkin_lint.lint(item.acceptance)
    problems += [f"acceptance: {e}" for e in lint["errors"]]
    kp = check_kpis(item.kpis)
    problems += kp["problems"]
    return {"status": "ready" if not problems else "needs_refinement", "problems": problems, "lint": lint, "kpis": kp}


def resolve_family(item: WorkItem, families: dict) -> WorkItem:
    """Fill kaneo_project and chief from the family map (config). Never invents a family."""
    f = families.get(item.family or "")
    if f:
        item.kaneo_project = item.kaneo_project or f.get("kaneo_project")
        item.chief = item.chief or f.get("chief")
    return item
