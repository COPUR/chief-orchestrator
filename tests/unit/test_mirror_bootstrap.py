"""TDD tests for PLT-170 / UC-PLT-66: Idempotent Mirror Bootstrap."""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from orchestrator import activities, config
from orchestrator.mirror_bootstrap import (
    bootstrap_all_mirrors,
    ensure_mirror,
    is_valid_git_mirror,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _init_bare_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-q", str(path)], check=True)


class TestMirrorBootstrap(TestCase):
    def test_gherkin_feature_has_9_scenarios(self) -> None:
        text = (REPO_ROOT / "tests/acceptance/features/plt/106_mirror_bootstrap.feature").read_text(encoding="utf-8")
        scenarios = re.findall(r"^\s*Scenario(?: Outline)?:", text, flags=re.M)
        self.assertEqual(len(scenarios), 9)

    def test_config_default_credential_helper(self) -> None:
        c = config.load(REPO_ROOT / "config/orchestrator.yaml")
        self.assertEqual(c["vm_github"]["credential_helper"], "/opt/agent-host/bin/git-credential-ghapp")

    def test_skip_existing_valid_mirror_without_cloning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m = Path(tmp) / "den"
            _init_bare_repo(m)
            sentinel = m / "SENTINEL"
            sentinel.write_text("keep", encoding="utf-8")
            helper = Path(tmp) / "cred-helper"
            helper.write_text("#!/bin/sh\n", encoding="utf-8")
            helper.chmod(0o755)

            called = []
            res = ensure_mirror(
                "COPUR/daily-ev-news-agent",
                m,
                credential_helper=str(helper),
                configured_repos={"COPUR/daily-ev-news-agent"},
                runner=lambda cmd, timeout: (called.append(cmd) or (0, "", "")),
            )
            self.assertEqual(res["action"], "skipped_existing")
            self.assertTrue(sentinel.exists())
            self.assertEqual(called, [])
            self.assertTrue(is_valid_git_mirror(m))

    def test_ignore_appledouble_and_atomic_clone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mirrors_dir = Path(tmp) / "mirrors"
            mirrors_dir.mkdir()
            (mirrors_dir / "._den").write_bytes(b"\x00\x05\x16\x07")
            target = mirrors_dir / "den"
            helper = Path(tmp) / "cred-helper"
            helper.write_text("#!/bin/sh\n", encoding="utf-8")
            helper.chmod(0o755)

            captured_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
                captured_cmds.append(cmd)
                # Last arg is temp dir path; initialize a valid bare repo there
                _init_bare_repo(Path(cmd[-1]))
                return 0, "", ""

            res = ensure_mirror(
                "COPUR/daily-ev-news-agent",
                target,
                credential_helper=str(helper),
                configured_repos={"COPUR/daily-ev-news-agent"},
                runner=fake_runner,
            )
            self.assertEqual(res["action"], "cloned")
            self.assertTrue(is_valid_git_mirror(target))
            self.assertTrue((mirrors_dir / "._den").exists())
            self.assertIn(f"credential.https://github.com.helper={helper}", captured_cmds[0])
            self.assertIn("--bare", captured_cmds[0])

    def test_clone_failure_masks_secret_and_cleans_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mirrors_dir = Path(tmp) / "mirrors"
            mirrors_dir.mkdir()
            target = mirrors_dir / "den"
            helper = Path(tmp) / "cred-helper"
            helper.write_text("#!/bin/sh\n", encoding="utf-8")
            helper.chmod(0o755)

            def fail_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
                return 128, "", "fatal: auth failed ghp_1234567890abcdef1234567890"

            with self.assertRaises(RuntimeError) as ctx:
                ensure_mirror(
                    "COPUR/daily-ev-news-agent",
                    target,
                    credential_helper=str(helper),
                    configured_repos={"COPUR/daily-ev-news-agent"},
                    runner=fail_runner,
                )
            msg = str(ctx.exception)
            self.assertIn("COPUR/daily-ev-news-agent", msg)
            self.assertNotIn("ghp_1234567890", msg)
            self.assertEqual(list(mirrors_dir.iterdir()), [])

    def test_fail_closed_on_missing_helper_unconfigured_repo_and_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "den"
            helper = Path(tmp) / "cred-helper"
            helper.write_text("#!/bin/sh\n", encoding="utf-8")
            helper.chmod(0o755)

            # Unconfigured repo
            with self.assertRaises(RuntimeError):
                ensure_mirror("COPUR/unknown", target, credential_helper=str(helper), configured_repos={"COPUR/den"})

            # Missing helper
            with self.assertRaises(RuntimeError):
                ensure_mirror("COPUR/den", target, credential_helper=str(Path(tmp) / "no-helper"), configured_repos={"COPUR/den"})

            # Non-git collision
            target.mkdir()
            (target / "user-file.txt").write_text("keep", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                ensure_mirror("COPUR/den", target, credential_helper=str(helper), configured_repos={"COPUR/den"})
            self.assertTrue((target / "user-file.txt").exists())

    def test_bootstrap_all_mirrors_from_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m1 = Path(tmp) / "den"
            _init_bare_repo(m1)
            helper = Path(tmp) / "cred-helper"
            helper.write_text("#!/bin/sh\n", encoding="utf-8")
            helper.chmod(0o755)
            fake_cfg = {
                "vm_github": {"credential_helper": str(helper)},
                "repos": [{"repo": "COPUR/daily-ev-news-agent", "mirror": str(m1)}],
            }
            results = bootstrap_all_mirrors(fake_cfg)
            self.assertEqual(results[0]["action"], "skipped_existing")

    def test_activities_mirror_local_and_auto_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m = Path(tmp) / "den"
            with patch.dict(activities.MIRRORS, {"COPUR/test-repo": m}):
                # Local mode: no remote bootstrap or fetch
                path_str, base = activities._mirror("COPUR/test-repo", {"local": True, "base": "abc123"})
                self.assertEqual(path_str, str(m))
                self.assertEqual(base, "abc123")

                # Non-local mode: auto-bootstraps before git fetch
                bootstrapped = []
                with patch("orchestrator.activities.ensure_mirror", side_effect=lambda *a, **kw: bootstrapped.append(a[0])):
                    with patch("orchestrator.activities._run", return_value=(0, "base123\n", "")):
                        path_str2, base2 = activities._mirror("COPUR/test-repo", {"pr": 1, "base": "b1", "head": "h1"})
                        self.assertEqual(bootstrapped, ["COPUR/test-repo"])
                        self.assertEqual(path_str2, str(m))
                        self.assertEqual(base2, "base123")

    def test_setup_script_has_mirrors_subcommand_wired_into_install(self) -> None:
        script = (REPO_ROOT / "deploy/vm/setup-chief-workers.sh").read_text(encoding="utf-8")
        self.assertIn("mirrors()", script)
        self.assertIn("git-credential-ghapp", script)
        self.assertIn("mirrors)", script)
        self.assertRegex(script, r"install\).*mirrors")

    def test_setup_script_has_tools_step_and_pinned_security_installer(self) -> None:
        script = (REPO_ROOT / "deploy/vm/setup-chief-workers.sh").read_text(encoding="utf-8")
        self.assertIn("install pinned foxguard + 0security", script)
        self.assertIn('tools) sudo -u "$RUN_USER" -H /opt/agent-host/bin/install-security-tools.sh ;;', script)
        self.assertIn("|tools|", script)
        self.assertRegex(script, r"install\).*mirrors.*tools")

        installer = REPO_ROOT / "deploy/vm/install-security-tools.sh"
        self.assertTrue(installer.is_file(), "deploy/vm/install-security-tools.sh missing")
        text = installer.read_text(encoding="utf-8")
        for tok in (
            "0.14.3",
            "0.49.0",
            "v0.49.0",
            "151ccca370a4c720deafa483132048c2f09e635889473a39aa6913b62ae1f5a2",
            "dd73f8050991e8e503c0b5a2301b0b0a605f0ae28a7a3ae8a740063ff7e40752",
            "bd494f66708be513cc68ba66ac0a7a512d1e4dd073f3e6a307f2949162612eca",
            "33f07561b90ea56dbb7afe983fae28617bbd38cf5ff64da4fdcfeb6de212383c",
        ):
            self.assertIn(tok, text)
