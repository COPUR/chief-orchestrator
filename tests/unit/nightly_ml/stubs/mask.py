import json
import os
import re
import sys

BAD = re.compile(r"SECRETWORD")


def mask_text(s):
    return BAD.sub("<SECRET>", s)


if __name__ == "__main__":
    a = sys.argv[1]
    if a == "selftest":
        print(json.dumps({"result": os.environ.get("STUB_SELFTEST", "PASS")}))
    else:
        print(json.dumps({"regex_findings": int(os.environ.get("STUB_FINDINGS", "0"))}))
