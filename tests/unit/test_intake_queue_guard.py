"""Guard (like the steward's): intake code never names or uses a chief-*, security-cve, release or janitor queue, and the
worker refuses them. The only chief- string allowed is the RECORDED hand-off target (dry-run record, never a start)."""
import pathlib, re, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import worker as IW

SRC = F.ROOT / "src/orchestrator/intake"


def test_no_intake_module_starts_or_polls_a_forbidden_queue():
    bad = []
    for p in SRC.rglob("*.py"):
        for i, line in enumerate(p.read_text().splitlines(), 1):
            if re.search(r"task_queue\s*=\s*[\"'](chief-|security-cve|release|janitor)", line):
                bad.append(f"{p.name}:{i}")
            if re.search(r"[\"'](security-cve|janitor)[\"']", line):
                bad.append(f"{p.name}:{i}")
    assert not bad, bad


def test_chief_queue_appears_only_as_a_recorded_handoff_target():
    hits = [(p.name, l.strip()) for p in SRC.rglob("*.py") for l in p.read_text().splitlines()
            if re.search(r"[\"']chief-(?!orchestrator)|chief-\{", l)]
    assert hits and all(name == "activities.py" and l.startswith('"target_queue": f"chief-') for name, l in hits), hits


@pytest.mark.parametrize("q", ["chief-den", "security-cve", "release", "janitor"])
def test_worker_refuses_forbidden_queues(tmp_path, q):
    c = F.make_cfg(tmp_path)
    with pytest.raises(F.C.ConfigError):
        IW.build_worker(object(), c, queue=q)
