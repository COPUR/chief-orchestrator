"""Unit & static-gate tests for ORCH-19: persisted compose memory/CPU limits via single config loader."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import yaml

from orchestrator import config as C
from orchestrator import container_limits as CL


def test_container_limits_config_in_single_loader():
    c = C.load(env={})
    cl = c["container_limits"]
    assert cl["max_always_on_runner_cpus"] == 4.0
    assert cl["mcp_agent"]["mem_limit"] == "256m"
    assert cl["mcp_agent"]["memswap_limit"] == "256m"
    assert cl["mcp_agent"]["restart"] == "unless-stopped"
    assert cl["ci_runners"]["runner-elms"] == {"mem_limit": "2g", "memswap_limit": "2g", "cpus": 1.2}
    assert cl["ci_runners"]["runner-den"]["cpus"] == 1.0
    assert cl["ci_runners"]["runner-orch"]["cpus"] == 0.7
    assert cl["ci_runners"]["runner-plt"] == {"mem_limit": "2g", "memswap_limit": "2g", "cpus": 0.55}
    assert cl["ci_runners"]["runner-msf"]["cpus"] == 0.55
    assert cl["ci_runners"]["runner-msf"]["mem_limit"] == "2g"


def test_static_check_rejects_missing_limits_and_runner_cpu_over_cap(tmp_path):
    bad_mem = tmp_path / "bad_mem.yml"
    bad_mem.write_text(yaml.safe_dump({"services": {"web": {"image": "nginx:1.27", "cpus": 0.5}}}))
    res = CL.check_compose_file(bad_mem)
    assert res["ok"] is False and any("mem" in v for v in res["violations"])

    bad_cpu = tmp_path / "bad_cpu.yml"
    bad_cpu.write_text(yaml.safe_dump({"services": {"web": {"image": "nginx:1.27", "mem_limit": "256m"}}}))
    res2 = CL.check_compose_file(bad_cpu)
    assert res2["ok"] is False and any("cpu" in v for v in res2["violations"])

    over_cpu = tmp_path / "ci.yml"
    over_cpu.write_text(
        yaml.safe_dump(
            {
                "services": {
                    "runner-elms": {"mem_limit": "2g", "cpus": 1.5, "restart": "unless-stopped"},
                    "runner-den": {"mem_limit": "3g", "cpus": 1.5, "restart": "unless-stopped"},
                    "runner-orch": {"mem_limit": "2g", "cpus": 1.5, "restart": "unless-stopped"},
                }
            }
        )
    )
    res3 = CL.check_ci_runners(over_cpu, max_cpus=4.0, always_on=["runner-elms", "runner-den", "runner-orch"])
    assert res3["ok"] is False and res3["total_cpus"] == 4.5


def test_non_lts_java_image_detector(tmp_path):
    f = tmp_path / "compose.yml"
    f.write_text(
        "services:\n"
        "  partner:\n"
        "    image: eclipse-temurin:26-jre-alpine\n"
        "    mem_limit: 64m\n"
        "    cpus: 0.1\n"
        "    volumes: !override\n"
        "      - ./a:/a\n"
        "  app:\n"
        "    image: eclipse-temurin:25-jre-alpine\n"
        "    mem_limit: 256m\n"
        "    cpus: 0.5\n"
    )
    found = CL.find_non_lts_java_images([f, tmp_path / "missing.yml"])
    assert len(found) == 1 and found[0]["service"] == "partner" and found[0]["java_major"] == 26
    assert CL.check_ci_runners(f, max_cpus=4.0, always_on=["missing-runner"])["ok"] is False


def test_repo_compose_files_and_host_generators_have_persisted_limits():
    c = C.load(env={})
    root = pathlib.Path(c["root"])
    for rel in ("compose.yml", "compose.acceptance.yml", "deploy/intake/compose.yaml"):
        res = CL.check_compose_file(root / rel)
        assert res["ok"] is True, f"{rel}: {res['violations']}"

    ci_file = pathlib.Path("~/grok-handover/ci-runners/docker-compose.yml").expanduser()
    if ci_file.exists():
        ci_res = CL.check_ci_runners(
            ci_file,
            max_cpus=c["container_limits"]["max_always_on_runner_cpus"],
            always_on=list(c["container_limits"]["ci_runners"].keys()),
        )
        assert ci_res["ok"] is True and ci_res["total_cpus"] <= 4.0

    kaneo_compose = pathlib.Path("~/Downloads/kaneo/deploy/agent-squads/compose.yml").expanduser()
    if kaneo_compose.exists():
        kres = CL.check_compose_file(kaneo_compose)
        assert kres["ok"] is True, kres["violations"]

    for gen_p in (
        "~/Downloads/kaneo/deploy/agent-squads/seed.mjs",
        "~/kaneo-pm-work/phase3/gen.mjs",
        "~/kaneo-pm-work/orchestrator-setup/gen.mjs",
    ):
        p = pathlib.Path(gen_p).expanduser()
        if p.exists():
            txt = p.read_text()
            assert "mem_limit:" in txt and "memswap_limit:" in txt and "cpus:" in txt and "restart: unless-stopped" in txt
