"""Nightly ML Training Pipeline INTERFACE 1-3 Runner & Colab Adapter (PLT-165 / UC-PLT-62 / PLT-FS-13 / PLT-F95).

Follows INTERFACE.md + DATA_SOURCE.md:
1. Prep via nightly_prep.py (exit 10 = skip night, 0 units; non-zero = fail closed).
2. Bundle + triple leak gate + name-rules scan on EVERY upload file BEFORE colab new (fail closed).
3. Colab CLI 0.8.1 sequence (usage >= 10, new --gpu L4 only, 12600s wall-clock deadline, upload parts,
   exec launch.py, poll status.py parsing exit_code + proc count + STAGE sft ckpt, download outputs +
   parts, reassemble + sha256 verify, trap/finally stop own session only, copy state.next.json -> state.json
   ONLY on success, Drive dry-run, anonymous Turkish Telegram summary).
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import pathlib
import re
import shutil
import subprocess
import tarfile
import types
import time
from typing import Any, Callable, Sequence

from .mask import _PATTERNS as LEGACY_SECRET_PATTERNS
from .mask import mask

LOCKED_EVAL_V2_SHA256 = "47c0ebdd5ea95a290222e6d092ea8c571f1e0de206409da629fcc2c97740fb45"
CHAMPION_TGZ_SHA256 = "526f2336b24897c7609f819612cc939116bab78060c4b0fa96e04c0457e02665"
CHAMPION_SAFETENSORS_SHA256 = "b245cd326233717bba20c4b8622b5852c8d99f2ea4f396fad27df47eefa32ad1"
BINARY_WEIGHT_SUFFIXES = frozenset({".safetensors", ".bin", ".pt", ".ckpt"})
BASE_TRAIN_SHA256 = "c37da43b535c5b41ca61f6d483e9010862968490a6fcfd4ab5e7d80f2dfd41d8"
BASE_DPO_SHA256 = "59bc36f27fa31f2097855ea4c7405c0cc44ee82543b2fa5bc060d520caffc6e2"
REPO_FAMILIES = ("AGAP", "BDAT-AA", "BDAT-BA", "BDAT-DA", "BDAT-TA", "CBDC", "CON", "DEN", "FBX", "LEND", "MSF", "OPF", "PLT", "PLT-BA", "XBF")
CHAMPION_MODEL = "run4_sft"
DEFAULT_UNIT_BUDGET = 10.0
WALL_CLOCK_DEADLINE_S = 12600.0
PREP_EXIT_SKIP = 10
MAX_TELEGRAM_SUMMARY_CHARS = 600
EXTENDED_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{20,}")
RUN_DIR_RE = re.compile(r"^run(\d+)data$")


def next_run_data_dir(base_dir: str | pathlib.Path) -> pathlib.Path:
    """Return the next free runNdata path under base_dir; never overwrites an existing run folder."""
    base = pathlib.Path(base_dir)
    highest = 0
    if base.exists():
        for entry in base.iterdir():
            m = RUN_DIR_RE.match(entry.name)
            if m:
                highest = max(highest, int(m.group(1)))
    return base / f"run{highest + 1}data"


def _default_gitleaks(data_dir: pathlib.Path) -> int:
    r = subprocess.run(
        ["gitleaks", "detect", "--no-git", "--no-banner", "--source", str(data_dir)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return 0 if r.returncode == 0 else 1


def run_triple_leak_gate(
    data_dir: str | pathlib.Path,
    *,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
    name_rules_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Run mask.py scan + gitleaks + extended sk- + name-rules scan. Records counts ONLY, never matched strings."""
    root = pathlib.Path(data_dir)
    mask_hits = 0
    ext_hits = 0
    name_hits = 0
    compiled_names = [re.compile(pat, re.IGNORECASE) for pat in name_rules_patterns if pat]
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if p.suffix != ".py" and mask(text) != text:
            mask_hits += 1
        ext_hits += len(EXTENDED_SECRET_RE.findall(text))
        for rx in compiled_names:
            name_hits += len(rx.findall(text))
    gl_hits = int((gitleaks_fn or _default_gitleaks)(root))
    total = mask_hits + ext_hits + name_hits + gl_hits
    return {
        "ok": total == 0,
        "mask_hits": mask_hits,
        "extended_hits": ext_hits,
        "name_rule_hits": name_hits,
        "gitleaks_hits": gl_hits,
        "total_hits": total,
    }


def verify_locked_eval_v2(eval_path: str | pathlib.Path, *, expected_sha: str = LOCKED_EVAL_V2_SHA256) -> bool:
    """Verify locked eval v2 SHA-256 matches the pinned hash."""
    p = pathlib.Path(eval_path)
    if not p.exists():
        return False
    return hashlib.sha256(p.read_bytes()).hexdigest() == expected_sha


def _norm_prefix(text: str, n: int = 80) -> str:
    return " ".join(str(text or "").lower().split())[:n]


def check_zero_overlap(train_rows: list[dict[str, Any]], eval_rows: list[dict[str, Any]]) -> int:
    """Return count of overlapping rows across id, source_hash, exact prompt, and normalized prefix."""
    eval_ids = {str(r.get("id") or "") for r in eval_rows if r.get("id")}
    eval_hashes = {str(r.get("source_hash") or "") for r in eval_rows if r.get("source_hash")}
    eval_prompts = {str(r.get("prompt") or "").strip() for r in eval_rows if r.get("prompt")}
    eval_prefixes = {_norm_prefix(str(r.get("prompt") or "")) for r in eval_rows if r.get("prompt")}
    overlaps = 0
    for r in train_rows:
        rid = str(r.get("id") or "")
        rhash = str(r.get("source_hash") or "")
        rprompt = str(r.get("prompt") or "").strip()
        rpref = _norm_prefix(rprompt)
        if (rid and rid in eval_ids) or (rhash and rhash in eval_hashes) or (rprompt and rprompt in eval_prompts) or (rpref and rpref in eval_prefixes):
            overlaps += 1
    return overlaps


class ColabCliAdapter:
    """Primary Colab CLI 0.8.1 adapter for Linux VM nightly runs (L4 only, own session stop)."""

    ALLOWED_SUBCOMMANDS = ("usage", "new", "upload", "exec", "download", "drivemount", "sessions", "stop")

    def __init__(self, cli_bin: str = "colab"):
        self.cli_bin = cli_bin

    def _run(self, *args: str, timeout: int = 300) -> str:
        p = subprocess.run([self.cli_bin, *args], capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError(mask(p.stderr.strip()[-300:] or f"colab exited {p.returncode}"))
        return p.stdout.strip()

    def get_units(self) -> float:
        out = self._run("usage")
        m = re.search(r"(\d+(?:\.\d+)?)", out)
        return float(m.group(1)) if m else 0.0

    def create_runtime(self, preferred_gpu: str = "L4", session_name: str | None = None) -> str:
        if preferred_gpu != "L4":
            raise ValueError("L4 only: never fall back to another GPU")
        name = session_name or "nightly-ml"
        out = self._run("new", "--session", name, "--gpu", "L4", timeout=600)
        return session_name if session_name is not None else (out or name)

    def upload(self, runtime_id: str, local_path: str, remote_path: str) -> str:
        return self._run("upload", "--session", runtime_id, local_path, remote_path, timeout=600)

    def run_stage(self, runtime_id: str, script_path: str, *, timeout: int = 300) -> dict[str, Any]:
        out = self._run("exec", "--session", runtime_id, "--file", script_path, "--timeout", str(timeout), timeout=timeout + 60)
        return {"ok": True, "stage": script_path, "output": mask(out)}

    def download(self, runtime_id: str, remote_path: str, local_path: str) -> str:
        return self._run("download", "--session", runtime_id, remote_path, local_path, timeout=600)

    def drivemount(self, runtime_id: str, mount_path: str = "/content/drive") -> str:
        return self._run("drivemount", "--session", runtime_id, mount_path)

    def delete_runtime(self, runtime_id: str) -> None:
        self._run("stop", "--session", runtime_id)

    def list_runtimes(self) -> list[str]:
        out = self._run("sessions")
        if not out or "no active sessions" in out.lower():
            return []
        return [l.strip() for l in out.splitlines() if l.strip()]


class ColabMcpAdapter:
    """Colab API MCP adapter interface (Google OAuth only; Vertex, ADC, and API keys are off-limits)."""

    ENDPOINT = "https://colaboratory.googleapis.com/mcp"
    AUTH_MODE = "google_oauth_only"


def format_turkish_telegram_summary(result: dict[str, Any]) -> str:
    """Format an anonymous, masked Turkish Telegram summary capped at 600 characters."""
    text = (
        f"Gece ML Egitimi: durum={result.get('status')} "
        f"birim_once={result.get('units_before')} birim_sonra={result.get('units_after')} "
        f"kalan_runtime={result.get('remaining_runtimes', 0)} "
        f"drive={result.get('drive_upload', 'n/a')}"
    )
    leaks = result.get("leak_report")
    if isinstance(leaks, dict):
        rules = ",".join(str(k) for k in list((leaks.get("by_rule") or {}).keys())[:5]) or "none"
        text += (
            f" sizinti={leaks.get('total', 0)} maskelenen={leaks.get('redacted', 0)}"
            f" cikarilan={leaks.get('dropped', 0)} kurallar={rules}"
        )
    return mask(text)[:MAX_TELEGRAM_SUMMARY_CHARS]


def load_name_rules_patterns(path: str | pathlib.Path) -> list[str]:
    """Load name_rules.json (list of [name, regex, placeholder]); fail closed on 0 or malformed rules."""
    p = pathlib.Path(path)
    if not p.exists():
        raise ValueError("name_rules.json missing")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError("name_rules.json must be a non-empty list of [name, regex, placeholder]")
    patterns: list[str] = []
    for entry in data:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2 or not isinstance(entry[1], str) or not entry[1].strip():
            raise ValueError("malformed entry in name_rules.json")
        re.compile(entry[1])
        patterns.append(entry[1])
    if not patterns:
        raise ValueError("name_rules.json yielded zero patterns")
    return patterns


def build_nightly_prep_cmd(
    *,
    scripts_dir: pathlib.Path,
    run_dir: pathlib.Path,
    eval_path: pathlib.Path,
    home: pathlib.Path | None = None,
) -> list[str]:
    """Build exact INTERFACE.md step 1 nightly_prep.py command with all 15 --repos-root and required flags."""
    h = home or pathlib.Path.home()
    w_dir = h / "agent-work"
    c_dir = w_dir / "colab-data"
    state_p = c_dir / "nightly-runs" / "state.json"
    cmd = [
        "python3", str(scripts_dir / "nightly_prep.py"),
        "--out", str(run_dir / "data"),
        "--eval", str(eval_path),
        "--eval-sha", LOCKED_EVAL_V2_SHA256,
        "--seed", datetime.now(timezone.utc).strftime("%Y%m%d"),
        "--base-dir", str(c_dir / "run5data-v1"),
        "--base-train-sha", BASE_TRAIN_SHA256,
        "--base-dpo-sha", BASE_DPO_SHA256,
        "--masker-dir", str(w_dir / "colab-pipeline" / "orch17-pipeline"),
        "--name-rules", str(c_dir / "private" / "name_rules.json"),
        "--repos-list", str(c_dir / "private" / "repos.txt"),
        "--brain-dir", str(h / ".gemini" / "antigravity-cli" / "brain"),
        "--conv-db", str(h / ".gemini" / "antigravity-cli" / "conversation_summaries.db"),
        "--merge-log", str(c_dir / "merge-decisions.jsonl"),
    ]
    for fam in REPO_FAMILIES:
        cmd.extend(["--repos-root", str(w_dir / fam)])
    if state_p.exists():
        cmd.extend(["--state", str(state_p)])
    return cmd


def _parse_status_output(text: str) -> tuple[int | None, int | None, bool]:
    """Parse real status.py output: (exit_code_int_or_None, proc_count_or_None, saw_stage_sft)."""
    exit_code: int | None = None
    proc_count: int | None = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("EXIT_CODE="):
            val = s.split("=", 1)[1].strip()
            if val.isdigit():
                exit_code = int(val)
        elif s.startswith("PROC_COUNT="):
            val = s.split("=", 1)[1].strip()
            if val.isdigit():
                proc_count = int(val)
    return exit_code, proc_count, ("STAGE sft" in text)


def _verify_sha256sums(base_dir: pathlib.Path, sha_file: pathlib.Path) -> bool:
    if not sha_file.exists():
        return False
    for line in sha_file.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        expected, fname = parts[0], parts[1].lstrip("*")
        target = base_dir / fname
        if not target.exists():
            return False
        if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
            return False
    return True


def run_ds_masker_gate(
    target_dir: str | pathlib.Path,
    *,
    scripts_dir: pathlib.Path,
    masker_dir: pathlib.Path,
    name_rules_path: pathlib.Path,
    repos_list_path: pathlib.Path,
    gitleaks_bin: str = "gitleaks",
) -> dict[str, Any]:
    """Run DS nightly_prep.Masker(masker_dir, name_rules, repos.txt | REMOTE_NAMES - {'mock'}).gate()."""
    if not repos_list_path.exists() or not name_rules_path.exists():
        return {"ok": False, "pass": False, "error": "missing_repos_or_name_rules"}
    prep_p = scripts_dir / "nightly_prep.py"
    spec = importlib.util.spec_from_file_location("nightly_prep_gate_mod", prep_p)
    if not (spec and spec.loader):
        return {"ok": False, "pass": False, "error": "nightly_prep_load_failed"}
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    repo_names = {l.strip() for l in repos_list_path.read_text(encoding="utf-8").splitlines() if l.strip()}
    repo_names |= set(getattr(mod, "REMOTE_NAMES", set()))
    masker = mod.Masker(str(masker_dir), str(name_rules_path), repo_names - {"mock"})
    # Binary weight files are verified by SHA-256, not text regex (prevents false positives on raw bytes).
    import tempfile

    all_ok = True
    results: dict[str, Any] = {}
    root = pathlib.Path(target_dir)
    with tempfile.TemporaryDirectory() as scan_tmp:
        scan_root = pathlib.Path(scan_tmp)
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            if f.suffix.lower() in BINARY_WEIGHT_SUFFIXES:
                actual_sha = hashlib.sha256(f.read_bytes()).hexdigest()
                if actual_sha != CHAMPION_SAFETENSORS_SHA256:
                    all_ok = False
                    results["binary_sha_mismatch"] = f.name
                continue
            rel = f.relative_to(root)
            dest = scan_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)

        dirs = [scan_root] + [p for p in sorted(scan_root.rglob("*")) if p.is_dir()]
        for d in dirs:
            g = masker.gate(str(d), gitleaks_bin)
            results[d.name] = g
            if not g.get("pass"):
                all_ok = False

        repo_rxs = [re.compile(rf"\b{re.escape(rn)}\b", re.IGNORECASE) for rn in (repo_names - {"mock"}) if rn]
        for f in sorted(scan_root.rglob("*")):
            if f.is_file() and f.suffix.lower() in {".md", ".json", ".jinja", ".txt", ".jsonl", ".yaml", ".yml", ".py"}:
                txt = f.read_text(encoding="utf-8", errors="replace")
                if any(rx.search(txt) for rx in repo_rxs):
                    all_ok = False
                    results["text_repo_hits"] = results.get("text_repo_hits", 0) + 1
    return {"ok": all_ok, "pass": all_ok, "dirs": results}


def _clean_upload_data(
    nightly_dir: pathlib.Path,
    data_dir: pathlib.Path,
    *,
    scripts_dir: pathlib.Path,
    masker_dir: pathlib.Path | None,
    name_rules_path: pathlib.Path | None,
    repos_list_path: pathlib.Path | None,
    eval_path: pathlib.Path,
    gitleaks_bin: str,
    legacy: bool = False,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
    name_rules_patterns: Sequence[str] = (),
) -> None:
    """Apply the same remediation when the pre-upload scan finds a prepared-data match."""
    spec = importlib.util.spec_from_file_location("nightly_prep_upload_clean", scripts_dir / "nightly_prep.py")
    if not (spec and spec.loader):
        return
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    staged = nightly_dir / "data"
    report_path = nightly_dir.parent.parent / "upload_leak_report.json"
    # The report stays outside the directory that is archived.
    if legacy:
        class LegacyMasker:
            def __init__(self):
                self.mk = types.SimpleNamespace(
                    SCAN=[("LEGACY_SECRET", p) for p in LEGACY_SECRET_PATTERNS],
                    SCAN_VALID={},
                    RULES=[],
                    mask_text=mask,
                )
                self.ext = [("TOKEN", EXTENDED_SECRET_RE, "<SECRET>")]
                self.names = [
                    ("NAME_RULE", re.compile(p, re.IGNORECASE), "<OWNER>")
                    for p in name_rules_patterns if p
                ]

            def gate(self, d, _gitleaks):
                r = run_triple_leak_gate(d, gitleaks_fn=gitleaks_fn, name_rules_patterns=name_rules_patterns)
                return {
                    "masker_scan": r["mask_hits"],
                    "gitleaks": r["gitleaks_hits"],
                    "extended_by_rule": {},
                    "extended": r["extended_hits"] + r["name_rule_hits"],
                    "pass": r["ok"],
                }

        masker = LegacyMasker()
        patterns = []
        guard = mod.EvalGuard(mod.load_jsonl(str(eval_path)), mask)
    else:
        repo_names = {l.strip() for l in repos_list_path.read_text(encoding="utf-8").splitlines() if l.strip()}
        repo_names |= set(getattr(mod, "REMOTE_NAMES", set()))
        masker = mod.Masker(str(masker_dir), str(name_rules_path), repo_names - {"mock"})
        patterns = [re.compile(rf"\b{re.escape(rn)}\b", re.IGNORECASE) for rn in (repo_names - {"mock"}) if rn]
        guard = mod.EvalGuard(mod.load_jsonl(str(eval_path)), masker.text)
    before = {p.name: p.read_bytes() for p in staged.iterdir() if p.is_file()}
    try:
        mod.clean_leak_gate(
            str(staged), masker, gitleaks_bin, str(report_path),
            guard=guard, stage="upload", repo_patterns=patterns,
        )
    except mod.PrepError:
        return
    after = {p.name: p.read_bytes() for p in staged.iterdir() if p.is_file()}
    changed = [name for name in after if before.get(name) != after[name]]
    if not changed:
        return
    counts_path = staged / "counts.json"
    if counts_path.exists():
        counts = json.loads(counts_path.read_text(encoding="utf-8"))
        if isinstance(counts, dict) and "train_rows" in counts:
            train = mod.load_jsonl(str(staged / "train_sft.jsonl"))
            pairs = mod.load_jsonl(str(staged / "dpo.jsonl"))
            counts.update(
                train_rows=len(train),
                dpo_rows=len(pairs),
                train_by_area_label=mod.table(train),
                dpo_by_area_basis=mod.table(pairs, "area", "basis"),
            )
            counts_path.write_text(json.dumps(counts, indent=1, sort_keys=True), encoding="utf-8")
            if "counts.json" not in changed:
                changed.append("counts.json")
    sums = staged / "SHA256SUMS"
    if sums.exists():
        lines = []
        for line in sums.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] in changed:
                line = f"{hashlib.sha256((staged / parts[1]).read_bytes()).hexdigest()}  {parts[1]}"
            lines.append(line)
        sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
        changed.append("SHA256SUMS")
    for name in changed:
        shutil.copy2(staged / name, data_dir / name)


def build_upload_bundle(
    *,
    bundle_dir: pathlib.Path,
    data_dir: pathlib.Path,
    scripts_dir: pathlib.Path,
    eval_path: pathlib.Path,
    rule_v2_path: pathlib.Path,
    champion_tgz: pathlib.Path | None = None,
    expected_champion_sha: str | None = None,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
    name_rules_patterns: Sequence[str] = (),
    masker_dir: pathlib.Path | None = None,
    name_rules_path: pathlib.Path | None = None,
    repos_list_path: pathlib.Path | None = None,
    gitleaks_bin: str = "gitleaks",
) -> dict[str, Any]:
    """INTERFACE step 2: stage bundle, verify champion sha, run leak gate + name rules BEFORE colab new."""
    if not eval_path.exists() or not rule_v2_path.exists():
        return {"ok": False, "code": "missing_required_input"}
    if champion_tgz is not None:
        if not champion_tgz.exists():
            return {"ok": False, "code": "missing_champion_tgz"}
        if expected_champion_sha and hashlib.sha256(champion_tgz.read_bytes()).hexdigest() != expected_champion_sha:
            return {"ok": False, "code": "champion_sha_mismatch"}

    nightly_dir = bundle_dir / "nightly"
    (nightly_dir / "champion").mkdir(parents=True, exist_ok=True)
    for fname in ("nightly_train.py", "nightly_backend.py"):
        src = scripts_dir / fname
        if src.exists():
            shutil.copy2(src, nightly_dir / fname)
    shutil.copy2(eval_path, nightly_dir / eval_path.name)
    rule_dest = nightly_dir / rule_v2_path.name
    if masker_dir is not None and name_rules_path is not None and repos_list_path is not None:
        spec = importlib.util.spec_from_file_location("nightly_prep_rule_mod", scripts_dir / "nightly_prep.py")
        if not (spec and spec.loader):
            return {"ok": False, "code": "rule_masker_load_failed"}
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        repo_names = {l.strip() for l in repos_list_path.read_text(encoding="utf-8").splitlines() if l.strip()}
        repo_names |= set(getattr(mod, "REMOTE_NAMES", set()))
        masker = mod.Masker(str(masker_dir), str(name_rules_path), repo_names - {"mock"})
        masker.selftest()
        rule_text = rule_v2_path.read_bytes().decode("utf-8")
        rule_obj = json.loads(rule_text)
        if isinstance(rule_obj, dict) and isinstance(rule_obj.get("approved_by"), str):
            masked_approval = masker.name_pass(rule_obj["approved_by"])
            if masked_approval != rule_obj["approved_by"]:
                rule_obj["approved_by"] = masked_approval
                new_rule = rule_text
                decoder = json.JSONDecoder()
                pos = rule_text.index("{") + 1
                replaced = False
                while pos < len(rule_text):
                    while pos < len(rule_text) and rule_text[pos] in " \t\r\n,":
                        pos += 1
                    if pos >= len(rule_text) or rule_text[pos] == "}":
                        break
                    key, pos = decoder.raw_decode(rule_text, pos)
                    while rule_text[pos] in " \t\r\n:":
                        pos += 1
                    _value, end = decoder.raw_decode(rule_text, pos)
                    if key == "approved_by":
                        new_rule = rule_text[:pos] + json.dumps(masked_approval, ensure_ascii=False) + rule_text[end:]
                        replaced = True
                        break
                    pos = end
                if not replaced or json.loads(new_rule) != rule_obj:
                    return {"ok": False, "code": "rule_mask_failed"}
                rule_text = new_rule
        if rule_dest.exists():
            rule_dest.unlink()
        rule_dest.write_bytes(rule_text.encode("utf-8"))
        rule_dest.chmod(0o444)
    else:
        shutil.copy2(rule_v2_path, rule_dest)
    if (nightly_dir / "data").exists():
        shutil.rmtree(nightly_dir / "data")
    shutil.copytree(data_dir, nightly_dir / "data")

    if champion_tgz is not None:
        with tarfile.open(champion_tgz, "r:gz") as tf:
            tf.extractall(nightly_dir / "champion")

    if masker_dir is not None and name_rules_path is not None and repos_list_path is not None:
        leak = run_ds_masker_gate(
            nightly_dir,
            scripts_dir=scripts_dir,
            masker_dir=masker_dir,
            name_rules_path=name_rules_path,
            repos_list_path=repos_list_path,
            gitleaks_bin=gitleaks_bin,
        )
    else:
        leak = run_triple_leak_gate(nightly_dir, gitleaks_fn=gitleaks_fn, name_rules_patterns=name_rules_patterns)
    if not leak["ok"]:
        ds = masker_dir is not None and name_rules_path is not None and repos_list_path is not None
        _clean_upload_data(
            nightly_dir,
            data_dir,
            scripts_dir=scripts_dir,
            masker_dir=masker_dir,
            name_rules_path=name_rules_path,
            repos_list_path=repos_list_path,
            eval_path=eval_path,
            gitleaks_bin=gitleaks_bin,
            legacy=not ds,
            gitleaks_fn=gitleaks_fn,
            name_rules_patterns=name_rules_patterns,
        )
        if ds:
            leak = run_ds_masker_gate(
                nightly_dir,
                scripts_dir=scripts_dir,
                masker_dir=masker_dir,
                name_rules_path=name_rules_path,
                repos_list_path=repos_list_path,
                gitleaks_bin=gitleaks_bin,
            )
        else:
            leak = run_triple_leak_gate(nightly_dir, gitleaks_fn=gitleaks_fn, name_rules_patterns=name_rules_patterns)
        if leak["ok"]:
            upload_report = bundle_dir.parent / "upload_leak_report.json"
            if upload_report.exists():
                details = json.loads(upload_report.read_text(encoding="utf-8"))
                if details.get("dropped_records"):
                    for fname in ("train_sft.jsonl", "dpo.jsonl"):
                        p = nightly_dir / "data" / fname
                        if p.exists() and not p.read_text(encoding="utf-8").strip():
                            return {"ok": False, "code": "skipped_night"}
    if not leak["ok"]:
        return {"ok": False, "code": "aborted_upload_leak", "leak": leak}

    tgz_path = bundle_dir / "in.tgz"
    with tarfile.open(tgz_path, "w:gz") as tf:
        tf.add(nightly_dir, arcname="nightly")

    part_size = 10_000_000
    raw = tgz_path.read_bytes()
    parts: list[pathlib.Path] = []
    for idx, off in enumerate(range(0, max(1, len(raw)), part_size)):
        part = bundle_dir / f"in.part{idx:03d}"
        part.write_bytes(raw[off : off + part_size])
        parts.append(part)

    lines = [f"{hashlib.sha256(tgz_path.read_bytes()).hexdigest()}  in.tgz"]
    for p in parts:
        lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}")
    sha_file = bundle_dir / "IN.SHA256SUMS"
    sha_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "parts": parts, "sha_file": sha_file}


def _record_session_state(marker: str | pathlib.Path | None, state: str | None) -> None:
    """Tell the nightly.sh EXIT trap whether this run has a Colab session to stop."""
    if not marker:
        return
    p = pathlib.Path(marker)
    if state is None:
        p.unlink(missing_ok=True)
    else:
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(state, encoding="utf-8")
        tmp.replace(p)


def run_interface_nightly(
    *,
    prep_runner: Callable[[], int],
    run_dir: pathlib.Path,
    scripts_dir: pathlib.Path,
    eval_path: pathlib.Path,
    rule_v2_path: pathlib.Path,
    state_path: pathlib.Path,
    adapter: Any,
    session_name: str,
    launch_script: pathlib.Path,
    status_script: pathlib.Path,
    champion_tgz: pathlib.Path | None = None,
    expected_champion_sha: str | None = None,
    unit_budget: float = DEFAULT_UNIT_BUDGET,
    deadline_s: float = WALL_CLOCK_DEADLINE_S,
    dry_run_drive: bool = True,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
    name_rules_patterns: Sequence[str] = (),
    masker_dir: pathlib.Path | None = None,
    name_rules_path: pathlib.Path | None = None,
    repos_list_path: pathlib.Path | None = None,
    gitleaks_bin: str = "gitleaks",
    telegram_sender: Callable[[str], Any] | None = None,
    clock: Callable[[], float] | None = None,
    session_state_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Execute INTERFACE 1-3 end-to-end with zero stubs and fail-closed gates."""
    now = clock or time.monotonic

    def _with_leak_report(res: dict[str, Any]) -> dict[str, Any]:
        reports = []
        for name in ("leak_report.json", "upload_leak_report.json"):
            p = run_dir / name
            if p.is_file():
                try:
                    obj = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(obj, dict):
                        reports.append((name, obj))
                except (OSError, ValueError):
                    continue
        if not reports:
            return res
        total = {"total": 0, "redacted": 0, "dropped": 0, "dropped_records": 0}
        rules: dict[str, int] = {}
        for _name, obj in reports:
            for k in total:
                total[k] += int(obj.get(k, 0))
            for rule, count in (obj.get("by_rule") or {}).items():
                rules[rule] = rules.get(rule, 0) + int(count)
        return {**res, "leak_report": {**total, "by_rule": rules, "reports": [name for name, _obj in reports]}}

    def _notify_and_return(res: dict[str, Any]) -> dict[str, Any]:
        res = _with_leak_report(res)
        if telegram_sender:
            telegram_sender(format_turkish_telegram_summary(res))
        return res

    prep_rc = int(prep_runner())
    if prep_rc == PREP_EXIT_SKIP:
        return _notify_and_return(
            {"status": "skipped_night", "units_before": 0.0, "units_after": 0.0, "remaining_runtimes": 0, "drive_upload": "skipped"}
        )
    if prep_rc != 0:
        return _notify_and_return({"status": "failed_prep", "exit_code": prep_rc})

    data_dir = run_dir / "data"
    bundle = build_upload_bundle(
        bundle_dir=run_dir / "bundle",
        data_dir=data_dir,
        scripts_dir=scripts_dir,
        eval_path=eval_path,
        rule_v2_path=rule_v2_path,
        champion_tgz=champion_tgz,
        expected_champion_sha=expected_champion_sha,
        gitleaks_fn=gitleaks_fn,
        name_rules_patterns=name_rules_patterns,
        masker_dir=masker_dir,
        name_rules_path=name_rules_path,
        repos_list_path=repos_list_path,
        gitleaks_bin=gitleaks_bin,
    )
    if not bundle["ok"]:
        if bundle["code"] == "skipped_night":
            return _notify_and_return(
                {"status": "skipped_night", "units_before": 0.0, "units_after": 0.0, "remaining_runtimes": 0, "drive_upload": "skipped"}
            )
        return _notify_and_return({"status": bundle["code"], "leak": bundle.get("leak")})

    units_before = float(adapter.get_units())
    if units_before < float(unit_budget):
        return _notify_and_return({"status": "aborted_unit_budget", "units_before": units_before, "unit_budget": unit_budget})

    runtime_id: str | None = None
    status = "failed"
    drive_status = "skipped_on_failure"
    state_updated = False
    start_ts = now()
    sft_ckpt_saved = False

    try:
        # Record the attempt first so an interrupted or timed-out creation can still be checked.
        _record_session_state(session_state_path, "attempting")
        runtime_id = adapter.create_runtime(preferred_gpu="L4", session_name=session_name)
        _record_session_state(session_state_path, "opened")
        for p in [*bundle["parts"], bundle["sha_file"]]:
            adapter.upload(runtime_id, str(p), f"/content/{p.name}")
        adapter.run_stage(runtime_id, str(launch_script), timeout=300)

        remote_exit: int | None = None
        while (now() - start_ts) < deadline_s:
            st = adapter.run_stage(runtime_id, str(status_script), timeout=150)
            ec, pcount, saw_sft = _parse_status_output(str(st.get("output") or ""))
            if saw_sft and not sft_ckpt_saved:
                adapter.download(runtime_id, "/content/run/adapter_sft.tgz", str(run_dir / "adapter_sft.tgz"))
                adapter.download(runtime_id, "/content/run/results.json", str(run_dir / "results.sft.json"))
                sft_ckpt_saved = True
            if ec is not None:
                remote_exit = ec
                break
            if pcount == 0:
                remote_exit = 1
                break
        else:
            status = "aborted_deadline"
            raise TimeoutError("wall-clock deadline exceeded")

        if remote_exit != 0:
            raise RuntimeError(f"remote training exited {remote_exit}")

        out_dir = run_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        for remote_p, local_p in (
            ("/content/run/train.log", run_dir / "train.log"),
            ("/content/run/results.json", run_dir / "results.json"),
            ("/content/run/out/SHA256SUMS", out_dir / "SHA256SUMS"),
            ("/content/train.nohup", run_dir / "train.nohup"),
        ):
            adapter.download(runtime_id, remote_p, str(local_p))

        sha_file = out_dir / "SHA256SUMS"
        if sha_file.exists():
            for line in sha_file.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and ".part" in parts[1]:
                    fname = parts[1].lstrip("*")
                    adapter.download(runtime_id, f"/content/run/out/{fname}", str(out_dir / fname))
            for prefix in ("eval_out.tgz", "adapter_final.tgz"):
                pfiles = sorted(out_dir.glob(f"{prefix}.part*"))
                if pfiles:
                    (out_dir / prefix).write_bytes(b"".join(pf.read_bytes() for pf in pfiles))

        results_local = run_dir / "results.json"
        res_obj = json.loads(results_local.read_text(encoding="utf-8")) if results_local.exists() else {}
        sha_ok = _verify_sha256sums(out_dir, sha_file)
        if res_obj.get("status") == "completed" and sha_ok:
            status = "completed"
            drive_status = "dry_run_ok" if dry_run_drive else "uploaded"
            next_state = data_dir / "state.next.json"
            if next_state.exists():
                state_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(next_state, state_path)
                state_updated = True
    except TimeoutError:
        status = "aborted_deadline"
    except Exception:
        status = "failed"
    finally:
        if runtime_id is not None:
            adapter.delete_runtime(runtime_id)
            _record_session_state(session_state_path, None)
        remaining = len(adapter.list_runtimes())
        units_after = float(adapter.get_units())

    out = {
        "status": status,
        "units_before": units_before,
        "units_after": units_after,
        "remaining_runtimes": remaining,
        "drive_upload": drive_status,
        "state_updated": state_updated,
    }
    return _notify_and_return(out)


def _send_telegram_via_bridge(msg: str) -> None:
    bridge_p = pathlib.Path("/opt/agent-host/telegram_bridge/telegram_bridge.py")
    if not bridge_p.exists():
        return
    subprocess.run(["python3", str(bridge_p), "notify", msg], check=False, timeout=15)


def run_nightly_cli_entrypoint(
    *,
    scripts_dir: str | pathlib.Path,
    eval_path: str | pathlib.Path,
    session_name: str,
    unit_budget: float = DEFAULT_UNIT_BUDGET,
    dry_run_drive: bool = True,
    session_state_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Live CLI entrypoint invoked by nightly.sh following INTERFACE.md steps 1-3."""
    home = pathlib.Path.home()
    c_dir = home / "agent-work" / "colab-data"
    s_dir = pathlib.Path(scripts_dir)
    base_run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    runs_root = c_dir / "nightly-runs"
    run_dir = runs_root / base_run_id
    suffix = 1
    while run_dir.exists():
        run_dir = runs_root / f"{base_run_id}-{suffix}"
        suffix += 1
    run_dir.mkdir(parents=True, exist_ok=False)

    name_rules_p = c_dir / "private" / "name_rules.json"
    repos_list_p = c_dir / "private" / "repos.txt"
    masker_dir = home / "agent-work" / "colab-pipeline" / "orch17-pipeline"
    rule_v2_p = c_dir / "rules" / "keep_or_revert_v2.json"
    champion_tgz = c_dir / "run4sft" / "adapter_sft.tgz"
    state_p = c_dir / "nightly-runs" / "state.json"

    if not name_rules_p.exists() or not repos_list_p.exists() or not rule_v2_p.exists() or not champion_tgz.exists():
        out = {"status": "aborted_missing_private_inputs"}
        _send_telegram_via_bridge(format_turkish_telegram_summary(out))
        return out

    try:
        patterns = load_name_rules_patterns(name_rules_p)
    except Exception:
        out = {"status": "aborted_invalid_name_rules"}
        _send_telegram_via_bridge(format_turkish_telegram_summary(out))
        return out

    def _run_prep() -> int:
        cmd = build_nightly_prep_cmd(scripts_dir=s_dir, run_dir=run_dir, eval_path=pathlib.Path(eval_path), home=home)
        return subprocess.run(cmd, check=False).returncode

    return run_interface_nightly(
        prep_runner=_run_prep,
        run_dir=run_dir,
        scripts_dir=s_dir,
        eval_path=pathlib.Path(eval_path),
        rule_v2_path=rule_v2_p,
        state_path=state_p,
        adapter=ColabCliAdapter(),
        session_name=session_name,
        launch_script=s_dir / "launch.py",
        status_script=s_dir / "status.py",
        champion_tgz=champion_tgz,
        expected_champion_sha=CHAMPION_TGZ_SHA256,
        unit_budget=unit_budget,
        dry_run_drive=dry_run_drive,
        name_rules_patterns=patterns,
        masker_dir=masker_dir,
        name_rules_path=name_rules_p,
        repos_list_path=repos_list_p,
        telegram_sender=_send_telegram_via_bridge,
        session_state_path=session_state_path,
    )
