import hashlib
import json
import os
import sys
import pytest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "..", "deploy", "vm", "nightly-ml")))
sys.path.insert(0, HERE)
FIX = os.path.join(HERE, "fixtures", "eval_fixture.jsonl")
FIX_SHA = open(FIX.replace(".jsonl", ".sha256")).read().split()[0]


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def jl(p, rows):
    with open(p, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


@pytest.fixture
def eval_rows():
    return [json.loads(x) for x in open(FIX)]
