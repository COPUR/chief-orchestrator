#!/usr/bin/env python3
"""Entry point of orchestrator-status-report.service (every 15 minutes, deterministic, no LLM).

The report logic is versioned in src/orchestrator/status_report.py and runs with the
orchestrator runtime's own virtualenv (Temporal SDK, YAML), which the system python
does not have. Arguments (--dry-run, --force, --daily) are passed through.
"""
import os
import sys

RUNTIME = os.environ.get("CHIEF_RUNTIME_DIR", "/opt/agent-host/chief-orch-runtime")
VENV_PY = os.path.join(RUNTIME, ".venv", "bin", "python")
SRC = os.path.join(RUNTIME, "src")


def main() -> int:
    if not os.path.exists(VENV_PY):
        print("telegram ok=False error=runtime-python-missing")
        return 1
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.setdefault("CHIEF_CONFIG", "/opt/agent-host/chief-orch-config/orchestrator.vm.yaml")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    os.execve(VENV_PY, [VENV_PY, "-m", "orchestrator.status_report", *sys.argv[1:]], env)
    return 1  # pragma: no cover


if __name__ == "__main__":
    sys.exit(main())
