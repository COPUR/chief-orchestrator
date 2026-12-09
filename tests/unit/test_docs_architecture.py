"""Docs check (TDD): the architecture docs may not name a module, queue, workflow, activity or external component that is not
in docs/architecture/inventory.yaml, and every inventory entry must be backed by real code or config (on main, or on the
feature branch it declares, recorded in branch-files.lock). Every Mermaid block must parse with the real Mermaid parser."""
from __future__ import annotations
import importlib.util, json, pathlib, re, subprocess
import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
ARCH = ROOT / "docs/architecture"
DOCS = sorted(ARCH.glob("*.md")) + sorted((ARCH / "adr").glob("*.md")) + [ROOT / "README.md"]
REQUIRED = ["README.md", "01-system-context.md", "02-containers-components.md", "03-sequences.md", "04-flow-activity.md",
            "05-deployment.md", "06-security.md", "adr/README.md"]
FENCE = re.compile(r"^```mermaid\s*\n(.*?)^```", re.S | re.M)
SNAKE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
PY_FILE = re.compile(r"\b([a-z][a-z0-9_]*)\.py\b")
QUEUE = re.compile(r"\b(chief-<slug>|chief-acceptance-<pid>|chief-measure-<pid>|chief-den-canary|chief-[a-z]+(?![\w<.-])|security-cve|janitor)(?![\w-])")
WORKFLOW = re.compile(r"\b[A-Z][A-Za-z]+(?:Workflow|Program|Watch|Run|Lane)\b|\bBuildPackage\b")


def inventory() -> dict:
    return yaml.safe_load((ARCH / "inventory.yaml").read_text())


def norm(text: str) -> str:
    """Mermaid entity codes (#lt; #gt; and HTML &lt; &gt;) back to the characters the queue names use."""
    return text.replace("#lt;", "<").replace("#gt;", ">").replace("&lt;", "<").replace("&gt;", ">")


def blocks(path: pathlib.Path) -> list:
    return [norm(b) for b in FENCE.findall(path.read_text())]


def all_blocks() -> list:
    return [b for p in DOCS if p.exists() for b in blocks(p)]


def _snapshot():
    spec = importlib.util.spec_from_file_location("docs_snapshot", ROOT / "tools/docs_snapshot.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_required_documents_exist():
    missing = [f for f in REQUIRED if not (ARCH / f).exists()]
    assert not missing, f"missing architecture documents: {missing}"
    assert (ARCH / "inventory.yaml").exists()


def test_every_required_view_has_a_diagram():
    for f in ("01-system-context.md", "02-containers-components.md", "03-sequences.md", "04-flow-activity.md", "05-deployment.md"):
        assert blocks(ARCH / f), f"{f} has no Mermaid diagram"
    assert len(blocks(ARCH / "03-sequences.md")) >= 5, "need card->merge, CVE rescan, release, steward lifecycle, acceptance isolation"


def test_every_mermaid_block_parses_with_the_real_parser():
    files = [str(p) for p in DOCS if p.exists() and blocks(p)]
    assert files
    tool = ROOT / "tools/mermaid-check"
    if not (tool / "node_modules").exists():
        subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=tool, check=True, capture_output=True, timeout=600)
    r = subprocess.run(["node", "check.mjs", *files], cwd=tool, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr + r.stdout
    assert json.loads(r.stdout.strip().splitlines()[-1])["failed"] == 0


def test_mermaid_checker_rejects_a_broken_diagram(tmp_path):
    bad = tmp_path / "bad.md"
    bad.write_text("```mermaid\nsequenceDiagram\n A->>>>B hi\n```\n")
    tool = ROOT / "tools/mermaid-check"
    r = subprocess.run(["node", "check.mjs", str(bad)], cwd=tool, capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "bad.md" in r.stderr


def test_main_modules_exist_in_the_tree():
    for name, m in inventory()["modules"].items():
        if m["status"] == "main":
            assert (ROOT / m["file"]).exists(), f"{name}: {m['file']} is not on main"


def test_branch_modules_are_recorded_in_the_lock_with_their_symbols():
    inv, lock = inventory(), json.loads((ARCH / "branch-files.lock").read_text())
    for name, m in inv["modules"].items():
        if m["status"] == "branch":
            rec = lock.get(m["branch"], {}).get("files", {})
            assert m["file"] in rec and rec[m["file"]] is not None, f"{name}: {m['file']} not found on {m['branch']} at lock time"


def test_branch_lock_matches_the_recorded_commits_when_they_are_available():
    snap = _snapshot()
    lock = json.loads((ARCH / "branch-files.lock").read_text())
    for branch, rec in lock.items():
        if snap.git("cat-file", "-e", rec["commit"]).returncode != 0:
            continue                      # commit not in this clone: the lock itself is the evidence
        for f, syms in rec["files"].items():
            assert snap.symbols_at(rec["commit"], f) == syms, f"{branch}:{f} drifted from the lock"


def _symbols_of(entry_module: str, inv: dict):
    m = inv["modules"][entry_module]
    if m["status"] == "main":
        import ast
        tree = ast.parse((ROOT / m["file"]).read_text())
        return {n.name for n in tree.body if hasattr(n, "name")}
    lock = json.loads((ARCH / "branch-files.lock").read_text())
    return set(lock[m["branch"]]["files"][m["file"]])


def test_declared_workflows_and_activities_exist_in_their_module():
    inv = inventory()
    for kind in ("workflows", "activities"):
        for name, spec in inv[kind].items():
            assert spec["module"] in inv["modules"], f"{kind}.{name}: unknown module {spec['module']}"
            assert name in _symbols_of(spec["module"], inv), f"{kind}.{name} is not defined in {spec['module']}"


def test_declared_queues_are_backed_by_config_or_code():
    for q, spec in inventory()["queues"].items():
        if spec["status"] == "main":
            text = (ROOT / spec["file"]).read_text()
            assert spec["needle"] in text, f"queue {q}: {spec['needle']!r} not found in {spec['file']}"
        else:
            assert spec["branch"], f"queue {q}: branch status needs a branch"
            snap = _snapshot()
            commit = snap.resolve(spec["branch"]) or json.loads((ARCH / "branch-files.lock").read_text()).get(spec["branch"], {}).get("commit")
            assert commit, f"queue {q}: branch {spec['branch']} unknown"
            show = snap.git("show", f"{commit}:{spec['file']}")
            if show.returncode == 0:      # branch available in this clone: verify the needle too
                assert spec["needle"] in show.stdout, f"queue {q}: {spec['needle']!r} not in {spec['branch']}:{spec['file']}"


def test_external_components_say_where_they_live_and_are_not_in_this_repo():
    for name, spec in inventory()["external"].items():
        assert spec["where"] and spec["status"] == "external", name
        assert not (ROOT / spec["where"]).exists(), f"{name} is inside the repo: it is not external"


def test_diagrams_name_only_inventoried_things():
    inv = inventory()
    mods = {n.split("/")[-1] for n in inv["modules"]}
    known_snake = set(inv["activities"]) | set(inv["external"]) | mods | set(inv["terms"])
    known_wf = set(inv["workflows"])
    known_q = set(inv["queues"])
    problems = []
    for b in all_blocks():
        problems += [f"module {m}.py" for m in PY_FILE.findall(b) if m not in mods]
        problems += [f"queue {q}" for q in QUEUE.findall(b) if q not in known_q]
        problems += [f"workflow {w}" for w in WORKFLOW.findall(b) if w not in known_wf]
        problems += [f"identifier {s}" for s in SNAKE.findall(b) if s not in known_snake]
    assert not problems, "diagrams name things that are not in inventory.yaml: " + ", ".join(sorted(set(problems)))


def test_inventory_has_no_orphans_every_entry_is_drawn_somewhere():
    inv = inventory()
    text = "\n".join(b for b in all_blocks())
    undrawn = [w for w in inv["workflows"] if w not in text]
    undrawn += [q for q in inv["queues"] if q not in text]
    undrawn += [e for e in inv["external"] if e not in text]
    assert not undrawn, f"inventory entries that no diagram shows: {undrawn}"


def test_every_branch_only_component_is_labelled_as_such_in_the_text():
    inv = inventory()
    text = "\n".join(p.read_text() for p in ARCH.glob("*.md"))
    for name, m in inv["modules"].items():
        if m["status"] == "branch":
            assert m["branch"] in text, f"{name} lives on {m['branch']} but no document says so"


def test_every_term_is_real_on_main_or_declared_external():
    """`terms` are snake_case words the diagrams may use that are neither modules nor activities: state names, DB objects."""
    text = "\n".join(p.read_text() for d in ("src", "config", "bin", "policy") for p in (ROOT / d).rglob("*") if p.is_file() and p.suffix in {".py", ".yaml", ".yml", ".sh", ""})
    text += (ROOT / "compose.yml").read_text()
    for term, where in inventory()["terms"].items():
        if where == "main":
            assert term in text, f"term {term!r} is declared as on main but not found in the code or config"
        else:
            assert where.startswith(("external:", "branch:")), f"term {term!r}: say 'main', 'external: ...' or 'branch: ...'"


def test_mermaid_checker_rejects_a_broken_flowchart(tmp_path):
    bad = tmp_path / "badflow.md"
    bad.write_text("```mermaid\nflowchart TD\n  a --> \n```\n")
    r = subprocess.run(["node", "check.mjs", str(bad)], cwd=ROOT / "tools/mermaid-check", capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "badflow.md" in r.stderr
