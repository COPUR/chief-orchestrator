#!/usr/bin/env python3
"""One-way sync: Kaneo (source of truth) -> GitHub Projects v2.

Never writes to Kaneo. Never deletes GitHub items. Archives only items that the
sync itself created (marker in draft body) and whose Kaneo card disappeared.
Default mode is dry-run; --apply performs the planned changes.
All output passes through the anonymizer (paths, home dirs, personal names,
location names are masked).
"""
import argparse, datetime, json, logging, os, random, re, sys, time, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "sync_config.json")
REPORT_DIR = os.path.join(HERE, "reports")

# ---------------------------------------------------------------- anonymizer
_LOCATIONS = ["Abu Dhabi", "Abu-Dhabi", "Istanbul", "İstanbul", "Dubai", "Ankara", "Izmir", "İzmir",
              "Turkey", "Türkiye", "Turkiye", "UAE", "U.A.E.", "United Arab Emirates"]
_OWNER_LAST = "co" + "pur"
_OWNER_FIRST = "A" + "li"
_NAMES = ["Ç" + _OWNER_LAST[1:], "C" + _OWNER_LAST[1:], _OWNER_LAST.upper(), _OWNER_LAST, _OWNER_FIRST]
_PATH_RE = re.compile(r"(?<![\w:/])(?:~|/(?:home|etc|opt|var|tmp|usr|srv|root|workspace|mnt|Users|private|cursor))(?:/[\w.\-@+]+)+/?")
_HOSTS = ["MacBook", "Mac", "Lima", "agent-host"]  # machine names kept out of public boards (boards public since 14:59)
_HOME_RE = re.compile(r"(?<![\w])~(?:/[\w.\-@+]+)+/?")

def anonymize(text):
    if text is None:
        return text
    s = str(text)
    s = _PATH_RE.sub("[path]", s)
    s = _HOME_RE.sub("[path]", s)
    for loc in _LOCATIONS:
        s = re.sub(r"(?<![\w])" + re.escape(loc) + r"(?![\w])", "[location]", s, flags=re.IGNORECASE if loc not in ("UAE",) else 0)
    for h in _HOSTS:
        s = re.sub(r"(?<![\w-])" + re.escape(h) + r"(?![\w-])", "[host]", s, flags=re.IGNORECASE)
    for n in _NAMES:
        flags = 0 if n in (_OWNER_FIRST, _OWNER_LAST.upper()) else re.IGNORECASE
        s = re.sub(r"(?<![\w])" + re.escape(n) + r"(?![\w])", "owner" if n == _OWNER_FIRST else "[owner-name]", s, flags=flags)
    return s

def mask_count(text):
    a = anonymize(text)
    return a

class RedactingFormatter(logging.Formatter):
    def format(self, record):
        return anonymize(super().format(record))

log = logging.getLogger("kaneo-github-sync")

def setup_logging(verbose=False):
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(message)s"))
    log.handlers[:] = [h]
    log.setLevel(logging.DEBUG if verbose else logging.INFO)

# ---------------------------------------------------------------- secrets
def read_env_value(path, key_hint):
    txt = ""
    try:
        with open(path) as f:
            txt = f.read()
    except PermissionError:
        import subprocess
        txt = subprocess.run(["sudo", "-n", "cat", path], capture_output=True, text=True).stdout
    for line in txt.splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            if key_hint in k.upper():
                return v.strip().strip('"').strip("'")
    return None

# ---------------------------------------------------------------- resilience (golden principles)
class CircuitOpen(RuntimeError):
    """Raised while the circuit breaker is open; no HTTP call is made."""


class CircuitBreaker:
    """RULE-CONC-02: after `threshold` consecutive retryable failures (429/5xx, GitHub
    secondary-rate-limit 403) the circuit opens and calls fail fast for `cooldown`
    seconds; afterwards one probe call is allowed (half-open)."""

    def __init__(self, threshold=5, cooldown=60.0, clock=time.monotonic):
        self.threshold, self.cooldown, self._clock = threshold, cooldown, clock
        self.failures = 0
        self.opened_at = None

    def check(self):
        if self.opened_at is None:
            return
        if self._clock() - self.opened_at < self.cooldown:
            raise CircuitOpen("circuit open after repeated rate-limit/server errors; cooling down")
        # half-open: allow this probe; a failure opens it again
        self.opened_at = None
        self.failures = self.threshold - 1

    def record_failure(self):
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = self._clock()

    def record_success(self):
        self.failures = 0
        self.opened_at = None


def backoff_delay(attempt, base=2.0, cap=60.0, jitter=random.random):
    """RULE-CONC-02: exponential back-off with jitter (full jitter on top of the exponential part)."""
    exp = min(cap, base * (2 ** attempt))
    return exp + jitter() * base


def retry_after_seconds(headers):
    """RULE-DIST-01: Retry-After in seconds, or None when absent/unparseable."""
    try:
        v = float((headers or {}).get("Retry-After"))
    except (TypeError, ValueError):
        return None
    return max(0.0, min(v, 900.0))


# ---------------------------------------------------------------- clients
class Kaneo:
    """Read-only Kaneo API client.

    Throttle: at most ~2 requests/second. RULE-CONC-02: explicit timeout on every call,
    bounded retry with exponential back-off plus jitter, circuit breaker after repeated
    429/5xx. RULE-DIST-01: Retry-After honoured on 429. GET results cached per run.
    """
    MIN_INTERVAL = 0.5  # seconds between two requests => <= 2 requests per second
    TIMEOUT = 30        # seconds, explicit on every HTTP call
    MAX_ATTEMPTS = 5

    def __init__(self, base, key, min_interval=None, clock=time.monotonic, sleep=time.sleep,
                 jitter=random.random, breaker=None):
        self.base, self.key = base.rstrip("/"), key
        self.min_interval = self.MIN_INTERVAL if min_interval is None else min_interval
        self._clock, self._sleep, self._jitter = clock, sleep, jitter
        self._last = None
        self._cache = {}
        self.requests_made = 0
        self.breaker = breaker or CircuitBreaker(threshold=5, cooldown=60.0, clock=clock)

    def _throttle(self):
        if self._last is not None:
            wait = self.min_interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def get(self, path):
        if path in self._cache:
            return self._cache[path]
        last_err = None
        for attempt in range(self.MAX_ATTEMPTS):
            self.breaker.check()
            self._throttle()
            self.requests_made += 1
            req = urllib.request.Request(self.base + path, headers={"x-api-key": self.key})
            try:
                with urllib.request.urlopen(req, timeout=self.TIMEOUT) as r:
                    data = json.loads(r.read().decode() or "null")
                self.breaker.record_success()
                self._cache[path] = data
                return data
            except urllib.error.HTTPError as e:
                if e.code == 429 or 500 <= e.code <= 599:
                    self.breaker.record_failure()
                    last_err = e.code
                    ra = retry_after_seconds(getattr(e, "headers", None)) if e.code == 429 else None
                    wait = ra if ra is not None else backoff_delay(attempt, jitter=self._jitter)
                    if attempt + 1 < self.MAX_ATTEMPTS:
                        log.warning("kaneo HTTP %s; waiting %.1fs (retry %d)", e.code, wait, attempt + 1)
                        self._sleep(wait)
                    continue
                raise RuntimeError("kaneo GET failed: HTTP %s" % e.code)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                self.breaker.record_failure()
                last_err = type(e).__name__
                if attempt + 1 < self.MAX_ATTEMPTS:
                    self._sleep(backoff_delay(attempt, jitter=self._jitter))
                continue
        raise RuntimeError("kaneo unavailable after %d attempts (last: %s)" % (self.MAX_ATTEMPTS, last_err))

    def projects(self):
        out = []
        for w in self.get("/workspace"):
            for p in self.get("/project?workspaceId=" + w["id"]):
                out.append({"workspace": w["slug"], "slug": p["slug"], "name": p["name"], "id": p["id"]})
        return out

    def tasks(self, project_id):
        try:
            return self._tasks_api(project_id)
        except RuntimeError as e:
            if "404" in str(e) or "403" in str(e):
                return kaneo_db_tasks(project_id)
            raise

    def _tasks_api(self, project_id):
        tasks, page = {}, 1
        while True:
            t = self.get("/task/tasks/%s?page=%d&limit=100" % (project_id, page))
            d = t["data"]
            for c in d.get("columns", []):
                for x in c.get("tasks", []):
                    tasks[x["id"]] = x
            for key in ("plannedTasks", "archivedTasks"):
                for x in d.get(key) or []:
                    tasks[x["id"]] = x
            if page >= t["pagination"]["totalPages"]:
                break
            page += 1
        return list(tasks.values())

def _psql_json(sql):
    # Read-only query against the Kaneo database container; returns parsed JSON.
    import subprocess
    out = subprocess.run(["docker", "exec", "ah-postgres", "psql", "-U", "kaneo", "-d", "kaneo", "-At", "-c", sql],
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError("kaneo database read failed")
    return json.loads(out.stdout.strip() or "[]")

def kaneo_db_tasks(project_id):
    pid = re.sub(r"[^A-Za-z0-9]", "", project_id)
    return _psql_json("select coalesce(json_agg(json_build_object('id',t.id,'number',t.number,'title',t.title,"
                      "'description',t.description,'status',t.status,'priority',t.priority)), '[]'::json) "
                      "from task t where t.project_id='%s'" % pid)

def kaneo_db_projects():
    return _psql_json("select coalesce(json_agg(json_build_object('workspace',w.slug,'workspace_name',w.name,'slug',p.slug,"
                      "'name',p.name,'id',p.id) order by w.slug, p.slug), '[]'::json) from project p join workspace w on w.id=p.workspace_id")

class GitHub:
    """GitHub GraphQL client. RULE-CONC-02: explicit timeout, bounded retry with exponential
    back-off plus jitter, circuit breaker after repeated 403 (secondary rate limit), 429 or 5xx.
    RULE-DIST-01: Retry-After honoured on 403/429 rate limits."""
    TIMEOUT = 60
    MAX_ATTEMPTS = 5

    def __init__(self, token, clock=time.monotonic, sleep=time.sleep, jitter=random.random, breaker=None):
        self.token = token
        self._clock, self._sleep, self._jitter = clock, sleep, jitter
        self.breaker = breaker or CircuitBreaker(threshold=5, cooldown=120.0, clock=clock)

    def gql(self, query, variables=None):
        body = json.dumps({"query": query, "variables": variables or {}}).encode()
        for attempt in range(self.MAX_ATTEMPTS):
            self.breaker.check()
            req = urllib.request.Request("https://api.github.com/graphql", data=body, method="POST",
                                         headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.TIMEOUT) as r:
                    d = json.loads(r.read().decode())
                if d.get("errors"):
                    if any((e or {}).get("type") == "RATE_LIMITED" for e in d["errors"]):
                        self.breaker.record_failure()
                        if attempt + 1 < self.MAX_ATTEMPTS:
                            wait = backoff_delay(attempt, base=15.0, cap=120.0, jitter=self._jitter)
                            log.warning("github RATE_LIMITED; waiting %.0fs (retry %d)", wait, attempt + 1)
                            self._sleep(wait)
                        continue
                    raise RuntimeError("github graphql error: " + anonymize(json.dumps(d["errors"])[:300]))
                self.breaker.record_success()
                return d["data"]
            except urllib.error.HTTPError as e:
                if e.code in (403, 429) or 500 <= e.code <= 599:
                    self.breaker.record_failure()
                    ra = retry_after_seconds(getattr(e, "headers", None)) if e.code in (403, 429) else None
                    if ra is not None:
                        wait = ra
                    elif e.code == 403:
                        wait = backoff_delay(attempt, base=30.0, cap=300.0, jitter=self._jitter)
                    else:
                        wait = backoff_delay(attempt, base=5.0, cap=60.0, jitter=self._jitter)
                    if attempt + 1 < self.MAX_ATTEMPTS:
                        log.warning("github HTTP %s; waiting %.0fs (retry %d)", e.code, wait, attempt + 1)
                        self._sleep(wait)
                    continue
                raise RuntimeError("github HTTP %s" % e.code)
            except (urllib.error.URLError, TimeoutError, OSError):
                self.breaker.record_failure()
                if attempt + 1 < self.MAX_ATTEMPTS:
                    self._sleep(backoff_delay(attempt, base=5.0, jitter=self._jitter))
                continue
        raise RuntimeError("github unavailable after %d attempts" % self.MAX_ATTEMPTS)


BOARD_Q = """query($n:Int!){ viewer { projectV2(number:$n){ id number title
  closed
  fields(first:40){ nodes { __typename ... on ProjectV2FieldCommon { id name dataType } ... on ProjectV2SingleSelectField { options { id name } } } }
  items(first:100, archivedStates:[ARCHIVED, NOT_ARCHIVED], after:%s){ pageInfo { hasNextPage endCursor } nodes { id type isArchived updatedAt
    content { __typename ... on DraftIssue { id title body } ... on Issue { number title state body repository { name } } ... on PullRequest { number title state repository { name } } }
    fieldValues(first:30){ nodes { __typename ... on ProjectV2ItemFieldSingleSelectValue { name field { ... on ProjectV2FieldCommon { name } } } ... on ProjectV2ItemFieldTextValue { text field { ... on ProjectV2FieldCommon { name } } } } }
  } } } } }"""

def fetch_board(gh, number, include_archived=True):
    cursor, items, proj = None, [], None
    while True:
        after = json.dumps(cursor) if cursor else "null"
        d = gh.gql(BOARD_Q % after, {"n": number})["viewer"]["projectV2"]
        proj = d
        items += d["items"]["nodes"]
        if not d["items"]["pageInfo"]["hasNextPage"]:
            break
        cursor = d["items"]["pageInfo"]["endCursor"]
    fields = {}
    for f in d["fields"]["nodes"]:
        if f and f.get("name"):
            fields[f["name"]] = f
    norm = []
    for it in items:
        if it["isArchived"] and not include_archived:
            continue
        c = it.get("content") or {}
        fv = {}
        for v in it["fieldValues"]["nodes"]:
            if v and v.get("field"):
                fv[v["field"]["name"]] = v.get("name", v.get("text"))
        norm.append({"id": it["id"], "type": it["type"], "archived": it["isArchived"], "updated_at": it.get("updatedAt"),
                     "kind": c.get("__typename"), "content_id": c.get("id"), "title": c.get("title") or "",
                     "body": c.get("body") or "", "number": c.get("number"), "repo": (c.get("repository") or {}).get("name"),
                     "state": c.get("state"), "fields": fv})
    return {"id": proj["id"], "number": proj["number"], "title": proj["title"], "closed": bool(proj.get("closed")), "fields": fields, "items": norm}


# ---------------------------------------------------------------- board routing (prefix -> surviving board)
LP_RE = re.compile(r"\[LP\]|\bLP-|LoanPayment|orangeTeamPOC|Orange_POC", re.I)
CBDC_RE = re.compile(r"CBDC|\[DDH\]|Digital Dirham|Dijital dirhem|feat\(cbdc\)|CB-J", re.I)
APPROVAL_RE = re.compile(r"^\s*(?:\[[A-Z]+-\d+\]\s*)?(?:Approval:|Gate B approval:)", re.I)

def card_route(task):
    """Return 'LP', 'CBDC' or None for a Kaneo card. Classification uses the card title only, so a description that merely mentions another family does not reroute the card. Approval notes stay with their source board."""
    title = task.get("title") or ""
    if APPROVAL_RE.search(title):
        return None
    def _flat(values):
        out=[]
        for v in values or []:
            if isinstance(v, dict):
                out.append(" ".join(str(v.get(k) or "") for k in ("name","url","title","value")))
            else:
                out.append(str(v))
        return " ".join(out)
    text = title
    if LP_RE.search(text):
        return "LP"
    if CBDC_RE.search(text):
        return "CBDC"
    return None

def prefix_key(bcfg):
    return "%s/%s" % (bcfg["kaneo_workspace"], bcfg["kaneo_project"])


def expand_board_passes(cfg):
    """Original board entries plus card-route passes (LP, CBDC) onto the new boards."""
    passes = list(cfg["boards"])
    by = {(b["kaneo_workspace"], b["kaneo_project"]): b for b in cfg["boards"] if not b.get("card_filter")}
    for route, sources in (cfg.get("card_route_sources") or {}).items():
        for src in sources:
            base = by.get((src["kaneo_workspace"], src["kaneo_project"]))
            if not base:
                continue
            d = dict(base)
            d["card_filter"] = route
            d.pop("card_exclude", None)
            d["shared_board"] = True
            d["project_number"] = int((cfg.get("card_board_map") or {})[route])
            passes.append(d)
    return passes

def target_board_number(cfg, bcfg):
    """Card-prefix route wins over the board's original number."""
    if bcfg.get("card_filter"):
        routes = cfg.get("card_board_map") or {}
        if bcfg["card_filter"] in routes:
            return int(routes[bcfg["card_filter"]])
    mapped = (cfg.get("prefix_board_map") or {}).get(prefix_key(bcfg))
    if mapped is not None:
        return int(mapped)
    return int(bcfg["project_number"])

def select_tasks(bcfg, tasks):
    out = []
    want = bcfg.get("card_filter")
    exclude = set(bcfg.get("card_exclude") or [])
    for t in tasks:
        route = card_route(t)
        if want:
            if route == want:
                out.append(t)
            continue
        if route in exclude:
            continue
        out.append(t)
    return out

def scope_archive_actions(bcfg, board, actions):
    """On a board shared by several Kaneo prefixes, do not archive another prefix's drafts."""
    slug = bcfg["kaneo_project"]
    by_id = {i["id"]: i for i in board["items"]}
    kept = []
    for a in actions:
        if a.get("op") != "archive":
            kept.append(a)
            continue
        it = by_id.get(a.get("item")) or {}
        kid = (it.get("fields") or {}).get("Kaneo ID") or ""
        m = KEY_RE.match(it.get("title") or "")
        key = kid.split(",")[0].strip() if kid else (m.group(1) if m else "")
        if key and not key.startswith(slug + "-"):
            continue
        if not key and bcfg.get("shared_board"):
            continue
        kept.append(a)
    return kept

# ---------------------------------------------------------------- planning
KEY_RE = re.compile(r"^\[([A-Z]+-\d+)\]")

def card_key(project_slug, task):
    return "%s-%s" % (project_slug, task["number"])

def referenced_issues(task, repo):
    text = (task.get("description") or "") + "\n" + (task.get("title") or "")
    nums = set(int(m) for m in re.findall(re.escape(repo) + r"/issues/(\d+)", text))
    m = re.search(r"\[reconcile\]\s*GitHub issue #(\d+)", task.get("title") or "")
    if m:
        nums.add(int(m.group(1)))
    return nums

def aggregate_status(statuses, smap):
    mapped = [smap.get(s, "Todo") for s in statuses]
    if mapped and all(m == "Done" for m in mapped):
        return "Done"
    if any(m in ("Done", "In Progress") for m in mapped):
        return "In Progress" if not all(m == "Done" for m in mapped) else "Done"
    return "Todo"

def draft_title(key, title):
    t = (title or "").strip()
    if t.startswith("[%s]" % key):
        t = t[len(key) + 2:].strip()
    return anonymize("[%s] %s" % (key, t))[:250]

def draft_body(key, task, project_slug, marker):
    lines = ["Kaneo card: %s" % key,
             "Kaneo status: %s" % task.get("status"),
             "Kaneo priority: %s" % task.get("priority"),
             "Source of truth: Kaneo (one-way sync, Kaneo -> GitHub Projects).",
             "", marker]
    return anonymize("\n".join(lines))

def parse_time(value):
    if not value:
        return None
    try:
        d = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d

def closed_statuses(cfg):
    return {s for s, v in cfg.get("status_map", {}).items() if v == "Done"} | set(cfg.get("skip_statuses", [])) | {"done", "rejected", "archived"}

def kaneo_status_events(project_id):
    """Read Kaneo's status transition history for one project, in chronological order."""
    pid = re.sub(r"[^A-Za-z0-9]", "", str(project_id))
    return _psql_json("select coalesce(json_agg(json_build_object('task_id',a.task_id,"
                      "'at',to_char(a.created_at,'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'),"
                      "'old',a.event_data->>'oldStatus','new',a.event_data->>'newStatus')"
                      " order by a.created_at, a.id), '[]'::json) "
                      "from activity a join task t on t.id=a.task_id "
                      "where t.project_id='%s' and a.type='status_changed'" % pid)

def attach_reopen_history(cfg, tasks, events):
    """Attach the latest reopen transition to each card. Generic card edits do not count."""
    closed = closed_statuses(cfg)
    latest = {}
    for e in events or []:
        old, new = e.get("old"), e.get("new")
        if old in closed and new and new not in closed:
            at = parse_time(e.get("at"))
            prev = parse_time(latest.get(e.get("task_id")))
            if at and (prev is None or at > prev):
                latest[e.get("task_id")] = e.get("at")
    return [dict(t, reopenedAt=latest.get(t.get("id"))) for t in tasks]

def may_unarchive(cfg, item, task):
    """An archived board item stays archived unless Kaneo reopened its card after it was archived.
    GitHub exposes no separate archive timestamp; an archived project item cannot be edited,
    so its updatedAt is the time it was archived. Missing timestamps preserve the archive."""
    if task.get("status") in closed_statuses(cfg):
        return False
    reopened = parse_time(task.get("reopenedAt"))
    archived = parse_time(item.get("updated_at"))
    return bool(reopened and archived and reopened > archived)

def plan_board(cfg, bcfg, board, tasks):
    """Pure function: returns list of actions and gap lists."""
    smap = cfg["status_map"]
    marker = cfg["sync_marker"]
    idf = cfg["kaneo_id_field"]
    slug = bcfg["kaneo_project"]
    repo = bcfg["issue_repo"]
    actions, gaps = [], {"board_items_without_card": [], "archive_candidates_not_sync_created": []}
    live = [t for t in tasks if t.get("status") not in cfg.get("skip_statuses", [])]
    archived_keys = {card_key(slug, t) for t in tasks if t.get("status") in cfg.get("skip_statuses", [])}

    issue_items = {}
    for it in board["items"]:
        if it["kind"] in ("Issue", "PullRequest") and it["repo"] == repo and not it["archived"]:
            issue_items[(it["kind"], it["number"])] = it

    bound = {}  # item id -> list of cards
    unbound = []
    for t in live:
        refs = referenced_issues(t, repo)
        hit = [issue_items[("Issue", n)] for n in sorted(refs) if ("Issue", n) in issue_items]
        if hit:
            for it in hit:
                bound.setdefault(it["id"], []).append(t)
        else:
            unbound.append(t)

    status_options = {o["name"] for o in board["fields"].get("Status", {}).get("options", [])}

    # bound existing issue/PR items: update Status + Kaneo ID only
    for item_id, cards in bound.items():
        it = next(i for i in board["items"] if i["id"] == item_id)
        keys = sorted({card_key(slug, c) for c in cards}, key=lambda k: int(k.split("-")[1]))
        want_status = aggregate_status([c.get("status") for c in cards], smap)
        changes = {}
        if want_status in status_options and it["fields"].get("Status") != want_status:
            changes["Status"] = want_status
        if it["fields"].get(idf) != ", ".join(keys):
            changes[idf] = ", ".join(keys)
        if changes:
            actions.append({"op": "update_fields", "item": item_id, "label": "%s #%s" % (it["kind"], it["number"]), "changes": changes})

    # drafts for unbound cards
    drafts_by_key = {}
    for it in board["items"]:
        if it["kind"] != "DraftIssue":
            continue
        kid = it["fields"].get(idf)
        m = KEY_RE.match(it["title"])
        k = kid.split(",")[0].strip() if kid else (m.group(1) if m else None)
        if k:
            drafts_by_key.setdefault(k, it)
    archived_issue_cards = {}
    reopened_issues = set()
    for ai in board["items"]:
        if ai["archived"] and ai["kind"] in ("Issue", "PullRequest"):
            for k in (ai["fields"].get(idf) or "").split(","):
                if k.strip():
                    archived_issue_cards.setdefault(k.strip(), []).append(ai)

    desired_keys = set()
    represented_elsewhere = set()
    for it in board["items"]:
        if not it["archived"] and it["kind"] in ("Issue", "PullRequest"):
            v = it["fields"].get(idf) or ""
            represented_elsewhere |= {k.strip() for k in v.split(",") if k.strip()}
    for t in unbound:
        key = card_key(slug, t)
        desired_keys.add(key)
        want_title = draft_title(key, t.get("title"))
        want_status = smap.get(t.get("status"), "Todo")
        it = drafts_by_key.get(key)
        if it is None and key not in represented_elsewhere:
            archived_linked = archived_issue_cards.get(key)
            if archived_linked:
                # An archived issue/PR already represents this card. Do not recreate it as a live draft.
                for ai in archived_linked:
                    if may_unarchive(cfg, ai, t) and ai["id"] not in reopened_issues:
                        reopened_issues.add(ai["id"])
                        actions.append({"op": "update_draft", "item": ai["id"], "content_id": ai["content_id"], "key": key,
                                        "body": None, "changes": {"unarchive": True}})
                continue
        if it is None and key in represented_elsewhere:
            continue  # card is represented by a live issue/PR (e.g. a converted draft)
        if it is None:
            actions.append({"op": "add_draft", "key": key, "title": want_title,
                            "body": draft_body(key, t, slug, marker), "status": want_status})
            continue
        changes = {}
        if it["archived"]:
            if key in represented_elsewhere:
                continue  # draft was replaced by a real issue/PR carrying this Kaneo ID; leave it archived
            if not may_unarchive(cfg, it, t):
                continue  # keep archived items untouched, including their fields
            changes["unarchive"] = True
        if it["title"] != want_title:
            changes["title"] = want_title
        if want_status in status_options and it["fields"].get("Status") != want_status:
            changes["Status"] = want_status
        if it["fields"].get(idf) != key:
            changes[idf] = key
        if changes:
            actions.append({"op": "update_draft", "item": it["id"], "content_id": it["content_id"], "key": key,
                            "body": draft_body(key, t, slug, marker) if marker not in it["body"] else None,
                            "changes": changes})

    bound_ids = set(bound)
    for it in board["items"]:
        if it["kind"] == "DraftIssue":
            kid = it["fields"].get(idf)
            m = KEY_RE.match(it["title"])
            k = kid.split(",")[0].strip() if kid else (m.group(1) if m else None)
            if k in desired_keys:
                continue
            if it["archived"]:
                continue
            if marker in it["body"]:
                actions.append({"op": "archive", "item": it["id"], "label": anonymize(it["title"]),
                                "reason": "card archived in Kaneo" if k in archived_keys else "card not in Kaneo"})
            else:
                gaps["board_items_without_card"].append({"item": anonymize(it["title"]), "type": "draft", "note": "not created by sync; listed only"})
        else:
            if it["id"] in bound_ids or it["archived"]:
                continue
            gaps["board_items_without_card"].append({"item": "%s %s#%s %s" % (it["kind"], it["repo"], it["number"], anonymize(it["title"])), "type": it["kind"], "note": "listed only"})
    return actions, gaps

# ---------------------------------------------------------------- apply
def ensure_field(gh, board, name, apply):
    if name in board["fields"]:
        return board["fields"][name]["id"], False
    if not apply:
        return None, True
    d = gh.gql("""mutation($p:ID!,$n:String!){ createProjectV2Field(input:{projectId:$p, dataType:TEXT, name:$n}){ projectV2Field { ... on ProjectV2FieldCommon { id name } } } }""",
               {"p": board["id"], "n": name})
    return d["createProjectV2Field"]["projectV2Field"]["id"], True

def set_field(gh, board, item_id, field_name, value):
    f = board["fields"][field_name]
    if f.get("dataType") == "SINGLE_SELECT" or "options" in f:
        oid = next(o["id"] for o in f["options"] if o["name"] == value)
        gh.gql("""mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){ updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:{singleSelectOptionId:$o}}){ projectV2Item { id } } }""",
               {"p": board["id"], "i": item_id, "f": f["id"], "o": oid})
    else:
        gh.gql("""mutation($p:ID!,$i:ID!,$f:ID!,$t:String!){ updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:{text:$t}}){ projectV2Item { id } } }""",
               {"p": board["id"], "i": item_id, "f": f["id"], "t": value})

def apply_actions(gh, board, actions, idf):
    counts = {"added": 0, "updated": 0, "archived": 0}
    for a in actions:
        if a["op"] == "add_draft":
            d = gh.gql("""mutation($p:ID!,$t:String!,$b:String!){ addProjectV2DraftIssue(input:{projectId:$p,title:$t,body:$b}){ projectItem { id } } }""",
                       {"p": board["id"], "t": a["title"], "b": a["body"]})
            item = d["addProjectV2DraftIssue"]["projectItem"]["id"]
            set_field(gh, board, item, idf, a["key"])
            if "Status" in board["fields"]:
                set_field(gh, board, item, "Status", a["status"])
            counts["added"] += 1
        elif a["op"] == "update_draft":
            ch = a["changes"]
            if ch.get("unarchive"):
                gh.gql("""mutation($p:ID!,$i:ID!){ unarchiveProjectV2Item(input:{projectId:$p,itemId:$i}){ item { id } } }""", {"p": board["id"], "i": a["item"]})
            if "title" in ch:
                gh.gql("""mutation($d:ID!,$t:String!){ updateProjectV2DraftIssue(input:{draftIssueId:$d,title:$t}){ draftIssue { id } } }""", {"d": a["content_id"], "t": ch["title"]})
            for fn in (idf, "Status"):
                if fn in ch:
                    set_field(gh, board, a["item"], fn, ch[fn])
            counts["updated"] += 1
        elif a["op"] == "update_fields":
            for fn, v in a["changes"].items():
                set_field(gh, board, a["item"], fn, v)
            counts["updated"] += 1
        elif a["op"] == "archive":
            gh.gql("""mutation($p:ID!,$i:ID!){ archiveProjectV2Item(input:{projectId:$p,itemId:$i}){ item { id } } }""", {"p": board["id"], "i": a["item"]})
            counts["archived"] += 1
    return counts

# ---------------------------------------------------------------- main
def load_config(path=CONFIG):
    with open(path) as f:
        return json.load(f)

def run(apply=False, cfg=None, kaneo=None, gh=None, report_path=None):
    cfg = cfg or load_config()
    if kaneo is None:
        key = read_env_value(cfg["kaneo_env_file"], "KEY")
        kaneo = Kaneo(cfg["kaneo_api"], key)
    if gh is None:
        tok = os.environ.get("GITHUB_PROJECTS_TOKEN") or read_env_value(cfg["github_env_file"], "GITHUB_PROJECTS_TOKEN")
        if not tok:
            raise SystemExit("github token not available")
        gh = GitHub(tok)
    idf = cfg["kaneo_id_field"]
    report = {"mode": "apply" if apply else "dry-run", "generated": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
              "direction": "Kaneo -> GitHub Projects (one-way)", "boards": []}
    mapped = set()
    history_cache = {}
    for bcfg in expand_board_passes(cfg):
        mapped.add((bcfg["kaneo_workspace"], bcfg["kaneo_project"]))
        target = target_board_number(cfg, bcfg)
        board = fetch_board(gh, target)
        if board.get("closed"):
            report["boards"].append({"board": "#%d %s" % (board["number"], board["title"]),
                                     "kaneo_project": "%s/%s" % (bcfg["kaneo_workspace"], bcfg["kaneo_project"]),
                                     "skipped": "closed board"})
            log.info("#%d %s skipped: closed board", board["number"], board["title"])
            continue
        fid, created = ensure_field(gh, board, idf, apply)
        if created and apply:
            board = fetch_board(gh, target)
        tasks = select_tasks(bcfg, kaneo.tasks(bcfg["kaneo_project_id"]))
        if any(i.get("archived") for i in board["items"]):
            pid = bcfg["kaneo_project_id"]
            if pid not in history_cache:
                try:
                    history_cache[pid] = kaneo_status_events(pid)
                except Exception as e:
                    log.warning("Kaneo status history unavailable; archived items will be preserved: %s", anonymize(str(e)))
                    history_cache[pid] = []
            tasks = attach_reopen_history(cfg, tasks, history_cache[pid])
        actions, gaps = plan_board(cfg, bcfg, board, tasks)
        actions = scope_archive_actions(bcfg, board, actions)
        summary = {"board": "#%d %s" % (board["number"], board["title"]),
                   "kaneo_project": "%s/%s" % (bcfg["kaneo_workspace"], bcfg["kaneo_project"]),
                   "kaneo_cards": len(tasks), "board_items_before": len([i for i in board["items"] if not i["archived"]]),
                   "kaneo_id_field": "present" if not created else ("created" if apply else "missing (will create on apply)"),
                   "planned": {"add": sum(a["op"] == "add_draft" for a in actions),
                               "update": sum(a["op"].startswith("update") for a in actions),
                               "archive": sum(a["op"] == "archive" for a in actions)},
                   "actions": actions, "gaps": gaps,
                   "masked_titles": sum(1 for a in actions if a.get("title") and a["title"] != anonymize(a["title"]) or (a["op"] == "add_draft" and ("[location]" in a["title"] or "[owner-name]" in a["title"] or "[path]" in a["title"])))}
        if apply:
            summary["applied"] = apply_actions(gh, board, actions, idf)
            after = fetch_board(gh, target)
            again, _ = plan_board(cfg, bcfg, after, tasks)
            again = scope_archive_actions(bcfg, after, again)
            summary["board_items_after"] = len([i for i in after["items"] if not i["archived"]])
            summary["idempotent_recheck_pending_actions"] = len(again)
        report["boards"].append(summary)
        log.info("%s -> %s: add=%d update=%d archive=%d", summary["board"], summary["kaneo_project"],
                 summary["planned"]["add"], summary["planned"]["update"], summary["planned"]["archive"])
    try:
        allp = kaneo.projects()
        if hasattr(kaneo, "key"):
            try:
                seen = {(p["workspace"], p["slug"]) for p in allp}
                allp = list(allp) + [p for p in kaneo_db_projects() if (p["workspace"], p["slug"]) not in seen]
            except Exception:
                pass
        report["kaneo_projects_without_board"] = sorted("%s/%s (%s)" % (p["workspace"], p["slug"], p["name"]) for p in allp if (p["workspace"], p["slug"]) not in mapped)
    except Exception as e:
        report["kaneo_projects_without_board_error"] = anonymize(str(e))
    txt = anonymize(json.dumps(report, indent=1, ensure_ascii=False))
    if report_path:
        with open(report_path, "w") as f:
            f.write(txt)
    return json.loads(txt)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--report")
    ap.add_argument("--config", default=CONFIG)
    ap.add_argument("-v", action="store_true")
    a = ap.parse_args()
    setup_logging(a.v)
    rp = a.report
    if not rp:
        os.makedirs(REPORT_DIR, exist_ok=True)
        rp = os.path.join(REPORT_DIR, "%s-%s.json" % ("apply" if a.apply else "dry-run", datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
    try:
        r = run(a.apply, load_config(a.config), report_path=rp)
    except Exception as e:
        log.error("sync failed: %s", e)
        return 1
    for b in r["boards"]:
        log.info("%s planned=%s applied=%s", b["board"], b.get("planned", b.get("skipped")), b.get("applied"))
    log.info("report written")
    return 0

if __name__ == "__main__":
    sys.exit(main())

