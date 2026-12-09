"""Deployment shape of the intake services (platform-services pattern): opt-in profile, hardened, loopback-only publish,
secrets only from the host environment (never values in the repo), no launchd; the env template carries no values."""
import pathlib, re, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import yaml
import intakefx as F
from orchestrator import config as C
from orchestrator.intake import vault as V

D = yaml.safe_load((F.ROOT / "deploy/intake/compose.yaml").read_text())


def test_services_are_hardened_and_opt_in():
    assert set(D["services"]) == {"intake-worker", "intake-http"}
    for name, s in D["services"].items():
        assert s["user"] == "10001:10001" and s["cap_drop"] == ["ALL"] and s["security_opt"] == ["no-new-privileges:true"], name
        assert s["profiles"] == ["intake"] and s["networks"] == ["kaneo"] and "privileged" not in s
        assert s["command"][:3] == ["python", "-m", "orchestrator.intake.service"]
        assert s["environment"]["CHIEF_INTAKE_QUEUE"].startswith("${CHIEF_INTAKE_QUEUE:-intake}")
    assert D["networks"]["kaneo"] == {"external": True, "name": "agent-squads_default"}


def test_only_loopback_publish_and_container_bind_flag():
    http = D["services"]["intake-http"]
    assert http["ports"] == ["127.0.0.1:8770:8770"] and http["environment"]["CHIEF_INTAKE_IN_CONTAINER"] == "1"
    assert "ports" not in D["services"]["intake-worker"]


def test_secrets_come_from_environment_and_match_config_names():
    c = C.load(env={})
    s = c["intake"]["sources"]
    names = {s["jira"]["email_secret"], s["jira"]["token_secret"], s["jira"]["webhook_secret"], s["figma"]["token_secret"],
             s["figma"]["webhook_passcode_secret"], c["intake"]["mcp"]["token_registry_secret"]}
    assert set(D["secrets"]) == names
    for n, v in D["secrets"].items():
        assert v == {"environment": V.env_name(c["intake"]["secrets"]["env_prefix"], n)}


def test_env_template_has_no_values_and_is_tracked_name():
    lines = [l for l in (F.ROOT / "config/intake.env.example").read_text().splitlines() if l and not l.startswith("#")]
    assert lines and all(re.fullmatch(r"[A-Z0-9_]+=", l) for l in lines)
    assert not re.search(r"(^|/)\.env(\..*)?$", "config/intake.env.example")


def test_no_launchd_anywhere_in_intake():
    for p in list((F.ROOT / "src/orchestrator/intake").rglob("*.py")) + list((F.ROOT / "deploy/intake").iterdir()):
        assert "launchctl" not in p.read_text() and ".plist" not in p.read_text(), p


def test_dockerfile_non_root_pinned_no_secrets():
    t = (F.ROOT / "deploy/intake/Dockerfile").read_text()
    assert re.search(r"^FROM python:3\.13-slim@sha256:[0-9a-f]{64}$", t, re.M) and "USER chief" in t
    assert not re.search(r"(?i)(token|password|secret)\s*=", t)
