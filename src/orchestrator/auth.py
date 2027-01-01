"""AuthN + RBAC for the release GUI. Local mode: PBKDF2-SHA256 user hashes read from the macOS keychain (never git).
OIDC mode: Authorization Code + PKCE (S256) against the ELMS Keycloak realm; roles from a token claim."""
from __future__ import annotations
import base64, hashlib, hmac, json, secrets, subprocess, threading, time, urllib.parse

# intake.read: see intake work items; intake.submit: chat intake (draft + confirm). Reports by audience are gated separately.
ROLES = {
    "viewer": {"read", "intake.read"},
    "release-manager": {"read", "plan", "intake.read", "intake.submit"},
    "orchestrator": {
        "read",
        "decision.advise",
        "decision.record",
        "gui.deliver",
        "gui.read",
        "pipeline.collect",
        "pipeline.tag",
        "pipeline.mask",
        "pipeline.shadow",
        "export.manifest",
        "export.upload",
        "runtime.sovereignty.check",
        "runtime.teardown",
        "runtime.teardown.verify",
        "sovereignty.audit.write",
        "sovereignty.audit.read",
        "onprem.training.evaluate",
        "onprem.training.propose",
        "cloud.evidence.record",
        "cloud.evidence.read",
        "federated.aggregate.run",
        "federated.aggregate.read",
        "replication.sovereignty.check",
        "replication.sovereignty.read",
        "federated.design.evaluate",
        "federated.design.read",
        "article.polish.verify",
        "article.polish.read",
        "blueprint.rex.verify",
        "blueprint.rex.read",
        "namespace.migration.route",
        "namespace.migration.read",
        "vm.dispatch.execute",
        "vm.dispatch.read",
        "vm.intake.draft",
        "vm.intake.dispatch",
        "vm.intake.read",
    },
    "lead": {
        "read",
        "decision.advise",
        "decision.record",
        "decision.label",
        "model.promote",
        "model.rollback",
        "pipeline.label",
        "pipeline.mask",
        "pipeline.eval",
        "export.manifest",
        "export.approve",
        "export.upload",
        "runtime.sovereignty.check",
        "runtime.teardown",
        "runtime.teardown.verify",
        "sovereignty.audit.write",
        "sovereignty.audit.read",
        "onprem.training.evaluate",
        "onprem.training.propose",
        "onprem.training.install",
        "cloud.evidence.record",
        "cloud.evidence.read",
        "federated.aggregate.run",
        "federated.aggregate.read",
        "replication.sovereignty.check",
        "replication.sovereignty.read",
        "federated.design.evaluate",
        "federated.design.read",
        "federated.design.rollout_authorize",
        "article.polish.verify",
        "article.polish.read",
        "article.polish.publish_authorize",
        "blueprint.rex.verify",
        "blueprint.rex.read",
        "blueprint.rex.install_authorize",
        "namespace.migration.route",
        "namespace.migration.handoff",
        "namespace.migration.read",
        "vm.dispatch.execute",
        "vm.dispatch.read",
        "vm.intake.draft",
        "vm.intake.validate",
        "vm.intake.dispatch",
        "vm.intake.read",
    },
    "trainer": {
        "read",
        "training.run",
        "pipeline.train",
        "export.upload",
        "runtime.sovereignty.check",
        "runtime.teardown",
        "runtime.teardown.verify",
        "sovereignty.audit.write",
        "sovereignty.audit.read",
        "onprem.training.evaluate",
        "cloud.evidence.read",
        "federated.aggregate.run",
        "federated.aggregate.read",
        "replication.sovereignty.check",
        "replication.sovereignty.read",
        "federated.design.read",
        "article.polish.read",
        "blueprint.rex.read",
        "namespace.migration.read",
        "vm.dispatch.read",
        "vm.intake.read",
    },
}


class AuthError(RuntimeError):
    pass


def _run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    return p.returncode, p.stdout, p.stderr


def hash_password(pw, iterations=310000, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt}${h}"


def verify_password(pw, stored):
    try:
        algo, it, salt, h = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), int(it)).hex(), h)
    except (ValueError, AttributeError):
        return False


class Users:
    def __init__(self, d):
        for name, u in d.items():
            if u.get("role") not in ROLES:
                raise AuthError(f"user {name}: unknown role {u.get('role')}")
        self.d = d
        self._dummy = hash_password("x", iterations=1000)

    def authenticate(self, user, pw):
        u = self.d.get(user)
        ok = verify_password(pw, u["hash"] if u else self._dummy)   # same work for unknown users
        return u["role"] if (u and ok) else None


def load_users(service):
    rc, out, _ = _run(["security", "find-generic-password", "-s", service, "-a", "local", "-w"])
    if rc != 0 or not out.strip():
        raise AuthError(f"keychain entry {service} not readable (run bin/web-users.sh)")
    return json.loads(out)


class Sessions:
    def __init__(self, ttl):
        self.ttl, self._d, self._l = ttl, {}, threading.Lock()

    def create(self, user, role):
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self._l:
            self._d[sid] = {"user": user, "role": role, "csrf": csrf, "exp": time.time() + self.ttl}
        return sid, csrf

    def get(self, sid):
        with self._l:
            s = self._d.get(sid or "")
            if s and s["exp"] < time.time():
                self._d.pop(sid, None); s = None
            return s

    def drop(self, sid):
        with self._l:
            self._d.pop(sid, None)


def can(role, action):
    return action in ROLES.get(role or "", set())


def oidc_role(claims, cfg):
    cur = claims
    for part in cfg["role_claim"].split("."):
        cur = cur.get(part, {}) if isinstance(cur, dict) else {}
    roles = {cfg["role_map"][r] for r in (cur if isinstance(cur, list) else []) if r in cfg["role_map"]}
    return "release-manager" if "release-manager" in roles else "viewer" if "viewer" in roles else None


def pkce_challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def oidc_authorize_url(cfg, state):
    verifier = secrets.token_urlsafe(48)
    q = {"response_type": "code", "client_id": cfg["client_id"], "redirect_uri": cfg["redirect_uri"], "scope": "openid profile",
         "state": state, "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256"}
    return f"{cfg['issuer']}/protocol/openid-connect/auth?{urllib.parse.urlencode(q)}", verifier
