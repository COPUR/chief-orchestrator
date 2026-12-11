"""Verification, shift-left CVE, container digest-pinning & version verification gate (DDD Bounded Context)."""
from __future__ import annotations

import json
import pathlib
import re

from . import diffverify as DV

DIGEST_FROM_RE = re.compile(r"^FROM\s+(?:--platform=\S+\s+)?(\S+)", re.I)
SHA256_IMAGE_RE = re.compile(r"@sha256:[0-9a-f]{64}$")


class VerificationGate:
    """Evaluates Dockerfile digest pinning, CVE severity/KEV gates, diffverify parity and KPI readiness."""

    def __init__(
        self,
        min_coverage_pct: float = 85.0,
        require_digest_pinning: bool = True,
        block_severities: tuple[str, ...] = ("CRITICAL", "KEV"),
    ):
        self.min_coverage_pct = float(min_coverage_pct)
        self.require_digest_pinning = bool(require_digest_pinning)
        self.block_severities = {s.upper() for s in block_severities}

    @classmethod
    def from_config(cls, c: dict) -> "VerificationGate":
        vf = c["verification"]
        return cls(
            min_coverage_pct=vf["min_coverage_pct"],
            require_digest_pinning=vf["require_digest_pinning"],
            block_severities=tuple(vf["block_severities"]),
        )

    def check_dockerfile_pinning(self, dockerfile_text_or_path: str | pathlib.Path) -> dict:
        if isinstance(dockerfile_text_or_path, pathlib.Path) or (
            isinstance(dockerfile_text_or_path, str)
            and "\n" not in dockerfile_text_or_path
            and pathlib.Path(dockerfile_text_or_path).exists()
        ):
            text = pathlib.Path(dockerfile_text_or_path).read_text()
        else:
            text = str(dockerfile_text_or_path)
        images, violations = [], []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = DIGEST_FROM_RE.match(line)
            if not m:
                continue
            img = m.group(1)
            if img.lower() == "scratch":
                continue
            images.append(img)
            if ":latest" in img.lower() or (self.require_digest_pinning and not SHA256_IMAGE_RE.search(img)):
                violations.append(f"unpinned or :latest base image {img!r}")
        return {"ok": not violations, "images": images, "violations": violations}

    def evaluate_cve_findings(self, findings: list[dict]) -> dict:
        blocking = []
        counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "KEV": 0}
        for f in findings or []:
            sev = str(f.get("severity") or "").upper()
            if sev in counts:
                counts[sev] += 1
            is_kev = bool(f.get("kev"))
            if is_kev:
                counts["KEV"] += 1
            if sev in self.block_severities or (is_kev and "KEV" in self.block_severities):
                blocking.append(
                    {
                        "id": f.get("id") or "unknown",
                        "severity": sev or "UNKNOWN",
                        "kev": is_kev,
                        "package": f.get("package"),
                    }
                )
        return {
            "ok": not blocking,
            "blocking": blocking,
            "critical_count": counts["CRITICAL"],
            "high_count": counts["HIGH"],
            "kev_count": counts["KEV"],
            "total": len(findings or []),
        }

    def verify_version_parity(
        self,
        old_id: str,
        new_id: str,
        feature: str,
        dataset_dir: str | pathlib.Path,
        outs_old: list[str],
        outs_new: list[str],
        changed: bool = False,
        expected_diffs: list[dict] | None = None,
        versions: tuple[int, int] = (1, 1),
    ) -> dict:
        ds = DV.dataset(dataset_dir)
        parsed_old = [json.loads(l) for l in outs_old]
        parsed_new = [json.loads(l) for l in outs_new]
        diffs = DV.compare(parsed_old, parsed_new, ds["volatile"])
        res = DV.verdict(diffs, changed=changed, expected=list(expected_diffs or []))
        return DV.record(old_id, new_id, feature, ds, outs_old, outs_new, res, versions)

    def evaluate_release_readiness(
        self,
        kpi_doc: dict,
        cve_result: dict,
        pinning_result: dict,
        diff_result: dict | None = None,
    ) -> dict:
        reasons = []
        cov = float(kpi_doc.get("coverage_lines", 0.0))
        if cov < self.min_coverage_pct:
            reasons.append(f"coverage {cov}% < {self.min_coverage_pct}%")
        if int(kpi_doc.get("inherited_missing", 0)) > 0:
            reasons.append(f"inherited_missing={kpi_doc.get('inherited_missing')}")
        if int(kpi_doc.get("skipped", 0)) > 0:
            reasons.append(f"skipped={kpi_doc.get('skipped')}")
        if int(kpi_doc.get("failed", 0)) > 0:
            reasons.append(f"failed={kpi_doc.get('failed')}")
        if not kpi_doc.get("locked_tests_unmodified", False):
            reasons.append("locked_tests_modified")
        if not cve_result.get("ok", False):
            reasons.append(f"blocking_cve={len(cve_result.get('blocking') or [])}")
        if not pinning_result.get("ok", False):
            reasons.append(f"unpinned_images={len(pinning_result.get('violations') or [])}")
        if diff_result is not None and (diff_result.get("result") or {}).get("verdict") != "verified":
            reasons.append("version_parity_rejected")
        return {
            "verdict": "verified" if not reasons else "blocked",
            "reasons": reasons,
            "coverage_lines": cov,
            "min_coverage_pct": self.min_coverage_pct,
        }

    def summary(self, root_path: str | pathlib.Path, kpi_file: str | pathlib.Path | None = None) -> dict:
        root = pathlib.Path(root_path)
        df = root / "deploy/intake/Dockerfile"
        pin = self.check_dockerfile_pinning(df) if df.exists() else {"ok": False, "images": [], "violations": ["Dockerfile missing"]}
        kpi_path = pathlib.Path(kpi_file) if kpi_file else (root / "var/kpi.json")
        kpi_doc = json.loads(kpi_path.read_text()) if kpi_path.exists() else None
        return {
            "min_coverage_pct": self.min_coverage_pct,
            "require_digest_pinning": self.require_digest_pinning,
            "block_severities": sorted(self.block_severities),
            "dockerfile": pin,
            "kpi": kpi_doc,
        }
