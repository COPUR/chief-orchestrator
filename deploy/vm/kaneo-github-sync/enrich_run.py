#!/usr/bin/env python3
"""Enrichment pass: fill board fields, convert drafts to issues/PRs where the repo is known.

Runs after the base sync. One-way (Kaneo -> GitHub). Never deletes items.
Drafts replaced by an existing issue/PR are archived (reversible), never deleted.
Default is dry-run; --apply performs changes.
"""
import argparse, datetime, json, os, re, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sync, enrich

FIELD_SPECS_NEW = [
    ("Priority", "SINGLE_SELECT", ["P0", "P1", "P2", "P3"]),
    ("Workstream", "TEXT", None),
    ("Delivery Stage", "SINGLE_SELECT", ["Backlog", "Ready", "In Progress", "In Review", "Blocked", "Done"]),
    ("Delivery Wave", "TEXT", None),
    ("Agent-FTE Owners", "TEXT", None),
    ("T-shirt Size", "SINGLE_SELECT", ["S", "M", "L", "XL"]),
    ("Release Gate", "SINGLE_SELECT", ["G1 Governed Core", "G2 Bounded Pilot", "G3 Controlled Scale", "G4 Industrial Adoption"]),
    ("Risk Class", "SINGLE_SELECT", ["Regulatory", "Security", "Cost", "Resilience", "Delivery", "Documentation"]),
    ("Agent-FTE Line", "SINGLE_SELECT", ["Agent1-Agent5 Core", "Agent6 Architecture", "Agent7 DevSecOps", "Agent8 Data", "Agent9 SRE", "Agent10 Business"]),
]
TRACKED = ["Priority", "Workstream", "Delivery Stage", "Delivery Wave", "Agent-FTE Owners", "T-shirt Size",
           "Release Gate", "Risk Class", "Agent-FTE Line"]

def db_cards(project_id):
    pid = re.sub(r"[^A-Za-z0-9]", "", project_id)
    rows = sync._psql_json("select coalesce(json_agg(json_build_object('id',t.id,'number',t.number,'title',t.title,"
                           "'description',t.description,'status',t.status,'priority',t.priority)), '[]'::json) from task t where t.project_id='%s'" % pid)
    labels = sync._psql_json("select coalesce(json_agg(json_build_object('tid',l.task_id,'name',l.name)), '[]'::json) from label l join task t on t.id=l.task_id where t.project_id='%s'" % pid)
    links = sync._psql_json("select coalesce(json_agg(json_build_object('tid',e.task_id,'url',e.url)), '[]'::json) from external_link e join task t on t.id=e.task_id where t.project_id='%s'" % pid)
    cfs = sync._psql_json("select coalesce(json_agg(json_build_object('tid',v.task_id,'v',v.value)), '[]'::json) from custom_field_value v join custom_field_definition d on d.id=v.field_id join task t on t.id=v.task_id where d.name='Pull request' and t.project_id='%s'" % pid)
    parents = sync._psql_json("select coalesce(json_agg(json_build_object('child',r.target_task_id,'parent',r.source_task_id)), '[]'::json) from task_relation r join task t on t.id=r.target_task_id where r.relation_type='subtask' and t.project_id='%s'" % pid)
    by = {r["id"]: r for r in rows}
    for r in rows:
        r["labels"], r["links"], r["custom_pr"], r["parent_ids"] = [], [], [], []
    for x in cfs:
        if x["tid"] in by:
            by[x["tid"]]["custom_pr"].append(x["v"])
    for x in parents:
        if x["child"] in by:
            by[x["child"]]["parent_ids"].append(x["parent"])
    for l in labels:
        if l["tid"] in by:
            by[l["tid"]]["labels"].append(l["name"])
    for l in links:
        if l["tid"] in by:
            by[l["tid"]]["links"].append(l["url"])
    return rows

_repo_cache = {}

def list_repos(gh):
    repos, cur = [], None
    while True:
        d = gh.gql('query($c:String){ viewer { repositories(first:100, after:$c, ownerAffiliations:[OWNER]) { pageInfo{hasNextPage endCursor} nodes { id name } } } }', {"c": cur})["viewer"]["repositories"]
        repos += d["nodes"]
        if not d["pageInfo"]["hasNextPage"]:
            return {r["name"]: r["id"] for r in repos}
        cur = d["pageInfo"]["endCursor"]

def repo_items(gh, repo):
    if repo in _repo_cache:
        return _repo_cache[repo]
    out = []
    for kind, field in (("Issue", "issues"), ("PullRequest", "pullRequests")):
        cur = None
        while True:
            q = 'query($r:String!,$c:String){ repository(owner:"COPUR", name:$r){ %s(first:100, after:$c) { pageInfo{hasNextPage endCursor} nodes { id number title body state labels(first:20){nodes{name}} %s } } } }' % (
                field, "milestone{title}" if kind == "Issue" else "")
            d = gh.gql(q, {"r": repo, "c": cur})["repository"]
            if d is None:
                break
            for n in d[field]["nodes"]:
                n["kind"] = kind
                n["repo"] = repo
                out.append(n)
            if not d[field]["pageInfo"]["hasNextPage"]:
                break
            cur = d[field]["pageInfo"]["endCursor"]
    _repo_cache[repo] = out
    return out

def opts(board, name):
    f = board["fields"].get(name)
    return [o["name"] for o in f.get("options", [])] if f else []

def item_keys(it, idf):
    v = it["fields"].get(idf)
    if v:
        return [k.strip() for k in v.split(",") if k.strip()]
    m = sync.KEY_RE.match(it["title"] or "")
    return [m.group(1)] if m else []

def desired_fields(board, bcfg, cards, epic_fields):
    """cards: list of Kaneo cards represented by the item. epic_fields: fields of the parent epic item or {}."""
    want = {}
    f = board["fields"]
    slug = bcfg["kaneo_project"]
    # Priority
    if "Priority" in f:
        ps = [enrich.derive_priority(c) for c in cards]
        ps = [p for p in ps if p]
        if not ps:
            ps = [p for p in (enrich.derive_priority_native(c) for c in cards) if p]
        if ps:
            p = sorted(ps)[0]  # highest priority among represented cards
            o = enrich.priority_option(p, opts(board, "Priority"))
            if o:
                want["Priority"] = o
        elif epic_fields.get("Priority"):
            want["Priority"] = epic_fields["Priority"]
    if "Workstream" in f:
        vals = []
        for c in cards:
            if bcfg.get("issue_repo") == "AgentiveArchitectureFW_v3":
                v = enrich.derive_workstream_xbf(c, opts(board, "Workstream") or [])
            else:
                v = enrich.match_option(enrich.derive_marker(c, "Workstream"), opts(board, "Workstream")) if opts(board, "Workstream") else enrich.derive_marker(c, "Workstream")
            if not v:
                doms = sorted({l.split(":", 1)[1] for l in c.get("labels") or [] if l.startswith("domain:") and l != "domain:none-in-docs"})
                if doms and not opts(board, "Workstream"):
                    v = ", ".join(doms)
            if v:
                vals.append(v)
        if not vals and not opts(board, "Workstream"):
            # recorded '**Epic:**' line on the card (text Workstream fields only)
            vals = [v for v in (enrich.derive_epic_marker(c) for c in cards) if v]
        if vals:
            want["Workstream"] = vals[0]
        elif epic_fields.get("Workstream"):
            want["Workstream"] = epic_fields["Workstream"]
    if "Delivery Wave" in f:
        for c in cards:
            v = enrich.derive_wave(c, opts(board, "Delivery Wave")) if opts(board, "Delivery Wave") else None
            if not v and not opts(board, "Delivery Wave"):
                m = re.search(r"\bWave ([123])\b", enrich._txt(c))
                v = "Wave " + m.group(1) if m else None
            if v:
                want["Delivery Wave"] = v
                break
        if "Delivery Wave" not in want and epic_fields.get("Delivery Wave"):
            want["Delivery Wave"] = epic_fields["Delivery Wave"]
    for name in ("Agent-FTE Owners", "Agent-FTE Line", "T-shirt Size", "Release Gate", "Risk Class"):
        if name in f:
            for c in cards:
                v = enrich.derive_marker(c, name)
                if v and opts(board, name):
                    v = enrich.match_option(v, opts(board, name))
                if v:
                    want[name] = v
                    break
            if name not in want and name == "Agent-FTE Owners" and not opts(board, name):
                # recorded '**Owner:**' role on the card (text field only)
                for c in cards:
                    v = enrich.derive_owner_marker(c)
                    if v:
                        want[name] = sync.anonymize(v)
                        break
            if name not in want and epic_fields.get(name):
                want[name] = epic_fields[name]
    if "Delivery Stage" in f:
        order = ["Blocked", "In Progress", "In Review", "Ready", "Backlog", "Done"]
        vals = [enrich.derive_delivery_stage(c, opts(board, "Delivery Stage")) for c in cards]
        vals = [v for v in vals if v]
        if vals:
            if all(v == "Done" for v in vals):
                want["Delivery Stage"] = "Done"
            else:
                live = [v for v in vals if v != "Done"] or vals
                want["Delivery Stage"] = sorted(live, key=lambda v: order.index(v) if v in order else 99)[0]
    return want

def ensure_fields(gh, board, apply, created_log):
    if board["number"] in (2, 3):
        return board
    missing = [s for s in FIELD_SPECS_NEW if s[0] not in board["fields"]]
    for name, dtype, options in missing:
        created_log.append(name)
        if apply:
            if options:
                gh.gql("""mutation($p:ID!,$n:String!,$o:[ProjectV2SingleSelectFieldOptionInput!]){ createProjectV2Field(input:{projectId:$p, dataType:SINGLE_SELECT, name:$n, singleSelectOptions:$o}){ projectV2Field { ... on ProjectV2FieldCommon { id } } } }""",
                       {"p": board["id"], "n": name, "o": [{"name": o, "color": "GRAY", "description": ""} for o in options]})
            else:
                gh.gql("""mutation($p:ID!,$n:String!){ createProjectV2Field(input:{projectId:$p, dataType:TEXT, name:$n}){ projectV2Field { ... on ProjectV2FieldCommon { id } } } }""",
                       {"p": board["id"], "n": name})
    if missing and apply:
        board = sync.fetch_board(gh, board["number"])
    elif missing:
        for name, dtype, options in missing:
            board["fields"][name] = {"id": None, "name": name, "dataType": dtype, "options": [{"id": o, "name": o} for o in (options or [])]}
            if not options:
                board["fields"][name].pop("options")
    return board

def set_value(gh, board, item_id, name, value):
    sync.set_field(gh, board, item_id, name, value)



issues_disabled = set()

def plan_enrich(gh, cfg, bcfg, board, cards, repos):
    idf = cfg["kaneo_id_field"]
    marker = cfg["sync_marker"]
    slug = bcfg["kaneo_project"]
    repo_of_board = bcfg.get("issue_repo")
    by_key = {sync.card_key(slug, c): c for c in cards}
    live_items = [i for i in board["items"] if not i["archived"]]
    # epic items: original issues on the board, keyed by issue number
    epic_by_num = {i["number"]: i for i in live_items if i["kind"] == "Issue" and i["repo"] == repo_of_board}
    on_board_content = {(i["kind"], i["repo"], i["number"]): i for i in live_items if i["kind"] in ("Issue", "PullRequest")}
    actions, notes = [], []
    claimed = {}
    repo_of = {}
    item_by_key = {}
    for it in live_items:
        ks_ = item_keys(it, idf)
        if len(ks_) == 1:
            item_by_key.setdefault(ks_[0], it)
    for c in cards:
        repo_of[sync.card_key(slug, c)] = enrich.repo_candidates(c, repos.keys())
    key_by_id = {c["id"]: sync.card_key(slug, c) for c in cards}
    parent_key = {}
    for c in cards:
        k = sync.card_key(slug, c)
        m = re.search(r"\*\*Parent:\*\*\s*(" + re.escape(slug) + r"-\d+)", c.get("description") or "")
        if m:
            parent_key[k] = m.group(1)
        for pid_ in c.get("parent_ids") or []:
            if pid_ in key_by_id:
                parent_key.setdefault(k, key_by_id[pid_])
        if repo_of[k][0] is None and not repo_of[k][1]:
            r2, why2 = enrich.repo_from_extra(c, repos.keys())
            if r2:
                repo_of[k] = (r2, [], why2)
    for c in cards:
        k = sync.card_key(slug, c)
        pk = parent_key.get(k)
        if repo_of[k][0] is None and not repo_of[k][1] and pk in repo_of and repo_of[pk][0]:
            repo_of[k] = (repo_of[pk][0], [], "parent card " + pk)
    for it in live_items:
        keys = item_keys(it, idf)
        cs = [by_key[k] for k in keys if k in by_key]
        if not cs:
            continue
        is_epic_item = it["kind"] in ("Issue", "PullRequest") and it["repo"] == repo_of_board and it["number"] in epic_by_num and it["id"] == epic_by_num[it["number"]]["id"]
        epic_fields = {}
        if not is_epic_item and repo_of_board and repo_of_board != "__none__":
            refs = set()
            for c in cs:
                refs |= sync.referenced_issues(c, repo_of_board)
            for n in sorted(refs):
                if n in epic_by_num:
                    epic_fields = epic_by_num[n]["fields"]
                    break
        if not epic_fields and len(cs) == 1:
            pk = parent_key.get(keys[0])
            if pk and pk in item_by_key and item_by_key[pk]["id"] != it["id"]:
                epic_fields = item_by_key[pk]["fields"]
        want = desired_fields(board, bcfg, cs, epic_fields)
        sync_owned = it["kind"] == "DraftIssue" or (it["kind"] == "Issue" and marker in (it.get("body") or ""))
        changes = {}
        for fname, v in want.items():
            cur = it["fields"].get(fname)
            if cur and (is_epic_item or not sync_owned):
                continue  # keep curated values on original issues/PRs; only fill blanks there
            if cur != v:
                changes[fname] = v
        # title style [P0] ... for sync-created items
        if it["kind"] == "DraftIssue" or (it["kind"] in ("Issue",) and marker in (it.get("body") or "")) or it.get("sync_created"):
            pass
        if changes:
            actions.append({"op": "set_fields", "item": it["id"], "label": sync.anonymize(it["title"])[:80], "changes": changes})
        # conversion of drafts
        if it["kind"] == "DraftIssue" and marker in (it.get("body") or "") and len(cs) == 1:
            c = cs[0]
            key = keys[0]
            repo, prs, reason = repo_of.get(key) or enrich.repo_candidates(c, repos.keys())
            target = None
            how = None
            if prs:
                # prefer a PR in the resolved repo, else the single linked PR repo
                cand = [p for p in prs if repo is None or p[0] == repo] or prs
                prepo, pnum = sorted(cand, key=lambda p: p[1])[-1]
                hit = next((x for x in repo_items(gh, prepo) if x["kind"] == "PullRequest" and x["number"] == pnum), None)
                if hit:
                    target, how = hit, "linked PR"
                    repo = prepo
            if target is None and repo:
                hits = enrich.find_existing(key, repo, {repo: repo_items(gh, repo)})
                if hits:
                    issues = [h for h in hits if h["kind"] == "Issue"]
                    target = (issues or hits)[0]
                    how = "existing %s names the card" % target["kind"]
            if target is not None:
                existing = on_board_content.get((target["kind"], target["repo"], target["number"]))
                tkey = (target["kind"], target["repo"], target["number"])
                prior = [x for x in board["items"] if x["kind"] == target["kind"] and x["repo"] == target["repo"] and x["number"] == target["number"]]
                prior_keys = {k for x in prior for k in item_keys(x, idf)} - {key}
                if tkey not in claimed and prior_keys:
                    claimed[tkey] = sorted(prior_keys)[0]
                if tkey in claimed:
                    notes.append({"key": key, "kept_draft": "existing %s#%s already represents %s" % (target["repo"], target["number"], claimed[tkey])})
                    actions.append({"op": "share_existing", "key": key, "other": claimed[tkey], "target": list(tkey)})
                else:
                    claimed[tkey] = key
                    actions.append({"op": "replace_with_existing", "item": it["id"], "key": key, "content_id": target["id"],
                                    "target": "%s %s#%s" % (target["kind"], target["repo"], target["number"]),
                                    "already_on_board": existing["id"] if existing else None, "how": how, "fields": want,
                                    "status": it["fields"].get("Status")})
            elif repo and repo in issues_disabled:
                notes.append({"key": key, "kept_draft": "repo %s has issues disabled" % repo})
            elif repo:
                actions.append({"op": "convert", "item": it["id"], "key": key, "repo": repo, "reason": reason,
                                "priority": enrich.derive_priority(c), "labels": sorted(set(c.get("labels") or []))})
            else:
                notes.append({"key": key, "kept_draft": reason})
    return actions, notes

def apply_enrich(gh, board, actions, idf):
    counts = {"fields_set": 0, "items_field_updated": 0, "converted": 0, "replaced_by_existing": 0, "archived_replaced_drafts": 0, "errors": []}
    for a in actions:
        try:
            if a["op"] == "set_fields":
                for fn, v in a["changes"].items():
                    set_value(gh, board, a["item"], fn, v)
                    counts["fields_set"] += 1
                counts["items_field_updated"] += 1
            elif a["op"] == "convert":
                rid = a["repo_id"]
                gh.gql("""mutation($i:ID!,$r:ID!){ convertProjectV2DraftIssueItemToIssue(input:{itemId:$i, repositoryId:$r}){ item { id } } }""",
                       {"i": a["item"], "r": rid})
                counts["converted"] += 1
            elif a["op"] == "replace_with_existing":
                if not a["already_on_board"]:
                    d = gh.gql("""mutation($p:ID!,$c:ID!){ addProjectV2ItemById(input:{projectId:$p, contentId:$c}){ item { id } } }""",
                               {"p": board["id"], "c": a["content_id"]})
                    new_item = d["addProjectV2ItemById"]["item"]["id"]
                else:
                    new_item = a["already_on_board"]
                sync.set_field(gh, board, new_item, idf, a["key"])
                if a.get("status") and "Status" in board["fields"]:
                    set_value(gh, board, new_item, "Status", a["status"])
                for fn, v in a["fields"].items():
                    if fn in board["fields"]:
                        set_value(gh, board, new_item, fn, v)
                gh.gql("""mutation($p:ID!,$i:ID!){ archiveProjectV2Item(input:{projectId:$p,itemId:$i}){ item { id } } }""", {"p": board["id"], "i": a["item"]})
                counts["replaced_by_existing"] += 1
                counts["archived_replaced_drafts"] += 1
        except Exception as e:
            counts["errors"].append({"op": a["op"], "key": a.get("key"), "error": sync.anonymize(str(e))[:200]})
    return counts

AREA_BY_WORKSTREAM = {
    # board #2 curated epic issues: Workstream value -> area: label used on the same issue
    "regulated security": "area:security",
    "ai safety and data protection": "area:ai-safety",
    "identity and consent": "area:identity-consent",
    "api platform": "area:api-platform",
    "resilience": "area:resilience",
    "observability and evidence": "area:observability",
    "agent runtime and finops": "area:agent-runtime",
    "opf domains and acl": "area:opf-domain",
    "delivery governance": "area:delivery-governance",
    "quality engineering": "area:quality",
}


def _repo_meta(gh, repo, cache):
    if repo not in cache:
        d = gh.gql('query($r:String!){ repository(owner:"COPUR", name:$r){ labels(first:100){ nodes { id name } } milestones(first:50, states:[OPEN,CLOSED]){ nodes { id title } } } }',
                   {"r": repo})["repository"]
        cache[repo] = {"labels": {l["name"]: l["id"] for l in d["labels"]["nodes"]} if d else {},
                       "milestones": {m["title"]: m["id"] for m in d["milestones"]["nodes"]} if d else {}}
    return cache[repo]


def plan_issue_meta(gh, cfg, board, cards_by_key, idf, parent_key=None):
    """Labels (type:/priority:/area:) and milestone for issues the sync created.

    Only labels and milestones that already exist in the issue's repository are used, so no
    taxonomy is invented. Area labels follow the mapping seen on the curated board #2 issues.
    Milestone: named in the card text, else the milestone of the parent card's issue in the same repo.
    Titles are not changed.
    """
    marker = cfg["sync_marker"]
    parent_key = parent_key or {}
    acts = []
    live = [i for i in board["items"] if not i["archived"]]
    targets = [i for i in live if i["kind"] == "Issue" and marker in (i.get("body") or "")]
    if not targets:
        return acts
    issue_by_key = {}
    for i in live:
        if i["kind"] == "Issue":
            for k in item_keys(i, idf):
                issue_by_key.setdefault((k, i["repo"]), i)
    cache, issue_cache = {}, {}

    def issue_info(repo, number):
        if (repo, number) not in issue_cache:
            d = gh.gql('query($r:String!,$n:Int!){ repository(owner:"COPUR", name:$r){ issue(number:$n){ id title labels(first:30){ nodes { name } } milestone { title } } } }',
                       {"r": repo, "n": number})["repository"]
            issue_cache[(repo, number)] = d["issue"] if d else None
        return issue_cache[(repo, number)]

    for it in targets:
        repo = it["repo"]
        rm = _repo_meta(gh, repo, cache)
        labels = rm["labels"]
        keys = item_keys(it, idf)
        card = cards_by_key.get(keys[0]) if len(keys) == 1 else None
        pr = it["fields"].get("Priority") or ""
        m = re.match(r"(P[0-3])", pr)
        p = m.group(1) if m else None
        want_labels = []
        if p and ("priority:" + p) in labels:
            want_labels.append("priority:" + p)
        ws = (it["fields"].get("Workstream") or "").strip().lower()
        area = AREA_BY_WORKSTREAM.get(ws)
        if not area and ws:
            for l in labels:
                if l.startswith("area:") and l[5:].replace("-", " ").lower() == ws:
                    area = l
        if area and area in labels:
            want_labels.append(area)
        if card and enrich.is_epic_card(card) and "type:epic" in labels:
            want_labels.append("type:epic")
        ms_title = None
        if rm["milestones"]:
            text = enrich._txt(card) if card else ""
            named = [t for t in rm["milestones"] if t and t.lower() in text.lower()]
            if len(named) == 1:
                ms_title = named[0]
            elif card and len(keys) == 1:
                pk = parent_key.get(keys[0])
                pit = issue_by_key.get((pk, repo)) if pk else None
                if pit:
                    pinfo = issue_info(repo, pit["number"])
                    if pinfo and pinfo.get("milestone"):
                        ms_title = pinfo["milestone"]["title"]
        cur = issue_info(repo, it["number"])
        if not cur:
            continue
        have = {x["name"] for x in cur["labels"]["nodes"]}
        add = [l for l in dict.fromkeys(want_labels) if l not in have]
        set_ms = ms_title if ms_title and not cur.get("milestone") else None
        if add or set_ms:
            acts.append({"op": "issue_meta", "key": keys[0] if keys else None, "repo": repo, "number": it["number"],
                         "issue_id": cur["id"], "add_labels": add, "label_ids": [labels[l] for l in add],
                         "milestone": set_ms, "milestone_id": rm["milestones"].get(set_ms) if set_ms else None, "title": None})
    return acts


def apply_issue_meta(gh, acts):
    done = {"labels_added": 0, "milestones_set": 0, "titles_prefixed": 0, "errors": []}
    for a in acts:
        try:
            if a.get("label_ids"):
                gh.gql("mutation($l:ID!,$ids:[ID!]!){ addLabelsToLabelable(input:{labelableId:$l, labelIds:$ids}){ clientMutationId } }",
                       {"l": a["issue_id"], "ids": a["label_ids"]})
                done["labels_added"] += len(a["label_ids"])
            if a.get("milestone_id"):
                gh.gql("mutation($i:ID!,$m:ID!){ updateIssue(input:{id:$i, milestoneId:$m}){ issue { id } } }",
                       {"i": a["issue_id"], "m": a["milestone_id"]})
                done["milestones_set"] += 1
        except Exception as e:
            done["errors"].append({"op": "issue_meta", "key": a.get("key"), "error": sync.anonymize(str(e))[:200]})
    return done


def parent_keys_of(bcfg, cards):
    slug = bcfg["kaneo_project"]
    key_by_id = {c["id"]: sync.card_key(slug, c) for c in cards}
    out = {}
    for c in cards:
        k = sync.card_key(slug, c)
        m = re.search(r"\*\*Parent:\*\*\s*(" + re.escape(slug) + r"-\d+)", c.get("description") or "")
        if m:
            out[k] = m.group(1)
        for pid_ in c.get("parent_ids") or []:
            if pid_ in key_by_id:
                out.setdefault(k, key_by_id[pid_])
    return out


def run(apply=False, report_path=None):
    cfg = sync.load_config()
    gh = sync.GitHub(sync.read_env_value(cfg["github_env_file"], "GITHUB_PROJECTS_TOKEN"))
    repos = list_repos(gh)
    issues_disabled.clear()
    cur = None
    while True:
        d = gh.gql('query($c:String){ viewer { repositories(first:100, after:$c, ownerAffiliations:[OWNER]) { pageInfo{hasNextPage endCursor} nodes { name hasIssuesEnabled } } } }', {"c": cur})["viewer"]["repositories"]
        issues_disabled.update(r["name"] for r in d["nodes"] if not r["hasIssuesEnabled"])
        if not d["pageInfo"]["hasNextPage"]:
            break
        cur = d["pageInfo"]["endCursor"]
    issues_disabled.update(cfg.get("no_convert_repos", []))
    idf = cfg["kaneo_id_field"]
    report = {"mode": "apply" if apply else "dry-run", "generated": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "boards": []}
    for bcfg in sync.expand_board_passes(cfg):
        target = sync.target_board_number(cfg, bcfg)
        board = sync.fetch_board(gh, target)
        if board.get("closed"):
            report["boards"].append({"board": "#%d %s" % (board["number"], board["title"]),
                                     "kaneo_project": "%s/%s" % (bcfg["kaneo_workspace"], bcfg["kaneo_project"]),
                                     "skipped": "closed board"})
            sync.log.info("#%d %s skipped: closed board", board["number"], board["title"])
            continue
        created = []
        board = ensure_fields(gh, board, apply, created)
        cards = sync.select_tasks(bcfg, db_cards(bcfg["kaneo_project_id"]))
        actions, notes = plan_enrich(gh, cfg, bcfg, board, cards, repos)
        for a in actions:
            if a["op"] == "convert":
                a["repo_id"] = repos[a["repo"]]
        live = [i for i in board["items"] if not i["archived"]]
        summary = {"board": "#%d %s" % (board["number"], sync.anonymize(board["title"])),
                   "kaneo_project": "%s/%s" % (bcfg["kaneo_workspace"], bcfg["kaneo_project"]),
                   "items": len(live), "fields_created": created,
                   "planned": {"field_updates": sum(a["op"] == "set_fields" for a in actions),
                               "convert_to_issue": sum(a["op"] == "convert" for a in actions),
                               "replace_with_existing": sum(a["op"] == "replace_with_existing" for a in actions)},
                   "kept_drafts": notes, "actions": actions}
        if apply:
            summary["applied"] = apply_enrich(gh, board, actions, idf)
            board = sync.fetch_board(gh, target)
        meta = plan_issue_meta(gh, cfg, board, {sync.card_key(bcfg["kaneo_project"], c): c for c in cards}, idf, parent_keys_of(bcfg, cards))
        summary["issue_meta"] = meta
        summary["planned"]["issue_labels_or_titles"] = len(meta)
        if apply and meta:
            summary["applied"]["issue_meta"] = apply_issue_meta(gh, meta)
            board = sync.fetch_board(gh, target)
            live = [i for i in board["items"] if not i["archived"]]
        # fill rates
        fill = {}
        for fname in ["Status", idf] + TRACKED:
            if fname in board["fields"]:
                fill[fname] = "%d/%d" % (sum(1 for i in live if i["fields"].get(fname)), len(live))
        summary["fill"] = fill
        summary["item_types"] = {}
        for i in live:
            summary["item_types"][i["kind"]] = summary["item_types"].get(i["kind"], 0) + 1
        summary["items_after"] = len(live)
        report["boards"].append(summary)
        sync.log.info("%s fields=%s convert=%d replace=%d kept_drafts=%d", summary["board"], summary["planned"]["field_updates"],
                      summary["planned"]["convert_to_issue"], summary["planned"]["replace_with_existing"], len(notes))
    txt = sync.anonymize(json.dumps(report, indent=1, ensure_ascii=False))
    if report_path:
        with open(report_path, "w") as f:
            f.write(txt)
    return json.loads(txt)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--report")
    a = ap.parse_args()
    sync.setup_logging()
    rp = a.report or os.path.join(sync.REPORT_DIR, "enrich-%s-%s.json" % ("apply" if a.apply else "dry-run", datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
    try:
        run(a.apply, rp)
    except Exception as e:
        sync.log.error("enrichment failed: %s", e)
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())

