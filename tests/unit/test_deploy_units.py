"""Unit (static): the deploy artefacts are platform independent and safe: one image (pinned base digest, non-root, no secrets),
Compose services with profiles (essential by default), healthchecks and restart policy, secrets only by reference, and a
Kustomize base for Kubernetes with the same images. Written BEFORE the artefacts (red first)."""
import pathlib, re, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import yaml
from orchestrator import config as C, mask

D = ROOT / "deploy"
HOSTY = re.compile(r"/Users/|~/|Library/LaunchAgents|\.local\b|alicopur")


def compose():
    return yaml.safe_load((D / "compose.yaml").read_text())


def test_dockerfile_pins_the_base_digest_runs_non_root_and_bakes_no_secret():
    df = (D / "Dockerfile").read_text()
    froms = re.findall(r"^FROM\s+(\S+)", df, re.M)
    assert froms and all(re.search(r"@sha256:[0-9a-f]{64}$", f) for f in froms)
    users = re.findall(r"^USER\s+(\S+)", df, re.M)
    assert users and users[-1] not in ("root", "0") and "requirements.txt" in df
    assert "HEALTHCHECK" in df and "orchestrator.health" in df
    low = df.lower()
    assert "github_pat" not in low and "gh_token=" not in low and "password" not in low and not HOSTY.search(df)
    assert re.search(r"sha256sum -c|sha256sum --check", df)       # every downloaded tool is checksum-verified
    chowns = re.findall(r"chown\s+\S+\s+(.+?)(?:\n|&&|$)", df)
    assert chowns and all(set(c.split()) <= {"/app/var", "/cache", "/locks"} for c in chowns)   # code/config stay root-owned


def test_compose_services_profiles_health_restart_and_secret_refs():
    cp = compose(); sv = cp["services"]
    reg = C.load(env={})["services"]
    assert set(sv) == set(reg)
    for name, s in sv.items():
        assert s["restart"] == "unless-stopped" and s.get("init") is True
        hc = s["healthcheck"]["test"]
        assert "orchestrator.health" in " ".join(hc) and name in hc
        assert s["command"][-1] == name and s["command"][:3] == ["python", "-m", "orchestrator.service"]
        env = s.get("environment", {})
        assert env.get("CHIEF_CONFIG_OVERLAY") == "/app/deploy/config/container.yaml"
        assert all(not re.search(r"(?i)token|password|pat\b", k) for k in env)
        prof = reg[name]["profile"]
        assert (("profiles" not in s) if prof == "essential" else s["profiles"] == [prof])
        # read_only would block Compose `environment:` secrets (they would have to become host files); the root fs stays
        # unwritable because the service is non-root with every capability dropped and only state dirs are chowned.
        assert s["user"].split(":")[0] not in ("root", "0") and s["security_opt"] == ["no-new-privileges:true"]
        assert s["cap_drop"] == ["ALL"]
    assert not HOSTY.search((D / "compose.yaml").read_text())
    assert mask.mask((D / "compose.yaml").read_text()) == (D / "compose.yaml").read_text()
    for name, sec in cp["secrets"].items():
        assert set(sec) == {"environment"}                         # value comes from the host adapter at `up` time only
    assert cp["networks"]["kaneo"]["external"] is True


def test_web_is_published_on_loopback_only():
    ports = compose()["services"]["web"]["ports"]
    assert ports and all(str(p).startswith("127.0.0.1:") for p in ports)


def test_kustomize_base_runs_the_same_image_non_root_with_probes_and_no_host_paths():
    k = D / "k8s/base"
    kz = yaml.safe_load((k / "kustomization.yaml").read_text())
    docs = []
    for res in kz["resources"]:
        docs += [d for d in yaml.safe_load_all((k / res).read_text()) if d]
    deps = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Deployment"}
    assert {"chief-orch-den", "chief-orch-security-cve"} <= set(deps)
    for name, d in deps.items():
        spec = d["spec"]["template"]["spec"]
        assert spec["securityContext"]["runAsNonRoot"] is True
        ctr = spec["containers"][0]
        assert ctr["image"].startswith("chief-orch") and ctr["command"][:3] == ["python", "-m", "orchestrator.service"]
        assert "orchestrator.health" in " ".join(ctr["livenessProbe"]["exec"]["command"])
        assert "orchestrator.health" in " ".join(ctr["readinessProbe"]["exec"]["command"])
        assert not any("hostPath" in v for v in spec.get("volumes", []))
    raw = "".join((k / r).read_text() for r in kz["resources"])
    assert not HOSTY.search(raw) and "github_pat" not in raw
    assert any(d["kind"] == "ConfigMap" for d in docs)


def test_helper_script_never_puts_a_secret_on_argv():
    sh = (ROOT / "bin/services.sh").read_text()
    assert "orchestrator.platforms secret" in sh or "orchestrator.platforms export-env" in sh
    assert "docker compose" in sh and "--env-file" not in sh
