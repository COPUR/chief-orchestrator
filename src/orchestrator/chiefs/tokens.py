"""Mint a per-chief gateway token. Prints the token ONCE (for the chief's own vault entry, e.g. keychain
chief.<family>.orch-token) and the registry entry holding only its SHA-256 hash, to be merged into the vault secret named
by chiefs.token_registry_secret. Nothing is written anywhere by this module."""
from __future__ import annotations
import json, re, secrets, sys
from .gateway import ROLES, token_hash
from .registry import CHIEF_ID_RE, FAMILY_RE


def mint(chief_id: str, family: str, roles: list) -> tuple:
    if not CHIEF_ID_RE.match(chief_id or ""):
        raise ValueError("chief id must be lowercase [a-z0-9_.-]")
    if not FAMILY_RE.match(family or ""):
        raise ValueError("family must be an upper-case family code such as DEN")
    bad = [r for r in roles if r not in ROLES]
    if bad or not roles:
        raise ValueError(f"roles must be a non-empty subset of {ROLES}")
    tok = "cgw_" + secrets.token_urlsafe(32)
    return tok, {chief_id: {"sha256": token_hash(tok), "roles": sorted(set(roles)), "family": family}}


def main(argv=None, out=None):
    argv = sys.argv[1:] if argv is None else argv
    out = out or sys.stdout
    if len(argv) != 3:
        print("usage: python -m orchestrator.chiefs.tokens <chief_id> <FAMILY> <role[,role]>", file=sys.stderr)
        return 2
    tok, entry = mint(argv[0], argv[1], argv[2].split(","))
    out.write(f"token (shown once, put it in the chief's vault entry only): {tok}\nregistry entry (hash only): {json.dumps(entry)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
