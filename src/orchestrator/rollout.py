"""Rollout of the shift-left CVE gate into a repo: the pre-push hook (step 2) and the vendored CI gate (step 3).
`python -m orchestrator.rollout hooks <repo>` | `vendor <repo> --public|--private --branch B --images I --k8s K [--runs-on X]`"""
from __future__ import annotations
import argparse, os, pathlib, re, shutil, subprocess, sys
from . import shiftleft as S

ROOT = pathlib.Path(__file__).resolve().parents[2]
TPL = ROOT / "templates/shift-left"
TOOL = pathlib.Path(S.__file__).resolve()
HOOK_MARK = "shift-left-cve pre-push hook"
PRIVATE_RUNS_ON = "[self-hosted, linux, copur-free]"
REPO_VALUES = ("SHIFT_LEFT_IMAGES", "SHIFT_LEFT_K8S_PATHS", "SHIFT_LEFT_PREBUILD")


def _git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True, text=True, capture_output=True).stdout.strip()


def install_hook(repo) -> dict:
    hooks = pathlib.Path(repo, _git(repo, "rev-parse", "--git-path", "hooks"))
    if not hooks.is_absolute():
        hooks = pathlib.Path(repo) / hooks
    hooks = pathlib.Path(os.path.abspath(hooks))
    hooks.mkdir(parents=True, exist_ok=True)
    hook, local = hooks / "pre-push", hooks / "pre-push.local"
    chained = None
    if hook.exists() and HOOK_MARK not in hook.read_text(errors="replace"):
        shutil.move(str(hook), str(local)); chained = local.name
    elif local.exists():
        chained = local.name
    (hooks / "shift-left").mkdir(exist_ok=True)
    shutil.copyfile(TOOL, hooks / "shift-left/shiftleft.py")      # self-contained: never points at a worktree that may vanish
    hook.write_text((TPL / "pre-push").read_text())
    hook.chmod(0o755)
    return {"installed": str(hook), "chained": chained}


JVM_PREBUILD = re.compile(r"(^|[\s/])(gradlew|gradle|mvnw|mvn)(\s|$)")


NODE_SETUP = ('      - name: Setup Node (Node port of the gate, for repos that ban Python)\n'
              '        uses: actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020 # v4\n'
              '        with:\n          node-version: "24.20.0"\n')


def to_node(workflow: str) -> str:
    """Rewrite the workflow template for the Node port: node instead of python3, plus a pinned setup-node step."""
    workflow = workflow.replace("python3 -m unittest discover -s scripts/security/tests -v", 'node --test "scripts/security/tests/**/*.test.mjs"')
    workflow = workflow.replace("python3 scripts/security/shiftleft.py", "node scripts/security/shiftleft.mjs")
    anchor = "      - name: Install pinned scanners (sha256-verified)"
    return workflow.replace(anchor, NODE_SETUP + anchor)


def render_workflow(private: bool, default_branch: str, runs_on: str | None = None, prebuild: str = "",
                    java_version: str = "21", lang: str = "python") -> str:
    """JVM prebuilds (gradle/maven) get a temurin JDK on the runner before the image build; nothing else does."""
    ro = runs_on or (PRIVATE_RUNS_ON if private else "ubuntu-latest")
    setup = ""
    if JVM_PREBUILD.search(prebuild or ""):
        setup = ("      - uses: actions/setup-java@v4\n        with:\n          distribution: temurin\n"
                 f"          java-version: \"{java_version}\"\n")
    wf = ((TPL / "shift-left-cve.yml").read_text().replace("__RUNS_ON__", ro).replace("__BRANCH__", default_branch)
          .replace("__SETUP__", setup))
    return to_node(wf) if lang == "node" else wf


def render_init(values: dict, lang: str = "python") -> str:
    tool = "node \"$_sl_dir/shiftleft.mjs\"" if lang == "node" else "python3 \"$_sl_dir/shiftleft.py\""
    lines = ["#!/usr/bin/env bash",
             "# shift-left CVE gate: the ONE load/init script for its configuration (Ali's standing rule, 9 Dec 2026).",
             "# Every variable has its default here; export a value before sourcing to override it.",
             f"# Validation: {'shiftleft.mjs' if lang == 'node' else 'shiftleft.py'} config (fails closed, non-zero on any invalid value). Source it; never hardcode these elsewhere.",
             'export SHIFT_LEFT_TOOLS_DIR="${SHIFT_LEFT_TOOLS_DIR:-$HOME/.cache/shift-left/bin}"']
    for k, d in S.DEFAULTS.items():
        lines.append(f': "${{{k}:={values.get(k, d)}}}"; export {k}')
    lines += ['export PATH="$SHIFT_LEFT_TOOLS_DIR:$PATH"',
              '_sl_dir="$(git rev-parse --show-toplevel 2>/dev/null || pwd)/scripts/security"   # shell-agnostic (bash in CI/hooks, zsh on the Mac)',
              tool + ' config >/dev/null || { echo "shift-left: invalid configuration" >&2; return 2 2>/dev/null || exit 2; }',
              ""]
    return "\n".join(lines)


def vendor(repo, private: bool, default_branch: str, images: str, k8s_paths: str, runs_on: str | None = None, prebuild: str = "",
           java_version: str = "21", lang: str = "python") -> list:
    if lang not in ("python", "node"):
        raise ValueError("lang must be python or node")
    repo = pathlib.Path(repo)
    vals = {"SHIFT_LEFT_IMAGES": images, "SHIFT_LEFT_K8S_PATHS": k8s_paths, "SHIFT_LEFT_PREBUILD": prebuild}
    S.load_config(vals)   # validate before writing anything
    gate = ({"scripts/security/shiftleft.mjs": (TPL / "shiftleft.mjs").read_text(),
             "scripts/security/tests/shiftleft.test.mjs": (TPL / "tests/shiftleft.test.mjs").read_text()} if lang == "node" else
            {"scripts/security/shiftleft.py": TOOL.read_text(),
             "scripts/security/tests/test_shiftleft_vendored.py": (TPL / "test_shiftleft_vendored.py").read_text()})
    files = {**gate,
             "scripts/security/install-tools.sh": (TPL / "install-tools.sh").read_text(),
             "scripts/security/shift-left-init.sh": render_init(vals, lang),
             ".github/workflows/shift-left-cve.yml": render_workflow(private, default_branch, runs_on, prebuild, java_version, lang)}
    for rel, body in files.items():
        p = repo / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(body)
        if rel.endswith((".sh", ".py")):
            p.chmod(0o755)
    return sorted(files)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="rollout")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("hooks").add_argument("repo")
    v = sp.add_parser("vendor"); v.add_argument("repo")
    g = v.add_mutually_exclusive_group(required=True); g.add_argument("--public", action="store_true"); g.add_argument("--private", action="store_true")
    v.add_argument("--branch", required=True); v.add_argument("--images", default=""); v.add_argument("--k8s", default="")
    v.add_argument("--runs-on", default=None); v.add_argument("--prebuild", default=""); v.add_argument("--java-version", default="21")
    v.add_argument("--lang", choices=["python", "node"], default="python")
    a = ap.parse_args(argv)
    if a.cmd == "hooks":
        print(install_hook(a.repo))
    else:
        print(vendor(a.repo, a.private, a.branch, a.images, a.k8s, a.runs_on, a.prebuild, a.java_version, a.lang))
    return 0


if __name__ == "__main__":
    sys.exit(main())
