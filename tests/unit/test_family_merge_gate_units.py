"""Unit: the family merge gate (Ali approved 9 Dec 2026 18:41 Dubai): strict head-pinned verdicts, per-family policy from
the single config loader, sensitivity, enrolment and the coverage lint."""
import copy
import pytest
import yaml

from orchestrator import config as C
from orchestrator import mergegates as MG
from orchestrator.reviews import strict_verdict, verdict

HEAD, OLD = "a" * 40, "b" * 40


def L(role, v="APPROVE", sha=HEAD):
    return f"[{role}] VERDICT: {v} head={sha}"


def cfg():
    return copy.deepcopy(C.load(env={}))


def pol(chief="MSF", **over):
    p = C.merge_policy(cfg(), chief)
    p.update(over)
    return p


def snap(comments=(), reviews=(), files=(), checks=(), repo="COPUR/MasruFi_Framework"):
    return {"head": HEAD, "repo": repo, "comments": list(comments), "reviews": list(reviews), "files": list(files), "checks": list(checks)}


def com(body, author="COPUR", at="2026-12-09T10:00:00Z"):
    return {"author": author, "body": body, "at": at}


def rev(body, commit=HEAD, author="COPUR", at="2026-12-09T10:00:00Z"):
    return {"author": author, "body": body, "commit": commit, "at": at}


QUORUM = [com(L("cicd-devsecops")), com(L("business-architect")), com(L("data-architect"))]


def ev(s, p=None):
    return MG.evaluate_verdicts(s, p or pol(), strict_verdict, verdict)


# ------------------------------------------------------------------ strict verdict parser
def test_strict_verdict_parses_every_role_and_verdict():
    for token, role in [("business-architect", "business"), ("data-architect", "data"), ("application-architect", "application"),
                        ("technology-architect", "technology"), ("security-architect", "security"), ("cicd-devsecops", "cicd-devsecops")]:
        assert strict_verdict(L(token)) == (role, "APPROVE", HEAD)
    assert strict_verdict("notes\n" + L("data-architect", "REQUEST_CHANGES") + "\nmore")[1] == "REQUEST_CHANGES"


@pytest.mark.parametrize("body", ["[technology-architect] VERDICT: APPROVE", f"[technology-architect] VERDICT: APPROVE head={HEAD[:12]}",
                                  f"**[technology-architect] VERDICT: APPROVE head={HEAD}**", f"[chief-architect] VERDICT: APPROVE head={HEAD}",
                                  f"[data-architect] VERDICT: LGTM head={HEAD}", L("data-architect") + "\n" + L("business-architect"), "", None],
                         ids=["no-head", "short-sha", "bold", "unknown-role", "unknown-verdict", "two-lines", "empty", "none"])
def test_strict_verdict_rejects_loose_old_or_ambiguous_lines(body):
    assert strict_verdict(body) == (None, None, None)


def test_legacy_parser_now_knows_the_security_role():
    assert verdict("[security-architect] VERDICT: APPROVE") == ("security", "APPROVE")


# ------------------------------------------------------------------ evaluate_verdicts
def test_quorum_on_head_passes():
    r = ev(snap(QUORUM, files=["src/Main.java"]))
    assert r["ok"] is True and r["approved_roles"] == ["business", "cicd-devsecops", "data"] and r["failing"] == []
    assert r["family"] == "MSF"


def test_missing_devsecops_or_bdat_quorum_fails():
    assert ev(snap(QUORUM[1:]))["failing"] == ["required_roles"]
    assert ev(snap(QUORUM[:2]))["failing"] == ["bdat_quorum"]


def test_comment_on_an_older_head_never_counts():
    r = ev(snap([com(L("cicd-devsecops", sha=OLD))] + QUORUM[1:]))
    assert r["ok"] is False and r["ignored"] == [{"role": "cicd-devsecops", "kind": "comment", "reason": "names another commit"}]


def test_strict_review_must_sit_on_the_head_commit():
    r = ev(snap(QUORUM[1:], reviews=[rev(L("cicd-devsecops"), commit=OLD)]))
    assert r["ok"] is False and r["ignored"][0]["reason"] == "review on another commit"
    assert ev(snap(QUORUM[1:], reviews=[rev(L("cicd-devsecops"))]))["ok"] is True


def test_legacy_bracket_review_counts_only_on_the_head():
    legacy = "**[cicd-devsecops-agent] VERDICT: APPROVE** checked"
    assert ev(snap(QUORUM[1:], reviews=[rev(legacy)]))["ok"] is True
    assert ev(snap(QUORUM[1:], reviews=[rev(legacy, commit=OLD)]))["ok"] is False
    assert ev(snap(QUORUM[1:] + [com(legacy)]))["ok"] is False          # legacy text in a COMMENT never counts


def test_untrusted_author_is_ignored():
    r = ev(snap([com(L("cicd-devsecops"), author="stranger")] + QUORUM[1:]))
    assert r["ok"] is False and r["ignored"][0]["reason"] == "untrusted author"


def test_latest_verdict_per_role_wins_by_time():
    s = snap(QUORUM + [com(L("data-architect", "REJECT"), at="2026-12-09T11:00:00Z")])
    assert ev(s)["failing"] == ["bdat_quorum"] and ev(s)["not_approving"] == ["data"]
    s["comments"].append(com(L("data-architect"), at="2026-12-09T12:00:00Z"))
    assert ev(s)["ok"] is True


def test_sensitive_change_needs_security_or_technology():
    files = ["src/main/java/x/Fapi2AuthenticationFilter.java", "README.md"]
    r = ev(snap(QUORUM, files=files))
    assert r["failing"] == ["sensitive_roles"] and r["sensitive_files"] == files[:1]
    for token in ("security-architect", "technology-architect"):
        assert ev(snap(QUORUM + [com(L(token))], files=files))["ok"] is True


def test_change_request_blocks_only_when_the_family_policy_says_so():
    s = snap(QUORUM + [com(L("application-architect", "REQUEST_CHANGES"))])
    assert ev(s)["ok"] is True
    assert ev(s, pol(block_on_change_request=True))["failing"] == ["no_change_request"]


def test_require_status_demands_the_green_ci_check():
    p = pol(require_status=True)
    assert ev(snap(QUORUM), p)["failing"] == ["ci_status"]
    assert ev(snap(QUORUM, checks=[{"name": "architect-approval-on-head", "conclusion": "FAILURE"}]), p)["ok"] is False
    assert ev(snap(QUORUM, checks=[{"name": "architect-approval-on-head", "conclusion": "SUCCESS"}]), p)["ok"] is True


def test_repo_outside_the_family_fails_closed():
    assert ev(snap(QUORUM, repo="COPUR/daily-ev-news-agent"))["failing"] == ["family_repo"]


def test_sensitive_files_helper():
    assert MG.sensitive_files([".github/workflows/ci.yml", "src/app.py", "policy/den.yaml"], pol()["sensitive_patterns"]) == [
        ".github/workflows/ci.yml", "policy/den.yaml"]


# ------------------------------------------------------------------ single config loader
def test_every_family_is_enrolled_with_the_den_default_policy():
    c = cfg()
    assert set(c["merge_gate"]["families"]) == {"DEN", "CON", "OPF", "MSF", "LEND", "CBDC", "PLT", "AGAP", "FBX", "XBF"}
    for fam in c["merge_gate"]["families"]:
        p = C.merge_policy(c, fam.lower())
        assert p["family"] == fam and p["required_roles"] == ["cicd-devsecops"] and p["min_bdat"] == 2
        assert p["trusted_authors"] == ["COPUR"] and p["status_context"] == "architect-approval-on-head"


def test_loader_policy_matches_the_den_policy_file():
    den = yaml.safe_load(open(C.ROOT / "policy/den.yaml"))["approvals"]
    p = C.merge_policy(cfg(), "DEN")
    assert p["required_roles"] == den["required_roles"] and p["bdat_roles"] == den["bdat_roles"] and p["min_bdat"] == den["min_bdat"]


def test_family_of_repo_and_unknown_family():
    c = cfg()
    assert C.family_of_repo(c, "COPUR/MasruFi_Framework") == "MSF" and C.family_of_repo(c, "COPUR/unknown") is None
    with pytest.raises(C.ConfigError):
        C.merge_policy(c, "NOPE")


def test_coverage_lint_is_clean_for_the_shipped_config_and_finds_gaps():
    c = cfg()
    assert C.gate_coverage(c) == []
    c["repos"].append({"slug": "zz", "chief": "MSF", "repo": "COPUR/not-enrolled"})
    assert C.gate_coverage(c) == [{"family": "MSF", "repo": "COPUR/not-enrolled"}]


def test_family_override_is_applied():
    c = cfg()
    c["merge_gate"]["families"]["MSF"]["min_bdat"] = 3
    C._validate_merge_gate(c)
    assert C.merge_policy(c, "MSF")["min_bdat"] == 3


@pytest.mark.parametrize("mutate", [
    lambda m: m.update(trusted_authors=[]),
    lambda m: m.update(marker="no placeholder"),
    lambda m: m.update(status_context="Bad Context"),
    lambda m: m["default"].update(required_roles=["chief"]),
    lambda m: m["default"].update(required_roles=[]),
    lambda m: m["default"].update(min_bdat=0),
    lambda m: m["default"].update(min_bdat=9),
    lambda m: m["default"].update(require_status="yes"),
    lambda m: m["default"].update(sensitive_patterns=["("]),
    lambda m: m["families"].update(msf={"repos": ["COPUR/a"]}),
    lambda m: m["families"].update(NEW={"repos": []}),
    lambda m: m["families"].update(NEW={"repos": ["COPUR/b"], "colour": "red"}),
    lambda m: m["families"].update(NEW={"repos": ["not a repo"]}),
    lambda m: m["families"].update(NEW={"repos": ["COPUR/MasruFi_Framework"]}),
    lambda m: m["families"].update(NEW={"repos": ["COPUR/c"], "min_bdat": 7}),
], ids=["no-trusted-authors", "marker-without-head", "bad-status-context", "unknown-role", "no-required-roles", "min-bdat-0",
        "min-bdat-too-high", "require-status-not-bool", "bad-pattern", "lower-case-family", "family-without-repos",
        "unknown-family-key", "bad-repo-slug", "repo-in-two-families", "family-override-invalid"])
def test_merge_gate_validation_rejects_bad_config(mutate):
    c = cfg()
    mutate(c["merge_gate"])
    with pytest.raises(C.ConfigError):
        C._validate_merge_gate(c)


def test_family_merge_gate_feature_parses_scenarios():
    import pathlib
    from gherkin.parser import Parser
    from gherkin.token_scanner import TokenScanner

    feat = pathlib.Path(__file__).resolve().parents[2] / "tests/acceptance/features/plt/06_family_merge_gate.feature"
    doc = Parser().parse(TokenScanner(feat.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 2
