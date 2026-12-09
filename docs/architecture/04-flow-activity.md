# 4. Activity flow

## 4.1 CardWorkflow (this repo, `main`, Phase 0)

```mermaid
flowchart TD
  start(["start CardWorkflow: chief, repo, card key"]) --> card["kaneo_card: read the card (read-only SQL)"]
  card --> spec["render_spec: requirements, design, tasks under var/specs"]
  spec --> disp["dispatch: orders file plus gui_lock, send disabled"]
  disp --> pr{"PR number known?"}
  pr -- no --> wait["wait for chief_report Update, stall timer 1800 s"]
  wait -- stalled --> nud["nudge (recorded)"]
  nud --> many{"3 nudges?"}
  many -- no --> wait
  many -- yes --> esc1["escalate to Engineering Lead"] --> blocked(["state blocked"])
  wait -- report --> snap
  pr -- yes --> snap["pr_snapshot: head SHA, checks, reviews"]
  snap --> ci["evaluate_ci"]
  ci --> ap["evaluate_approvals on the head SHA"]
  ap --> fan["gating: three child workflows in parallel"]
  fan --> tdd["TddGateProgram"]
  fan --> sec["SecurityProgram"]
  fan --> pol["PolicyProgram"]
  tdd --> md
  sec --> md
  pol --> md["merge_decision (dry run)"]
  md -- "all gates true and coverage 85 or more" --> done["kaneo_done: would_move"] --> fin(["state done_dry_run"])
  md -- "any gate false" --> esc2["escalate: merge blocked"] --> blocked
```

## 4.2 Sweep (schedule `den-sweep`, every 30 minutes, DEN only)

```mermaid
flowchart TD
  sch(["Schedule den-sweep"]) --> g["mac_guard"]
  g -- "not safe" --> def(["deferred"])
  g -- safe --> lst["list_open_prs (capped, read-only)"]
  lst --> sel["select PRs; report-only PRs only recorded"]
  sel --> each["one PrGateWorkflow per PR, sequential"]
  each --> rec["record_sweep: var/sweep.dryrun.jsonl"]
  rec --> fin(["done_dry_run, merged_on_github false"])
```

PRs listed under `sweep.report_only_prs` in `policy/den.yaml` (other workers are changing them) get gate results recorded
but no merge decision and no action.
