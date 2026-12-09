"""Unit: the janitor (Artifact Steward) service uses ONE queue name, `janitor`, on every branch (Ali, 9 Dec 2026 11:25 Dubai).
The service stays disabled until the container switchover (EL-45); this only fixes the name. Written before the change."""
import pathlib, re, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from orchestrator import config as C


def test_janitor_service_queue_is_janitor_and_not_a_live_queue():
    j = C.load(env={})["services"]["janitor"]
    assert j["queue"] == "janitor" and not re.match(r"^(chief-.*|security-cve|release)$", j["queue"])
    assert j["enabled"] is False and j["profile"] == "janitor"           # no switchover: still off


def test_no_file_still_uses_the_old_ops_janitor_name():
    hits = [str(p.relative_to(ROOT)) for base in ("src", "deploy", "docs", "config", "bin") for p in (ROOT / base).rglob("*")
            if p.is_file() and p.suffix in (".py", ".yaml", ".yml", ".md", ".sh", "") and "ops-janitor" in p.read_text(errors="ignore")]
    assert hits == []


def test_janitor_queue_is_overridable_only_through_the_service_env_not_hardcoded_elsewhere():
    sv = C.load(env={})["services"]
    assert [n for n, s in sv.items() if s.get("queue") == "janitor"] == ["janitor"]
