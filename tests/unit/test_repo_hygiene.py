"""Repo hygiene gates (the owner, 9 Dec 2026): .gitignore completeness, free-only self-hosted CI, authN + RBAC present, and
configuration read only through the single loader."""
from __future__ import annotations
import pathlib, re, subprocess
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "src/orchestrator"
SECRET_PATHS = [".env", ".env.local", ".env.production", "tokens.env", "chief.tokens.env", "server.pem", "id_rsa", "id_ed25519",
                "deploy.key", "cert.p12", "cert.pfx", "my-secret.txt", "aws-credentials.json", "bin/setup-den-pat.sh.bak.env"]
IGNORED_DIRS = ["var/x", ".venv", "dist/a", "build/a", "coverage/a", "htmlcov/index.html", "node_modules/x/y.js",
                "src/orchestrator/__pycache__/m.pyc", ".pytest_cache/v", ".coverage", "run.log", "w.pid", ".DS_Store",
                "tools/mermaid-check/node_modules/mermaid/x.js"]
TRACKED_OK = ["README.md", "docs/architecture/README.md", "config/orchestrator.yaml", "tools/mermaid-check/package-lock.json",
              ".github/workflows/ci.yml", "src/orchestrator/config.py"]


def ignored(path: str) -> bool:
    return subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", path]).returncode == 0


def test_gitignore_covers_secrets_keys_env_files_runtime_and_build_output():
    missing = [p for p in SECRET_PATHS + IGNORED_DIRS if not ignored(p)]
    assert not missing, f".gitignore does not cover: {missing}"


def test_gitignore_does_not_hide_the_files_the_repo_must_track():
    hidden = [p for p in TRACKED_OK if ignored(p)]
    assert not hidden, f".gitignore hides tracked files: {hidden}"


def test_no_credential_file_is_tracked():
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True).stdout.split()
    bad = [f for f in files if re.search(r"(^|/)(\.env(\..*)?|tokens\.env|.*\.(pem|key|p12|pfx)|id_(rsa|ed25519).*|setup-den-pat\.sh)$", f)]
    assert not bad, f"credential-looking files are tracked: {bad}"


def test_ci_uses_self_hosted_runners_only_and_no_paid_or_hosted_runner_labels():
    wf = sorted((ROOT / ".github/workflows").glob("*.y*ml"))
    assert wf, "no workflow: the gates must run as CI"
    for f in wf:
        doc = yaml.safe_load(f.read_text())
        assert doc["jobs"]
        for name, job in doc["jobs"].items():
            runs_on = job["runs-on"]
            # Owner, 30 Dec 2026: only standard GitHub-hosted Linux runners on public repositories are also free.
            if runs_on == '${{ github.event.repository.visibility == \'public\' && \'ubuntu-24.04\' || fromJSON(\'["self-hosted", "copur-free", "linux", "arm64"]\') }}':
                runs_on = ["self-hosted", "copur-free", "linux", "arm64"]
            labels = runs_on if isinstance(runs_on, list) else [runs_on]
            assert "self-hosted" in labels, f"{f.name}:{name} is not self-hosted: {labels}"
            assert not any(str(x).startswith(("ubuntu-", "macos-", "windows-")) for x in labels), f"{f.name}:{name} uses a hosted label"
        triggers = doc.get("on") or doc.get(True)
        assert set(triggers) <= {"pull_request", "push", "workflow_dispatch"}, triggers
        assert "concurrency" in doc and doc["concurrency"]["cancel-in-progress"] is True


def test_ci_never_bypasses_checks():
    for f in (ROOT / ".github/workflows").glob("*.y*ml"):
        t = f.read_text()
        assert "--no-verify" not in t and "--admin" not in t and "continue-on-error: true" not in t, f.name


def test_authn_and_rbac_are_present_and_enforced_in_the_gui():
    from orchestrator import auth, web
    assert auth.ROLES["viewer"] < auth.ROLES["release-manager"]
    assert "plan" not in auth.ROLES["viewer"]
    src = (SRC / "web.py").read_text()
    assert "release-manager role required" in src and "X-CSRF-Token" in src
    assert "PBKDF2" in (SRC / "auth.py").read_text() and "S256" in (SRC / "auth.py").read_text()
    assert hasattr(web, "App")


def test_configuration_is_read_only_through_the_single_loader():
    """No module except config.py reads an environment variable by literal name (subprocess env passing is allowed)."""
    pat = re.compile(r"os\.environ\.get\(\s*[\"']|os\.environ\[\s*[\"']|os\.getenv\(\s*[\"']")
    offenders = [p.name for p in SRC.rglob("*.py") if p.name != "config.py" and pat.search(p.read_text())]
    assert not offenders, f"configuration read outside config.py: {offenders}"
    cfg = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text())
    assert "temporal" in cfg and "auth" in cfg
    assert not re.search(r"(?i)(password|token|secret)\s*:\s*\S{12,}", (ROOT / "config/orchestrator.yaml").read_text()), "secret in config"
