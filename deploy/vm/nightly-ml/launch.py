#!/usr/bin/env python3
"""INTERFACE step 2 remote launch script executed on Colab L4 via colab exec."""
from __future__ import annotations

import os
import subprocess


def main() -> int:
    sh = lambda c: subprocess.run(c, shell=True, check=True)
    seed = os.environ.get("NIGHTLY_SEED", "20261227")
    sh("cd /content && sha256sum -c IN.SHA256SUMS --ignore-missing && cat in.part* > in.tgz && sha256sum -c IN.SHA256SUMS && tar -xzf in.tgz")
    os.makedirs("/content/run", exist_ok=True)
    if os.path.exists("/content/adapter_sft.tgz"):
        sh("tar -xzf /content/adapter_sft.tgz -C /content/run && cp /content/prior_results.json /content/run/results.json")
    cmd = (
        "cd /content/nightly && python3 nightly_train.py --data-dir data --eval eval_locked_v2m.jsonl "
        "--champion-dir champion/adapter_sft --rule-v2 keep_or_revert_v2.json --run-dir /content/run "
        f"--seed {seed} --max-seconds 12000; echo $? > /content/run/exit_code"
    )
    subprocess.Popen(
        ["bash", "-c", cmd],
        env=dict(os.environ, PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True"),
        stdout=open("/content/train.nohup", "w"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    print("launched")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
