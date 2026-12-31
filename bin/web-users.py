#!/usr/bin/env python3
"""Create/rotate Chief Arena local users in the macOS keychain. Never prints a password.
  chief.orch.web-users / local : JSON {user: {hash: pbkdf2..., role}}   (read by the web app)
  chief.orch.web-login / <user> : the plaintext password for the owner to read in Keychain Access
Values go to `security -i` on stdin, never on argv."""
import json, os, pathlib, secrets, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from orchestrator import auth as A, config as C

# The owner signs in with a role-based login name; override with CHIEF_WEB_OWNER_USER if needed.
USERS = {os.environ.get("CHIEF_WEB_OWNER_USER", "owner"): "release-manager", "viewer": "viewer"}


def put(service, account, value):
    q = value.replace("\\", "\\\\").replace('"', '\\"')
    p = subprocess.run(["security", "-i"], input=f'add-generic-password -U -s "{service}" -a "{account}" -w "{q}"\n',
                       text=True, capture_output=True, timeout=30)
    if p.returncode != 0 or "error" in (p.stderr + p.stdout).lower():
        sys.exit(f"keychain write failed for {service}/{account}")


def main():
    c = C.cfg(); svc = c["auth"]["keychain_service"]
    users = {}
    for u, role in USERS.items():
        pw = secrets.token_urlsafe(18)
        users[u] = {"hash": A.hash_password(pw), "role": role}
        put("chief.orch.web-login", u, pw)
    put(svc, "local", json.dumps(users))
    print(json.dumps({"service": svc, "users": {u: r for u, r in USERS.items()}, "logins_in": "chief.orch.web-login/<user>"}))


if __name__ == "__main__":
    main()
