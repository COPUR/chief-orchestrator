"""Local deterministic DSM-6 masking quality audit (PLT-166 / UC-PLT-63 / PLT-753 / UC-PLT-753).

Zero network egress: imports NO HTTP, socket, RPC, cloud SDK, or LLM client.
Compares raw vs masked logs strictly in memory and writes counts-only audit.json
into a chmod 700 directory. Verifies live locked eval v2m SHA-256 before and after,
and runs the triple leak gate (mask.py + gitleaks + nightly extended & name-rules
scan) on audit.json or any masked output artifact.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import random
import re
import subprocess
import sys
from typing import Any, Callable, Sequence

from .mask import mask

LOCKED_EVAL_V2_SHA256 = "47c0ebdd5ea95a290222e6d092ea8c571f1e0de206409da629fcc2c97740fb45"
EXIT_OK = 0
EXIT_INPUT = 2
EXIT_EVAL = 3
EXIT_GATE = 4

EXTENDED_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{20,}")
MASK_TOKENS = ("<PLATE>", "<CARD>", "<PHONE>", "<NAME>")
NAME_MASK_TOKENS = ("<NAME>", "<OWNER>", "<PERSON>")
AUDIT_ENTITY_TYPES = ("PLATE", "CARD", "PHONE", "NAME")

# Aligned with deploy/vm/nightly-ml/nightly_prep.py live EXT rules (portable pattern syntax).
NIGHTLY_EXT_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "REPO_URL",
        re.compile(r"(?i)(?:https?://|ssh://)?(?:git@)?(?:www\.)?(?:github\.com|gitlab\.com|bitbucket\.org)[:/][^\s\"'<>()\[\]{},;]+"),
        "<REPO_URL>",
    ),
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<EMAIL>"),
    (
        "TOKEN",
        re.compile(
            r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}"
            r"|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16}"
            r"|hf_[A-Za-z0-9]{30,}|\b\d{8,10}:AA[0-9A-Za-z_-]{30,}"
            r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,})"
        ),
        "<SECRET>",
    ),
    ("HOME_ABS", re.compile(r"(?:/[Uu]sers|/home)/[^\s\"'<>()\[\]{},;]+"), "<PATH>"),
    ("HOME_REL", re.compile(r"(?<![\w/])~/[^\s\"'<>()\[\]{},;]*"), "<PATH>"),
    ("HOST", re.compile(r"(?i)\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)*\.(?:local|internal)\b"), "<HOST>"),
    ("IBAN", re.compile(r"\bTR\d{2}(?:\s?\d{4}){5}\s?\d{2}\b"), "<IBAN>"),
    ("PHONE", re.compile(r"(?:\+90|\b0)\s?5\d{2}[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}\b"), "<PHONE>"),
)

IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PLATE_RAW_RE = re.compile(r"\b\d{2}[A-Z]{1,3}\d{2,4}\b")
CARD_RAW_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
PHONE_RAW_RE = re.compile(r"(?:\+90|\b0)\s?5\d{2}[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}\b|\+?\d{10,15}\b")
FIRST_NAME_FIELD_RE = re.compile(
    r"(?i:(\b(?:first[_-]?name|given[_-]?name|full[_-]?name|customer[_-]?name|owner[_-]?name)\s*[=:]\s*))"
    r"([A-Za-z][a-z]{1,24}(?:[ \t]+[A-Z][a-z]{1,24}(?![ \t]*[=:]))?)\b"
    r"|(?i:(\bname\s*=\s*))([A-Z][a-z]{1,24}(?:[ \t]+[A-Z][a-z]{1,24}(?![ \t]*[=:]))?)\b"
)

_SAFE_RULE_ID_RE = re.compile(r"^[A-Z][A-Z0-9_-]{0,47}$")
_NON_PERSON_FIELD_VALUES = frozenset(
    {
        "true",
        "false",
        "null",
        "none",
        "unknown",
        "anonymous",
        "redacted",
        "masked",
        "ok",
        "healthy",
        "error",
        "warning",
        "info",
    }
)

NameRuleSpec = Sequence[tuple[str, str, str] | tuple[str, str] | str] | str | pathlib.Path | None


class LockedEvalMismatchError(RuntimeError):
    """Raised when locked eval v2m SHA-256 does not match the pinned checksum."""

    exit_code: int = EXIT_EVAL


class TripleGateError(RuntimeError):
    """Raised when an audited artifact fails the triple leak gate."""

    def __init__(self, message: str, *, triggered_rules: Sequence[str] = (), total_hits: int = 0, exit_code: int = EXIT_GATE):
        super().__init__(message)
        self.triggered_rules = tuple(sorted(set(triggered_rules)))
        self.total_hits = int(total_hits)
        self.exit_code = int(exit_code)


def _sanitize_rule_id(raw_id: str, fallback: str = "NAME_RULE") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw_id or "").strip()).strip("_").upper()
    if _SAFE_RULE_ID_RE.match(cleaned):
        return cleaned
    return fallback


def load_name_rules(path: str | pathlib.Path) -> list[tuple[str, str, str]]:
    """Load name_rules.json (list of [rule_id, regex, placeholder]); fail closed on missing/empty/malformed rules."""
    p = pathlib.Path(path)
    if not p.exists():
        raise ValueError("name_rules.json missing")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError("name_rules.json must be a non-empty list of [rule_id, regex, placeholder]")
    rules: list[tuple[str, str, str]] = []
    for entry in data:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            raise ValueError("malformed entry in name_rules.json")
        rule_id, pattern = entry[0], entry[1]
        placeholder = entry[2] if len(entry) >= 3 else "<NAME>"
        if not isinstance(rule_id, str) or not rule_id.strip() or not isinstance(pattern, str) or not pattern.strip():
            raise ValueError("empty rule_id or regex in name_rules.json")
        if not isinstance(placeholder, str) or not placeholder.strip():
            raise ValueError("empty placeholder in name_rules.json")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"invalid regex in name_rules.json for rule {_sanitize_rule_id(rule_id)}") from exc
        rules.append((_sanitize_rule_id(rule_id), pattern, placeholder))
    return rules


def _compile_name_rules(
    name_rules: NameRuleSpec = None,
    name_rules_patterns: Sequence[str] = (),
) -> list[tuple[str, re.Pattern[str], str]]:
    compiled: list[tuple[str, re.Pattern[str], str]] = []
    if isinstance(name_rules, (str, pathlib.Path)):
        for rule_id, pat, ph in load_name_rules(name_rules):
            compiled.append((rule_id, re.compile(pat), ph))
    elif name_rules:
        for idx, item in enumerate(name_rules, start=1):
            if isinstance(item, str):
                if item.strip():
                    compiled.append((f"NAME_RULE_{idx}", re.compile(item, re.IGNORECASE), "<NAME>"))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                rule_id = _sanitize_rule_id(str(item[0]), fallback=f"NAME_RULE_{idx}")
                pat = str(item[1])
                ph = str(item[2]) if len(item) >= 3 else "<NAME>"
                compiled.append((rule_id, re.compile(pat), ph))
            else:
                raise ValueError("malformed entry in name_rules")
    for idx, pat in enumerate(name_rules_patterns, start=1):
        if pat:
            compiled.append((f"NAME_RULE_PAT_{idx}", re.compile(pat, re.IGNORECASE), "<NAME>"))
    return compiled


def _first_name_field_matches(text: str) -> int:
    count = 0
    for m in FIRST_NAME_FIELD_RE.finditer(text):
        val = (m.group(2) or m.group(4) or "").strip()
        if val and val.lower() not in _NON_PERSON_FIELD_VALUES:
            count += 1
    return count


def _mask_first_name_fields(text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        prefix = m.group(1) if m.group(1) is not None else (m.group(3) or "")
        val = (m.group(2) if m.group(2) is not None else (m.group(4) or "")).strip()
        if not val or val.lower() in _NON_PERSON_FIELD_VALUES:
            return m.group(0)
        return f"{prefix}<NAME>"

    return FIRST_NAME_FIELD_RE.sub(_repl, text)


def _has_name_mask_token(text: str) -> bool:
    return any(tok in text for tok in NAME_MASK_TOKENS)


def _has_raw_name_signal(text: str, compiled_rules: Sequence[tuple[str, re.Pattern[str], str]]) -> bool:
    if _first_name_field_matches(text) > 0:
        return True
    return any(rx.search(text) is not None for _rid, rx, _ph in compiled_rules)


def mask_text_dsm6(
    text: str,
    *,
    name_rules: NameRuleSpec = None,
    name_rules_patterns: Sequence[str] = (),
) -> str:
    """Deterministically mask DSM-6 entities (PLATE/CARD/PHONE/NAME) and live nightly ML rules locally."""
    out = str(text) if not isinstance(text, str) else text
    compiled_rules = _compile_name_rules(name_rules, name_rules_patterns)
    for _rid, rx, ph in compiled_rules:
        out = rx.sub(ph, out)
    out = _mask_first_name_fields(out)
    out = mask(out)
    for _rid, rx, ph in NIGHTLY_EXT_RULES:
        out = rx.sub(ph, out)
    out = PLATE_RAW_RE.sub("<PLATE>", out)
    out = CARD_RAW_RE.sub("<CARD>", out)
    out = PHONE_RAW_RE.sub("<PHONE>", out)
    out = IP_RE.sub(
        lambda m: m.group(0) if m.group(0).startswith("127.") or m.group(0) == "0.0.0.0" else "<IP>",
        out,
    )
    return out


def scan_text_for_leaks(
    text: str,
    *,
    name_rules: NameRuleSpec = None,
    name_rules_patterns: Sequence[str] = (),
) -> dict[str, int]:
    """Scan text against mask.py, nightly EXT rules, DSM-6 entity patterns, and name rules. Returns counts by safe rule ID."""
    compiled_rules = _compile_name_rules(name_rules, name_rules_patterns)
    return _scan_text_with_compiled(text, compiled_rules)


def _scan_text_with_compiled(
    text: str,
    compiled_rules: Sequence[tuple[str, re.Pattern[str], str]],
) -> dict[str, int]:
    hits: dict[str, int] = {}

    def _add(rule_id: str, n: int) -> None:
        if n > 0:
            hits[rule_id] = hits.get(rule_id, 0) + n

    if mask(text) != text:
        _add("MASK_SECRET", 1)

    scrubbed = text
    for rid, rx, ph in NIGHTLY_EXT_RULES:
        found = rx.findall(scrubbed)
        if found:
            _add(rid, len(found))
            scrubbed = rx.sub(ph, scrubbed)

    ip_hits = sum(1 for m in IP_RE.finditer(scrubbed) if not (m.group(0).startswith("127.") or m.group(0) == "0.0.0.0"))
    _add("IP", ip_hits)
    _add("PLATE", len(PLATE_RAW_RE.findall(scrubbed)))
    _add("CARD", len(CARD_RAW_RE.findall(scrubbed)))
    _add("PHONE", len(PHONE_RAW_RE.findall(scrubbed)))
    _add("FIRST_NAME", _first_name_field_matches(scrubbed))

    for rid, rx, _ph in compiled_rules:
        _add(rid, len(rx.findall(text)))

    return hits


def verify_locked_eval(eval_path: str | pathlib.Path, expected_sha: str = LOCKED_EVAL_V2_SHA256) -> bool:
    p = pathlib.Path(eval_path)
    if not p.exists():
        return False
    return hashlib.sha256(p.read_bytes()).hexdigest() == expected_sha


def pair_log_files(raw_dir: str | pathlib.Path, masked_dir: str | pathlib.Path) -> tuple[list[tuple[pathlib.Path, pathlib.Path]], int]:
    """Pair raw and masked .log files by identical filename; ignore MANIFEST.json and count unpaired raw files."""
    rdir = pathlib.Path(raw_dir)
    mdir = pathlib.Path(masked_dir)
    raw_logs = {p.name: p for p in sorted(rdir.glob("*.log")) if p.is_file()}
    masked_logs = {p.name: p for p in sorted(mdir.glob("*.log")) if p.is_file() and p.name != "MANIFEST.json"}
    pairs = [(raw_logs[name], masked_logs[name]) for name in sorted(raw_logs.keys() & masked_logs.keys())]
    unpaired_raw = len(raw_logs.keys() - masked_logs.keys())
    return pairs, unpaired_raw


def sample_records(
    pairs: list[tuple[pathlib.Path, pathlib.Path]],
    *,
    seed: int = 42,
    sample_size: int = 200,
) -> list[tuple[str, str]]:
    """Deterministically sample ~sample_size (raw_line, masked_line) pairs stratified by PLATE/CARD/PHONE/NAME + random."""
    rng = random.Random(seed)
    strata: dict[str, list[tuple[str, str]]] = {t: [] for t in MASK_TOKENS}
    other: list[tuple[str, str]] = []
    for raw_p, masked_p in pairs:
        r_lines = raw_p.read_text(encoding="utf-8", errors="replace").splitlines()
        m_lines = masked_p.read_text(encoding="utf-8", errors="replace").splitlines()
        for r_ln, m_ln in zip(r_lines, m_lines):
            placed = False
            for tok in MASK_TOKENS:
                if tok == "<NAME>":
                    if _has_name_mask_token(m_ln):
                        strata[tok].append((r_ln, m_ln))
                        placed = True
                        break
                elif tok in m_ln:
                    strata[tok].append((r_ln, m_ln))
                    placed = True
                    break
            if not placed:
                other.append((r_ln, m_ln))

    per_bucket = max(1, sample_size // (len(MASK_TOKENS) + 1))
    chosen: list[tuple[str, str]] = []
    for tok in MASK_TOKENS:
        bucket = strata[tok]
        chosen.extend(rng.sample(bucket, min(len(bucket), per_bucket)))
    rem = max(0, sample_size - len(chosen))
    chosen.extend(rng.sample(other, min(len(other), rem)))
    return chosen


def _default_gitleaks(path: pathlib.Path) -> int:
    r = subprocess.run(["gitleaks", "detect", "--no-git", "--no-banner", "--source", str(path)], capture_output=True, text=True, timeout=60)
    return 0 if r.returncode == 0 else 1


def triple_gate_audit_json(
    audit_path: pathlib.Path,
    *,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
    name_rules: NameRuleSpec = None,
    name_rules_patterns: Sequence[str] = (),
    fail_closed: bool = False,
) -> dict[str, Any]:
    """Run mask.py + gitleaks + nightly extended & name-rules scan on an artifact. Counts and safe rule IDs only."""
    p = pathlib.Path(audit_path)
    text = p.read_text(encoding="utf-8")
    compiled_rules = _compile_name_rules(name_rules, name_rules_patterns)

    rule_hits: dict[str, int] = {}

    def _add(rule_id: str, n: int) -> None:
        if n > 0:
            rule_hits[rule_id] = rule_hits.get(rule_id, 0) + n

    mask_hits = 0 if mask(text) == text else 1
    _add("MASK_SECRET", mask_hits)

    scrubbed = text
    ext_hits = 0
    for rid, rx, ph in NIGHTLY_EXT_RULES:
        n = len(rx.findall(scrubbed))
        if n:
            _add(rid, n)
            ext_hits += n
            scrubbed = rx.sub(ph, scrubbed)

    ip_hits = sum(1 for m in IP_RE.finditer(scrubbed) if not (m.group(0).startswith("127.") or m.group(0) == "0.0.0.0"))
    if ip_hits:
        _add("IP", ip_hits)
        ext_hits += ip_hits

    for rid, rx in (("PLATE", PLATE_RAW_RE), ("CARD", CARD_RAW_RE), ("PHONE", PHONE_RAW_RE)):
        n = len(rx.findall(scrubbed))
        if n:
            _add(rid, n)
            ext_hits += n

    fn_field_hits = _first_name_field_matches(scrubbed)
    name_hits = fn_field_hits
    _add("FIRST_NAME", fn_field_hits)

    for rid, rx, _ph in compiled_rules:
        n = len(rx.findall(text))
        if n:
            _add(rid, n)
            name_hits += n

    gl_hits = int((gitleaks_fn or _default_gitleaks)(p))
    _add("GITLEAKS", gl_hits)

    total = mask_hits + ext_hits + name_hits + gl_hits
    triggered_rules = sorted(rule_hits.keys())
    result = {
        "ok": total == 0,
        "mask_hits": mask_hits,
        "extended_hits": ext_hits,
        "name_rule_hits": name_hits,
        "gitleaks_hits": gl_hits,
        "total_hits": total,
        "rule_hits": rule_hits,
        "triggered_rules": triggered_rules,
    }
    if fail_closed and not result["ok"]:
        raise TripleGateError(
            f"artifact failed triple leak gate (rules={','.join(triggered_rules)}, hits={total})",
            triggered_rules=triggered_rules,
            total_hits=total,
            exit_code=EXIT_GATE,
        )
    return result


def run_masking_audit(
    *,
    raw_dir: str | pathlib.Path,
    masked_dir: str | pathlib.Path,
    audit_dir: str | pathlib.Path,
    eval_path: str | pathlib.Path,
    expected_eval_sha: str = LOCKED_EVAL_V2_SHA256,
    seed: int = 42,
    sample_size: int = 200,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
    name_rules: NameRuleSpec = None,
    name_rules_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Run deterministic in-memory raw-vs-masked audit and write counts-only audit.json into chmod 700 dir."""
    if not verify_locked_eval(eval_path, expected_eval_sha):
        raise LockedEvalMismatchError("locked eval v2m SHA-256 mismatch before audit")

    compiled_rules = _compile_name_rules(name_rules, name_rules_patterns)
    pairs, unpaired_raw = pair_log_files(raw_dir, masked_dir)
    samples = sample_records(pairs, seed=seed, sample_size=sample_size)

    tp = {k: 0 for k in AUDIT_ENTITY_TYPES}
    total_masked = {k: 0 for k in AUDIT_ENTITY_TYPES}
    raw_present = {k: 0 for k in AUDIT_ENTITY_TYPES}
    real_pii_leaks = 0
    leak_counts_by_rule: dict[str, int] = {}

    for raw_ln, masked_ln in samples:
        has_raw_plate = PLATE_RAW_RE.search(raw_ln) is not None
        has_raw_card = CARD_RAW_RE.search(raw_ln) is not None
        has_raw_phone = PHONE_RAW_RE.search(raw_ln) is not None
        has_raw_name = _has_raw_name_signal(raw_ln, compiled_rules)

        if has_raw_plate:
            raw_present["PLATE"] += 1
        if has_raw_card:
            raw_present["CARD"] += 1
        if has_raw_phone:
            raw_present["PHONE"] += 1
        if has_raw_name:
            raw_present["NAME"] += 1

        if "<PLATE>" in masked_ln:
            total_masked["PLATE"] += 1
            if has_raw_plate:
                tp["PLATE"] += 1
        if "<CARD>" in masked_ln:
            total_masked["CARD"] += 1
            if has_raw_card:
                tp["CARD"] += 1
        if "<PHONE>" in masked_ln:
            total_masked["PHONE"] += 1
            if has_raw_phone:
                tp["PHONE"] += 1
        if _has_name_mask_token(masked_ln):
            total_masked["NAME"] += 1
            if has_raw_name:
                tp["NAME"] += 1

        line_leaks = _scan_text_with_compiled(masked_ln, compiled_rules)
        if line_leaks:
            real_pii_leaks += 1
            for rid, cnt in line_leaks.items():
                leak_counts_by_rule[rid] = leak_counts_by_rule.get(rid, 0) + cnt

    precision = {
        k: round(tp[k] / total_masked[k], 4) if total_masked[k] > 0 else 1.0
        for k in AUDIT_ENTITY_TYPES
    }
    recall = {
        k: round(tp[k] / raw_present[k], 4) if raw_present[k] > 0 else 1.0
        for k in AUDIT_ENTITY_TYPES
    }
    recommendation = "quarantine" if real_pii_leaks > 0 else "fix the masker"

    if not verify_locked_eval(eval_path, expected_eval_sha):
        raise LockedEvalMismatchError("locked eval v2m SHA-256 mismatch after audit")

    out_dir = pathlib.Path(audit_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    audit_file = out_dir / "audit.json"

    result = {
        "seed": seed,
        "paired_files": len(pairs),
        "unpaired_raw_files": unpaired_raw,
        "sampled_records": len(samples),
        "masked_counts": total_masked,
        "precision": precision,
        "recall": recall,
        "real_pii_leak_count": real_pii_leaks,
        "leak_counts_by_rule": dict(sorted(leak_counts_by_rule.items())),
        "recommendation": recommendation,
        "locked_eval_verified": True,
    }
    audit_file.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    gate = triple_gate_audit_json(
        audit_file,
        gitleaks_fn=gitleaks_fn,
        name_rules=name_rules,
        name_rules_patterns=name_rules_patterns,
    )
    if not gate["ok"]:
        audit_file.unlink(missing_ok=True)
        rules = ",".join(gate["triggered_rules"])
        raise TripleGateError(
            f"audit.json failed triple leak gate (rules={rules}, hits={gate['total_hits']})",
            triggered_rules=gate["triggered_rules"],
            total_hits=gate["total_hits"],
            exit_code=EXIT_GATE,
        )
    result["triple_gate"] = gate
    audit_file.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """Deterministic CLI for DSM-6 masking audit and artifact triple leak gate (safe rule IDs only)."""
    ap = argparse.ArgumentParser(description="Zero-egress DSM-6 masking audit and triple leak gate")
    ap.add_argument("--scan-artifact", help="Scan a single output artifact with the triple leak gate")
    ap.add_argument("--raw-dir", help="Directory containing raw .log files")
    ap.add_argument("--masked-dir", help="Directory containing masked .log files")
    ap.add_argument("--audit-dir", help="Output directory for counts-only audit.json")
    ap.add_argument("--eval-path", help="Locked eval v2m jsonl path")
    ap.add_argument("--expected-eval-sha", default=LOCKED_EVAL_V2_SHA256)
    ap.add_argument("--name-rules", help="Path to name_rules.json")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--sample-size", type=int, default=200)
    ap.add_argument("--skip-gitleaks", action="store_true", help="Skip external gitleaks binary (for unit/offline runs)")
    args = ap.parse_args(argv)

    gl_fn = (lambda _p: 0) if args.skip_gitleaks else None
    try:
        if args.scan_artifact:
            gate = triple_gate_audit_json(
                pathlib.Path(args.scan_artifact),
                gitleaks_fn=gl_fn,
                name_rules=args.name_rules,
                fail_closed=True,
            )
            print(json.dumps(gate, sort_keys=True))
            return EXIT_OK

        if not (args.raw_dir and args.masked_dir and args.audit_dir and args.eval_path):
            print("AUDIT_INPUT_ERROR missing required arguments", file=sys.stderr)
            return EXIT_INPUT

        res = run_masking_audit(
            raw_dir=args.raw_dir,
            masked_dir=args.masked_dir,
            audit_dir=args.audit_dir,
            eval_path=args.eval_path,
            expected_eval_sha=args.expected_eval_sha,
            seed=args.seed,
            sample_size=args.sample_size,
            gitleaks_fn=gl_fn,
            name_rules=args.name_rules,
        )
        print(json.dumps(res, sort_keys=True))
        return EXIT_OK
    except LockedEvalMismatchError as exc:
        print(f"LOCKED_EVAL_MISMATCH exit_code={exc.exit_code}", file=sys.stderr)
        return exc.exit_code
    except TripleGateError as exc:
        rules = ",".join(exc.triggered_rules)
        print(f"TRIPLE_GATE_ABORT exit_code={exc.exit_code} rules={rules} total_hits={exc.total_hits}", file=sys.stderr)
        return exc.exit_code
    except ValueError as exc:
        print(f"AUDIT_INPUT_ERROR {exc}", file=sys.stderr)
        return EXIT_INPUT


if __name__ == "__main__":
    sys.exit(main())
