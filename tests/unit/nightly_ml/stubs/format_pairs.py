import hashlib
import json


def load(p):
    return [json.loads(x) for x in open(p)]


def conv_pairs(conv, rows):
    return [dict(r, id=hashlib.sha1(r["prompt"].encode()).hexdigest()[:16], conv=conv[:8]) for r in rows]


def dedupe(p):
    return p


def load_outcomes(path):
    return {}


def build_dpo(pairs, merged):
    a, b = pairs[0], pairs[-1]  # noqa: F841
    mk = lambda i, basis: {  # noqa: E731
        "id": i,
        "basis": basis,
        "prompt": [{"role": "system", "content": "s"}, {"role": "user", "content": b["prompt"]}],
        "chosen": [{"role": "assistant", "content": "good"}],
        "rejected": [{"role": "assistant", "content": "bad"}],
    }
    return [mk("rw1", "rework"), mk("vf1", "verdict_flip")]
