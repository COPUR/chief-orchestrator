#!/usr/bin/env python3
"""Ensure one GitHub Projects v2 board per Kaneo project (owner decision 12:34).

Idempotent: a board is reused when a board with the same title already exists or
when the sync config already maps the Kaneo project. Never deletes or closes boards.
Default is dry-run; --apply creates missing boards and rewrites the sync config.
"""
import argparse, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sync

WS_LABEL = {
    "agentive-ea": "Agentive EA",
    "copur-portfolio-ea": "Portfolio and EA Observability",
    "colab-ml-training": "Colab ML Training",
    "daily-news-intelligence": "Daily News Intelligence",
    "ev-pnc": "EV PnC setup leftover 1",
    "ev-pnc-767fbe1375b4": "EV PnC setup leftover 2",
    "ev-pnc-tribe": "EV PnC Tribe",
    "fintechbankx-banking": "FinTechBankX Banking",
}

def board_title(p, projects):
    dup = sum(1 for q in projects if q["slug"] == p["slug"]) > 1
    name = sync.anonymize(p["name"]).replace("[owner-name]", "").strip() or p["slug"]
    t = "%s %s" % (p["slug"], name)
    if dup:
        t += " (%s)" % sync.anonymize(WS_LABEL.get(p["workspace"], p["workspace"]))
    return sync.anonymize(t + " Delivery")

def list_boards(gh):
    d = gh.gql("{ viewer { id projectsV2(first:100) { nodes { id number title closed public } } } }")
    return d["viewer"]["id"], d["viewer"]["projectsV2"]["nodes"]

def make_public(gh, project_id):
    """Owner decision 14:59: every board is public. Only ever sets public=true; never private."""
    gh.gql("""mutation($p:ID!){ updateProjectV2(input:{projectId:$p, public:true}){ projectV2 { id public } } }""",
           {"p": project_id})

def ensure(apply, cfg, gh, projects):
    owner_id, boards = list_boards(gh)
    by_title = {b["title"]: b for b in boards if not b["closed"]}
    mapped = {(b["kaneo_workspace"], b["kaneo_project"]): b for b in cfg["boards"]}
    plan, new_cfg = [], list(cfg["boards"])
    for p in sorted(projects, key=lambda p: (p["workspace"], p["slug"])):
        k = (p["workspace"], p["slug"])
        if k in mapped:
            plan.append({"kaneo": "%s/%s" % k, "action": "already-mapped", "board": mapped[k]["project_number"]})
            continue
        title = board_title(p, projects)
        if title in by_title:
            num, action = by_title[title]["number"], "reuse-existing"
        elif apply:
            d = gh.gql("""mutation($o:ID!,$t:String!){ createProjectV2(input:{ownerId:$o,title:$t}){ projectV2 { id number title } } }""",
                       {"o": owner_id, "t": title})
            make_public(gh, d["createProjectV2"]["projectV2"]["id"])  # new boards are public
            num, action = d["createProjectV2"]["projectV2"]["number"], "created"
            by_title[title] = {"number": num, "title": title}
        else:
            num, action = None, "would-create"
        plan.append({"kaneo": "%s/%s" % k, "action": action, "board": num, "title": title})
        if num is not None:
            new_cfg.append({"project_number": num, "board_title": title, "kaneo_workspace": p["workspace"],
                            "kaneo_project": p["slug"], "kaneo_project_id": p["id"], "issue_repo": "__none__"})
    return plan, new_cfg

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    sync.setup_logging()
    cfg = sync.load_config()
    gh = sync.GitHub(sync.read_env_value(cfg["github_env_file"], "GITHUB_PROJECTS_TOKEN"))
    projects = sync.kaneo_db_projects()
    plan, new_cfg = ensure(a.apply, cfg, gh, projects)
    if a.apply:
        cfg["boards"] = sorted(new_cfg, key=lambda b: b["project_number"])
        tmp = sync.CONFIG + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, sync.CONFIG)
    out = sync.anonymize(json.dumps({"mode": "apply" if a.apply else "dry-run", "plan": plan}, indent=1, ensure_ascii=False))
    with open(os.path.join(sync.REPORT_DIR, "boards-%s.json" % ("apply" if a.apply else "dry-run")), "w") as f:
        f.write(out)
    for x in json.loads(out)["plan"]:
        sync.log.info("%s %s board=%s %s", x["kaneo"], x["action"], x["board"], x.get("title", ""))
    return 0

if __name__ == "__main__":
    sys.exit(main())

