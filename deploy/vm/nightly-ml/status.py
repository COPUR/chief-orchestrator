#!/usr/bin/env python3
"""INTERFACE step 2 remote status polling script executed on Colab L4 via colab exec."""
from __future__ import annotations

import subprocess


def main() -> int:
    print(
        subprocess.run(
            "date -u; echo EXIT_CODE=$(cat /content/run/exit_code 2>/dev/null || echo ''); "
            "tail -n 8 /content/run/train.log 2>/dev/null; echo PROC_COUNT=$(pgrep -fc nightly_train.py || echo 0)",
            shell=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
