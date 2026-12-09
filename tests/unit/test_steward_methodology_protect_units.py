"""Hard protect-list (Ali, 9 Dec 12:08): "our working methodology and recipes stay; never delete them".
Methodology = everything under ~/brain; skills/workflows/rules/knowledge folders; GEMINI.md, AGENTS.md, taste/voice/evals;
ratchet + eval cases and graders; Gherkin journeys; orders and briefs; prompt templates; docs/ and ADRs; conversation history.
The list is mandatory in the single loader (re-added even if the YAML is edited). Third-party vendored content inside
node_modules / site-packages is not "ours" and does not block a regenerable dependency output."""
import os, pathlib, subprocess
import pytest
import jfx
from orchestrator import config as C
from orchestrator.steward import core as K, platform as PF


@pytest.fixture(params=["darwin", "linux"], scope="module")
def w(tmp_path_factory, request):
    root = tmp_path_factory.mktemp(request.param)
    c = jfx.make_cfg(root, request.param)
    d = jfx.FakeDocker(); fx = jfx.populate(root, c, d)
    fx["agents"] = jfx.populate_agents(root, c)
    ctx = K.Context(c, platform=PF.from_config(c), docker=d, guard=lambda: {"ok": True})
    return type("W", (), {"c": c, "ctx": ctx, "fx": fx["agents"], "root": root, "v": c["lifecycle"]["vars"]})


def chk(w, module, kind, p):
    return K.Guard(w.c["lifecycle"], w.ctx).check(K.Item(module, kind, str(p), 1, "x"))


PROTECTED_REL = [
    "brain", "brain/taste.md", "brain/skills/x", "brain/evals/s/cases",
    ".gemini/antigravity/knowledge", ".gemini/antigravity/skills", ".gemini/skills", ".gemini/GEMINI.md",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/docs",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/.agent/workflows",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/.agent/rules",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/AGENTS.md",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/tests/features/a.feature",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/orders",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/briefs",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/prompts",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/evals",
    ".gemini/antigravity/brain/conv-big/scratch/clone-pushed/docs/adr",
    ".gemini/antigravity/conversations",
]


def test_loader_has_mandatory_methodology_protect_list_and_readds_it_when_yaml_drops_it(w):
    sf = w.c["lifecycle"]["safety"]
    assert sf.get("protect_methodology_names"), "protect list missing"
    names = set(sf["protect_methodology_names"])
    assert {"skills", "workflows", "rules", "knowledge", "evals", "briefs", "orders", "prompts", "docs", "adr"} <= names
    assert set(sf["protect_methodology_files"]) >= {"GEMINI.md", "AGENTS.md", "taste.md", "voice.md"}
    assert "*.feature" in sf["protect_methodology_files"]
    assert C.MANDATORY_PROTECT_NAMES and C.MANDATORY_PROTECT_FILES


@pytest.mark.parametrize("rel", PROTECTED_REL)
def test_guard_refuses_every_methodology_path_for_output_modules(w, rel):
    p = pathlib.Path(w.v["home"], rel)
    p.mkdir(parents=True, exist_ok=True) if not p.suffix else jfx.put(p, "m")
    for module in ("agent_scratch_outputs", "tool_caches", "node", "python"):
        ok, why = chk(w, module, "path", p)
        assert not ok, (module, rel, why)
        if rel not in ("brain", ".gemini/antigravity/conversations"):      # these are refused even earlier, by the hard denylist
            assert "methodology" in why, (module, rel, why)


def test_guard_refuses_output_dir_that_contains_our_methodology_outside_dependencies(w):
    out = w.fx["pushed"] / "node_modules"
    jfx.put(out / "somepkg" / "lib.js", "x")
    ok, _ = chk(w, "agent_scratch_outputs", "path", out)
    assert ok                                                   # plain dependency output: fine
    jfx.put(out / "skills" / "SKILL.md", "our skill")           # a skills folder at the top of the output dir is ours-looking: refuse
    ok, why = chk(w, "agent_scratch_outputs", "path", out)
    assert not ok and "methodology" in why


def test_vendored_dependency_content_named_skills_does_not_block_a_dependency_output(w):
    out = w.fx["pushed"] / ".venv"
    jfx.put(out / "lib/python3.13/site-packages/fastapi/.agents/skills/x.md", "vendored")
    ok, why = chk(w, "agent_scratch_outputs", "path", out)
    assert ok, why


def test_clone_with_methodology_file_not_on_any_remote_is_refused_until_backed_up(w, tmp_path):
    clone = jfx.scratch_clone(tmp_path, w.fx["scratch"] / "clone-iso")     # own clone: other tests add files to the shared fixture
    g = K.Guard(w.c["lifecycle"], w.ctx)
    mk = lambda: K.Item("agent_scratch_clones", "clone", str(clone), 1, "x")
    assert g.check(mk())[0] is True
    with open(clone / ".git" / "info" / "exclude", "a") as f:
        f.write("docs/recipe.md\n")
    jfx.put(clone / "docs" / "recipe.md", "our recipe, git-ignored so git status stays clean")
    ok, why = g.check(mk())
    assert not ok and "methodology" in why and "not on any remote" in why
    # committed AND pushed methodology is on the remote: fine
    (clone / ".git" / "info" / "exclude").write_text("")
    jfx.git(clone, "add", "-A"); jfx.git(clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "recipe")
    jfx.git(clone, "push", "-q", "origin", "HEAD")
    ok, why = g.check(mk())
    assert ok, why
