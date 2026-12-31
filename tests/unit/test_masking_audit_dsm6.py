"""TDD unit + no-egress + AST import guard tests for PLT-166 / UC-PLT-63 / PLT-FS-14 / PLT-F96 (synthetic fixtures only)."""
from __future__ import annotations

import ast
import hashlib
import json
import pathlib
import socket
import stat

import pytest

from orchestrator import masking_audit as MA

ROOT = pathlib.Path(__file__).resolve().parents[2]
FORBIDDEN_IMPORTS = frozenset({
    "socket", "http", "urllib", "requests", "httpx", "aiohttp", "grpc",
    "google", "openai", "anthropic", "temporalio", "boto3", "paramiko",
})


def test_static_ast_no_http_socket_rpc_or_llm_imports():
    src = (ROOT / "src" / "orchestrator" / "masking_audit.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & FORBIDDEN_IMPORTS), f"forbidden imports found: {imported & FORBIDDEN_IMPORTS}"


def test_mandatory_no_egress_and_zero_canary_raw_strings(tmp_path, monkeypatch, capsys, caplog):
    # Block all network socket connects
    connect_attempts = []

    class BlockedSocket:
        def __init__(self, *a, **kw):
            pass
        def connect(self, *a, **kw):
            connect_attempts.append(a)
            raise AssertionError("network egress attempted!")

    monkeypatch.setattr(socket, "socket", BlockedSocket)

    raw_dir = tmp_path / "raw"
    masked_dir = tmp_path / "masked"
    audit_dir = tmp_path / "audit"
    raw_dir.mkdir()
    masked_dir.mkdir()

    canary_plate = "CANARY-RAW-PLATE-34ABC991"
    canary_card = "CANARY-RAW-CARD-4111222233334444"
    canary_phone = "CANARY-RAW-PHONE-5551234567"
    canary_leak = "canary.leak.person9981@example.test"

    (raw_dir / "a.log").write_text(
        f"plate={canary_plate} 34ABC991\n"
        f"card={canary_card} 4111-2222-3333-4444\n"
        f"phone={canary_phone} +905551234567\n"
        f"normal line ok\n",
        encoding="utf-8",
    )
    (masked_dir / "a.log").write_text(
        "plate=<PLATE> <PLATE>\n"
        "card=<CARD> <CARD>\n"
        "phone=<PHONE> <PHONE>\n"
        "normal line ok\n",
        encoding="utf-8",
    )
    # Second raw-only file (unpaired) + MANIFEST.json in masked_dir (ignored)
    (raw_dir / "raw_only.log").write_text(f"secret {canary_leak}\n", encoding="utf-8")
    (masked_dir / "MANIFEST.json").write_text('{"masker_version":"colab-mask-0.1"}\n', encoding="utf-8")

    eval_file = tmp_path / "eval_locked_v2.jsonl"
    eval_file.write_text('{"id":"e1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()

    with caplog.at_level("INFO"):
        res = MA.run_masking_audit(
            raw_dir=raw_dir,
            masked_dir=masked_dir,
            audit_dir=audit_dir,
            eval_path=eval_file,
            expected_eval_sha=eval_sha,
            seed=42,
            sample_size=200,
            gitleaks_fn=lambda p: 0,
        )

    assert connect_attempts == []
    assert res["paired_files"] == 1
    assert res["unpaired_raw_files"] == 1
    assert res["triple_gate"]["ok"] is True
    assert res["locked_eval_verified"] is True
    assert stat.S_IMODE(audit_dir.stat().st_mode) == 0o700

    audit_json_text = (audit_dir / "audit.json").read_text(encoding="utf-8")
    captured = capsys.readouterr()
    combined = audit_json_text + captured.out + captured.err + caplog.text
    for canary in (canary_plate, canary_card, canary_phone, canary_leak):
        assert canary not in combined


def test_locked_eval_mismatch_and_triple_gate_and_quarantine(tmp_path):
    raw_dir = tmp_path / "raw"
    masked_dir = tmp_path / "masked"
    audit_dir = tmp_path / "audit"
    raw_dir.mkdir()
    masked_dir.mkdir()
    (raw_dir / "x.log").write_text("email=alice@example.com\n", encoding="utf-8")
    (masked_dir / "x.log").write_text("email=alice@example.com\n", encoding="utf-8")

    eval_file = tmp_path / "eval.jsonl"
    eval_file.write_text('{"id":"e1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()

    # Mismatched eval SHA aborts fail-closed
    with pytest.raises(MA.LockedEvalMismatchError):
        MA.run_masking_audit(
            raw_dir=raw_dir, masked_dir=masked_dir, audit_dir=audit_dir,
            eval_path=eval_file, expected_eval_sha="0" * 64, gitleaks_fn=lambda p: 0,
        )

    # Real PII leak -> recommendation == "quarantine"
    res = MA.run_masking_audit(
        raw_dir=raw_dir, masked_dir=masked_dir, audit_dir=audit_dir,
        eval_path=eval_file, expected_eval_sha=eval_sha, gitleaks_fn=lambda p: 0,
    )
    assert res["real_pii_leak_count"] >= 1
    assert res["recommendation"] == "quarantine"

    # Triple gate fails closed on gitleaks hit
    with pytest.raises(MA.TripleGateError):
        MA.run_masking_audit(
            raw_dir=raw_dir, masked_dir=masked_dir, audit_dir=tmp_path / "audit2",
            eval_path=eval_file, expected_eval_sha=eval_sha, gitleaks_fn=lambda p: 1,
        )


def test_portability_no_mac_dependencies():
    text = (ROOT / "src" / "orchestrator" / "masking_audit.py").read_text(encoding="utf-8")
    for forbidden in ("limactl", "/Users/", "keychain"):
        assert forbidden not in text


def test_plt_753_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    feature_path = ROOT / "features" / "dsm6_masking_audit_and_leak_scan.feature"
    assert feature_path.exists(), "PLT-753 Gherkin spec missing"
    doc = Parser().parse(feature_path.read_text(encoding="utf-8"))
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@PLT-753", "@UC-PLT-753", "@PLT-FS-753", "@PLT-F-753"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert "First-name hit is caught and masked before egress" in scenarios
    assert "Unmasked leak aborts deterministically" in scenarios
    assert "PR #52 stays green on current main" in scenarios

    legacy_feature = ROOT / "tests" / "acceptance" / "features" / "plt" / "96_masking_audit_dsm6.feature"
    legacy_text = legacy_feature.read_text(encoding="utf-8")
    assert MA.LOCKED_EVAL_V2_SHA256 in legacy_text
    assert "<NAME>" in legacy_text


def test_locked_eval_hash_and_nightly_ext_rules_aligned_with_live_nightly_ml():
    import importlib.util
    from orchestrator import nightly_ml as NML

    assert MA.LOCKED_EVAL_V2_SHA256 == NML.LOCKED_EVAL_V2_SHA256
    assert MA.AUDIT_ENTITY_TYPES == ("PLATE", "CARD", "PHONE", "NAME")
    assert "<NAME>" in MA.MASK_TOKENS

    prep_path = ROOT / "deploy" / "vm" / "nightly-ml" / "nightly_prep.py"
    spec = importlib.util.spec_from_file_location("nightly_prep_check", prep_path)
    prep_mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(prep_mod)

    nightly_rule_ids = {name for name, _pat, _ph in prep_mod.EXT}
    audit_rule_ids = {name for name, _rx, _ph in MA.NIGHTLY_EXT_RULES}
    assert nightly_rule_ids <= audit_rule_ids, f"missing nightly EXT rules: {nightly_rule_ids - audit_rule_ids}"


def test_first_name_hit_caught_and_masked_before_egress_with_plate_card_phone_precision_and_recall(
    tmp_path, monkeypatch, capsys, caplog
):
    connect_attempts = []

    class BlockedSocket:
        def __init__(self, *a, **kw):
            pass

        def connect(self, *a, **kw):
            connect_attempts.append(a)
            raise AssertionError("network egress attempted!")

    monkeypatch.setattr(socket, "socket", BlockedSocket)

    name_rules_file = tmp_path / "name_rules.json"
    canary_first_name = "Zorvath"
    canary_second_name = "Qorina"
    name_rules_file.write_text(
        json.dumps([
            ["FIRST_NAME", rf"(?i)\b{canary_first_name}\b", "<NAME>"],
        ]),
        encoding="utf-8",
    )

    raw_lines = [
        f"plate=34XYZ901 first_name={canary_second_name}",
        "card=4532-1111-2222-3333",
        "phone=+90 532 123 45 67",
        f"approval granted by {canary_first_name} for pipeline run",
        "repo=https://github.com/acme/private-repo email=dev@example.test ip=10.20.30.40 home=/home/worker/proj",
        "loopback=127.0.0.1 status=ok",
    ]
    masked_lines = [MA.mask_text_dsm6(ln, name_rules=name_rules_file) for ln in raw_lines]

    for m_ln in masked_lines:
        assert canary_first_name not in m_ln
        assert canary_second_name not in m_ln
        assert "34XYZ901" not in m_ln
        assert "4532-1111-2222-3333" not in m_ln
        assert "532 123 45 67" not in m_ln
        assert "dev@example.test" not in m_ln
        assert "10.20.30.40" not in m_ln
        assert "/home/worker/proj" not in m_ln
    assert "<NAME>" in masked_lines[0]
    assert "<PLATE>" in masked_lines[0]
    assert "<CARD>" in masked_lines[1]
    assert "<PHONE>" in masked_lines[2]
    assert "<NAME>" in masked_lines[3]
    assert "127.0.0.1" in masked_lines[5]

    raw_dir = tmp_path / "raw"
    masked_dir = tmp_path / "masked"
    audit_dir = tmp_path / "audit"
    raw_dir.mkdir()
    masked_dir.mkdir()
    (raw_dir / "batch1.log").write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    (masked_dir / "batch1.log").write_text("\n".join(masked_lines) + "\n", encoding="utf-8")

    eval_file = tmp_path / "eval_locked_v2m.jsonl"
    eval_file.write_text('{"id":"eval-1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()

    with caplog.at_level("INFO"):
        res = MA.run_masking_audit(
            raw_dir=raw_dir,
            masked_dir=masked_dir,
            audit_dir=audit_dir,
            eval_path=eval_file,
            expected_eval_sha=eval_sha,
            name_rules=name_rules_file,
            seed=7,
            sample_size=200,
            gitleaks_fn=lambda _p: 0,
        )

    assert connect_attempts == []
    assert res["real_pii_leak_count"] == 0
    assert res["leak_counts_by_rule"] == {}
    assert res["triple_gate"]["ok"] is True
    assert res["triple_gate"]["name_rule_hits"] == 0
    assert res["triple_gate"]["triggered_rules"] == []
    for entity in ("PLATE", "CARD", "PHONE", "NAME"):
        assert res["masked_counts"][entity] >= 1
        assert res["precision"][entity] == 1.0
        assert res["recall"][entity] == 1.0

    captured = capsys.readouterr()
    combined = (audit_dir / "audit.json").read_text(encoding="utf-8") + captured.out + captured.err + caplog.text
    for canary in (canary_first_name, canary_second_name, "34XYZ901", "4532-1111-2222-3333", "dev@example.test"):
        assert canary not in combined


def test_unmasked_first_name_and_nightly_ext_leaks_abort_deterministically_with_safe_rule_ids_and_no_pii_echo(
    tmp_path, capsys, caplog
):
    raw_first_name = "Xylarion"
    raw_secret = "sk-" + "live1234567890abcdefghijklmnop"
    raw_iban = "TR33 0006 1005 1978 6457 8413 26"
    name_rules = [("FIRST_NAME", rf"(?i)\b{raw_first_name}\b", "<NAME>")]

    # 1. Artifact triple leak gate catches unmasked first-name hit + secret + IBAN, fails closed with safe rule IDs
    artifact = tmp_path / "leaked_output.jsonl"
    artifact.write_text(
        json.dumps({"text": f"approved by {raw_first_name} token={raw_secret} iban={raw_iban}"}) + "\n",
        encoding="utf-8",
    )

    gate = MA.triple_gate_audit_json(artifact, gitleaks_fn=lambda _p: 0, name_rules=name_rules)
    assert gate["ok"] is False
    assert gate["name_rule_hits"] >= 1
    assert gate["extended_hits"] >= 2
    assert "FIRST_NAME" in gate["triggered_rules"]
    assert "TOKEN" in gate["triggered_rules"]
    assert "IBAN" in gate["triggered_rules"]
    gate_blob = json.dumps(gate)
    for raw_val in (raw_first_name, raw_secret, raw_iban):
        assert raw_val not in gate_blob

    with caplog.at_level("DEBUG"):
        with pytest.raises(MA.TripleGateError) as exc_info:
            MA.triple_gate_audit_json(artifact, gitleaks_fn=lambda _p: 0, name_rules=name_rules, fail_closed=True)

    err = exc_info.value
    assert err.exit_code == MA.EXIT_GATE
    assert "FIRST_NAME" in err.triggered_rules
    assert "FIRST_NAME" in str(err)
    captured = capsys.readouterr()
    for raw_val in (raw_first_name, raw_secret, raw_iban):
        assert raw_val not in str(err)
        assert raw_val not in captured.out + captured.err + caplog.text

    # 2. run_masking_audit flags unmasked first-name in masked log as quarantine + records safe rule count
    raw_dir = tmp_path / "raw"
    masked_dir = tmp_path / "masked"
    audit_dir = tmp_path / "audit"
    raw_dir.mkdir()
    masked_dir.mkdir()
    (raw_dir / "leak.log").write_text(f"owner said {raw_first_name} approved\n", encoding="utf-8")
    (masked_dir / "leak.log").write_text(f"owner said {raw_first_name} approved\n", encoding="utf-8")
    eval_file = tmp_path / "eval.jsonl"
    eval_file.write_text('{"id":"e1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()

    res = MA.run_masking_audit(
        raw_dir=raw_dir,
        masked_dir=masked_dir,
        audit_dir=audit_dir,
        eval_path=eval_file,
        expected_eval_sha=eval_sha,
        name_rules=name_rules,
        gitleaks_fn=lambda _p: 0,
    )
    assert res["real_pii_leak_count"] >= 1
    assert res["leak_counts_by_rule"].get("FIRST_NAME", 0) >= 1
    assert res["recall"]["NAME"] == 0.0
    assert res["recommendation"] == "quarantine"
    assert raw_first_name not in (audit_dir / "audit.json").read_text(encoding="utf-8")


def test_cli_scan_artifact_aborts_nonzero_with_safe_rule_id_and_zero_raw_pii(tmp_path, capsys):
    raw_name = "Velmira"
    rules_path = tmp_path / "name_rules.json"
    rules_path.write_text(json.dumps([["FIRST_NAME", rf"(?i)\b{raw_name}\b", "<NAME>"]]), encoding="utf-8")

    dirty = tmp_path / "dirty.json"
    dirty.write_text(json.dumps({"note": f"hello {raw_name}"}), encoding="utf-8")
    rc = MA.main(["--scan-artifact", str(dirty), "--name-rules", str(rules_path), "--skip-gitleaks"])
    captured = capsys.readouterr()
    assert rc == MA.EXIT_GATE
    assert "FIRST_NAME" in captured.err
    assert raw_name not in captured.out + captured.err

    clean = tmp_path / "clean.json"
    clean.write_text(json.dumps({"note": "hello <NAME>"}), encoding="utf-8")
    rc_ok = MA.main(["--scan-artifact", str(clean), "--name-rules", str(rules_path), "--skip-gitleaks"])
    captured_ok = capsys.readouterr()
    assert rc_ok == 0
    assert json.loads(captured_ok.out)["ok"] is True


def test_name_rules_loader_fails_closed_on_missing_empty_or_malformed_rules(tmp_path):
    with pytest.raises(ValueError):
        MA.load_name_rules(tmp_path / "does_not_exist.json")

    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        MA.load_name_rules(empty)

    bad_entry = tmp_path / "bad.json"
    bad_entry.write_text(json.dumps([["ONLY_ID"]]), encoding="utf-8")
    with pytest.raises(ValueError):
        MA.load_name_rules(bad_entry)

    bad_regex = tmp_path / "bad_rx.json"
    bad_regex.write_text(json.dumps([["FIRST_NAME", "[unclosed", "<NAME>"]]), encoding="utf-8")
    with pytest.raises(ValueError):
        MA.load_name_rules(bad_regex)


def test_stratified_sampling_includes_name_tokens_and_is_deterministic(tmp_path):
    raw_p = tmp_path / "raw.log"
    masked_p = tmp_path / "masked.log"
    raw_lines = []
    masked_lines = []
    for i in range(10):
        raw_lines.append(f"plate 34AB{100 + i}")
        masked_lines.append("plate <PLATE>")
        raw_lines.append(f"card 4111-2222-3333-{4000 + i}")
        masked_lines.append("card <CARD>")
        raw_lines.append(f"phone +9055512345{10 + i}")
        masked_lines.append("phone <PHONE>")
        raw_lines.append(f"first_name=Koral{i}")
        masked_lines.append("first_name=<NAME>")
    for i in range(500):
        raw_lines.append(f"plain line {i}")
        masked_lines.append(f"plain line {i}")
    raw_p.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    masked_p.write_text("\n".join(masked_lines) + "\n", encoding="utf-8")

    s1 = MA.sample_records([(raw_p, masked_p)], seed=123, sample_size=25)
    s2 = MA.sample_records([(raw_p, masked_p)], seed=123, sample_size=25)
    assert s1 == s2
    assert len(s1) == 25
    assert sum("<NAME>" in m for _r, m in s1) == 5
    assert sum("<PLATE>" in m for _r, m in s1) == 5
    assert sum("<CARD>" in m for _r, m in s1) == 5
    assert sum("<PHONE>" in m for _r, m in s1) == 5


def test_low_precision_without_leaks_recommends_fix_the_masker_and_tracks_recall(tmp_path):
    raw_dir = tmp_path / "raw"
    masked_dir = tmp_path / "masked"
    audit_dir = tmp_path / "audit"
    raw_dir.mkdir()
    masked_dir.mkdir()
    # Over-masked harmless word as <NAME> -> precision < 1.0, 0 leaks -> "fix the masker"
    (raw_dir / "fp.log").write_text("status=healthy\nfirst_name=Taro\n", encoding="utf-8")
    (masked_dir / "fp.log").write_text("status=<NAME>\nfirst_name=<NAME>\n", encoding="utf-8")
    eval_file = tmp_path / "eval.jsonl"
    eval_file.write_text('{"id":"e1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()

    res = MA.run_masking_audit(
        raw_dir=raw_dir,
        masked_dir=masked_dir,
        audit_dir=audit_dir,
        eval_path=eval_file,
        expected_eval_sha=eval_sha,
        gitleaks_fn=lambda _p: 0,
    )
    assert res["real_pii_leak_count"] == 0
    assert res["precision"]["NAME"] == 0.5
    assert res["recall"]["NAME"] == 1.0
    assert res["recommendation"] == "fix the masker"


def test_scan_text_for_leaks_and_name_rules_patterns_and_non_person_values(tmp_path):
    # Non-person sentinel values in first_name= are not over-masked or flagged as leaks
    assert MA.mask_text_dsm6("first_name=anonymous status=ok") == "first_name=anonymous status=ok"
    assert MA.scan_text_for_leaks("first_name=unknown loopback=127.0.0.1 zero=0.0.0.0") == {}

    # Direct scan catches mask.py secrets, non-loopback IP, HOME_REL, HOST, PLATE, CARD, PHONE, and name_rules_patterns
    pat_secret = "github_pat_" + "A" * 24
    text = (
        f"tok={pat_secret} ip=192.168.1.50 home=~/notes host=srv.internal "
        "plate=06ZZ999 card=5111-2222-3333-4444 phone=+441234567890 owner=Nyxor"
    )
    leaks = MA.scan_text_for_leaks(text, name_rules=[r"\bnyxor\b"], name_rules_patterns=(r"\bnyxor\b",))
    for expected_rule in ("MASK_SECRET", "TOKEN", "IP", "HOME_REL", "HOST", "PLATE", "CARD", "PHONE"):
        assert leaks.get(expected_rule, 0) >= 1
    assert any(k.startswith("NAME_RULE") for k in leaks)

    # Artifact triple gate catches non-loopback IP, PLATE/CARD/PHONE, and name_rules_patterns
    art = tmp_path / "out.txt"
    art.write_text("ip=10.1.2.3 plate=34AA123 card=4000-1111-2222-3333 phone=+905551112233 Nyxor\n", encoding="utf-8")
    g = MA.triple_gate_audit_json(art, gitleaks_fn=lambda _p: 0, name_rules_patterns=(r"\bnyxor\b",))
    assert g["ok"] is False
    assert g["name_rule_hits"] >= 1
    assert {"IP", "PLATE", "CARD", "PHONE"} <= set(g["triggered_rules"])


def test_cli_full_audit_and_error_exit_codes(tmp_path, capsys):
    # Missing required args -> EXIT_INPUT
    assert MA.main(["--skip-gitleaks"]) == MA.EXIT_INPUT
    assert "AUDIT_INPUT_ERROR" in capsys.readouterr().err

    raw_dir = tmp_path / "raw"
    masked_dir = tmp_path / "masked"
    audit_dir = tmp_path / "audit"
    raw_dir.mkdir()
    masked_dir.mkdir()
    (raw_dir / "a.log").write_text("first_name=Taro plate=34AB123\n", encoding="utf-8")
    (masked_dir / "a.log").write_text("first_name=<NAME> plate=<PLATE>\n", encoding="utf-8")
    eval_file = tmp_path / "eval.jsonl"
    eval_file.write_text('{"id":"e1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()

    # Full audit success via CLI
    rc = MA.main([
        "--raw-dir", str(raw_dir),
        "--masked-dir", str(masked_dir),
        "--audit-dir", str(audit_dir),
        "--eval-path", str(eval_file),
        "--expected-eval-sha", eval_sha,
        "--skip-gitleaks",
    ])
    out = capsys.readouterr().out
    assert rc == MA.EXIT_OK
    parsed = json.loads(out)
    assert parsed["precision"]["NAME"] == 1.0
    assert parsed["recall"]["NAME"] == 1.0

    # Eval mismatch via CLI -> EXIT_EVAL
    rc_eval = MA.main([
        "--raw-dir", str(raw_dir),
        "--masked-dir", str(masked_dir),
        "--audit-dir", str(tmp_path / "audit_bad_eval"),
        "--eval-path", str(eval_file),
        "--expected-eval-sha", "0" * 64,
        "--skip-gitleaks",
    ])
    assert rc_eval == MA.EXIT_EVAL
    assert "LOCKED_EVAL_MISMATCH" in capsys.readouterr().err

    # Missing name rules via CLI -> EXIT_INPUT
    rc_bad_rules = MA.main([
        "--scan-artifact", str(eval_file),
        "--name-rules", str(tmp_path / "missing_rules.json"),
        "--skip-gitleaks",
    ])
    assert rc_bad_rules == MA.EXIT_INPUT
    assert "AUDIT_INPUT_ERROR" in capsys.readouterr().err


