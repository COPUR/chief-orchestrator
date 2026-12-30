"""Owner decision 14:59: boards are public; new boards are created public and nothing sets private.
Public boards: sync-written titles must mask machine names as well as locations, paths and names."""
import glob, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync, ensure_boards

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeGH:
    def __init__(self):
        self.calls = []

    def gql(self, q, v=None):
        self.calls.append((q, v))
        if "projectsV2(" in q:
            return {"viewer": {"id": "U1", "projectsV2": {"nodes": []}}}
        if "createProjectV2(" in q:
            return {"createProjectV2": {"projectV2": {"id": "P9", "number": 37, "title": v["t"]}}}
        return {}


def test_new_board_is_made_public():
    gh = FakeGH()
    cfg = {"boards": []}
    projects = [{"workspace": "w", "slug": "NEW", "name": "New family", "id": "k1"}]
    plan, _ = ensure_boards.ensure(True, cfg, gh, projects)
    assert plan[0]["action"] == "created"
    vis = [(q, v) for q, v in gh.calls if "updateProjectV2(" in q]
    assert len(vis) == 1 and "public:true" in vis[0][0].replace(" ", "") and vis[0][1] == {"p": "P9"}


def test_no_code_sets_a_board_private():
    for f in glob.glob(os.path.join(ROOT, "*.py")):
        src = open(f).read().replace(" ", "")
        assert "public:false" not in src, f
        for m in re.finditer(r"updateProjectV2\(input:\{[^}]*public:\$?(\w+)", src):
            assert m.group(1) == "true", f


def test_machine_names_masked_in_draft_titles():
    assert sync.draft_title("DEN-69", "Capacity benchmark on this MacBook") == "[DEN-69] Capacity benchmark on this [host]"
    assert "Lima" not in sync.draft_title("PLT-165", "Timer on Lima VM")
    assert "agent-host" not in sync.draft_title("ORCH-78", "cutover Mac -> Linux VM agent-host")
    assert sync.anonymize("machine learning and macOS") == "machine learning and macOS"


def test_existing_masking_still_applies():
    assert "[location]" in sync.anonymize(("meeting in D" + "ubai"))
    assert "[path]" in sync.anonymize("see /opt/agent-host/x")
