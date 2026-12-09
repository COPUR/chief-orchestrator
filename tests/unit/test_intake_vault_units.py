"""Secret lookup order (mounted file, env via the loader, keychain), safe names, masking of new token formats."""
import pathlib, sys, types
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
from orchestrator.intake import vault as S
from orchestrator.mask import mask


def reader(tmp_path, env=None, keychain=False, run=None, which=lambda n: None):
    return S.SecretReader({"secrets": {"dir": str(tmp_path), "keychain": keychain, "env_prefix": "CHIEF_SECRET_"}}, env=env or {}, run=run, which=which)


def test_file_then_env_then_keychain(tmp_path):
    (tmp_path / "chief.orch.figma-token").write_text("from-file\n")
    assert reader(tmp_path).get("chief.orch.figma-token") == "from-file"
    assert reader(tmp_path, env={"CHIEF_SECRET_CHIEF_ORCH_JIRA_EMAIL": " e "}).get("chief.orch.jira-email") == "e"
    calls = []
    run = lambda cmd, **kw: calls.append(cmd) or types.SimpleNamespace(returncode=0, stdout="kc\n")
    assert reader(tmp_path, keychain=True, run=run, which=lambda n: "/usr/bin/security").get("chief.orch.x") == "kc"
    assert calls[0][:3] == ["security", "find-generic-password", "-s"]
    run2 = lambda cmd, **kw: types.SimpleNamespace(returncode=44, stdout="")
    assert reader(tmp_path, keychain=True, run=run2, which=lambda n: "/usr/bin/security").get("chief.orch.x") is None
    assert reader(tmp_path).get("") is None and S.env_name("P_", "a.b-c") == "P_A_B_C"
    (tmp_path / "empty").write_text("")
    assert reader(tmp_path).get("empty") is None
    (tmp_path / "adir").mkdir()
    assert reader(tmp_path).get("adir") is None


def test_require_and_unsafe_names(tmp_path):
    with pytest.raises(S.SecretMissing, match="adapter stays off"):
        reader(tmp_path).require("chief.orch.missing")
    with pytest.raises(S.SecretMissing, match="safe"):
        reader(tmp_path).get("../etc/passwd")


def test_unreadable_file_is_skipped(tmp_path, monkeypatch):
    (tmp_path / "s").write_text("x")
    monkeypatch.setattr(pathlib.Path, "read_text", lambda self: (_ for _ in ()).throw(PermissionError()))
    assert reader(tmp_path).get("s") is None


def test_mask_new_token_formats():
    for t in ("cio_" + "A" * 30, "ATATT" + "x" * 30, "figd_" + "y" * 30, "Basic " + "QWxhZGRpbjpvcGVuIHNlc2FtZQ=="):
        assert t[-10:] not in mask(f"value {t} end"), t
