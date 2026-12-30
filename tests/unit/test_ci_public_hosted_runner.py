import pathlib
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FREE_PUBLIC_RUNNER = '''${{ github.event.repository.visibility == 'public' && 'ubuntu-24.04' || fromJSON('["self-hosted", "copur-free", "linux", "arm64"]') }}'''

def test_public_repository_ci_uses_free_hosted_linux_and_private_stays_self_hosted():
    doc = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert set(doc["jobs"]) == {"docs-and-hygiene", "shift-left-security"}
    for job in doc["jobs"].values():
        assert job["runs-on"] == FREE_PUBLIC_RUNNER
    docs = doc["jobs"]["docs-and-hygiene"]["steps"]
    assert any("--cov-fail-under=85" in str(step.get("run", "")) for step in docs)
    security = doc["jobs"]["shift-left-security"]["steps"]
    installs = [s for s in security if s.get("name") == "Install checksum-verified security scanners"]
    assert len(installs) == 1
    install = installs[0]
    assert install["if"] == "runner.environment == 'github-hosted'"
    assert "sha256sum -c" in install["run"]
    for tool in ("gitleaks", "trivy", "osv-scanner"):
        assert tool in install["run"]
    assert any(s.get("run") == "bash bin/ci-security.sh" for s in security)


def test_hosted_test_job_provides_security_tools_and_runtime_executable():
    doc = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    docs = doc["jobs"]["docs-and-hygiene"]["steps"]
    security = doc["jobs"]["shift-left-security"]["steps"]
    expected = next(s for s in security if s.get("name") == "Install checksum-verified security scanners")
    tools = [s for s in docs if s.get("name") == expected["name"]]
    assert tools == [expected]
    provision = [s for s in docs if s.get("name") == "Provide runtime Python for systemd verification"]
    assert len(provision) == 1
    assert provision[0]["if"] == "runner.environment == 'github-hosted'"
    assert "/opt/agent-host/chief-orch-runtime/.venv/bin/python" in provision[0]["run"]
    first_test = next(i for i, s in enumerate(docs) if "pytest" in str(s.get("run", "")))
    assert docs.index(tools[0]) < first_test
    assert docs.index(provision[0]) < first_test
