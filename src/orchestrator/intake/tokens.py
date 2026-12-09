"""Mint a per-agent MCP token. Prints the token ONCE (for the agent's own secret store) and the registry entry holding only
its SHA-256 hash, to be merged into the secret named by intake.mcp.token_registry_secret. Nothing is written anywhere."""
from __future__ import annotations
import json, re, secrets, sys
from .mcp import ROLES, token_hash


def mint(agent: str, roles: list) -> tuple:
    if not re.match(r"^[a-z0-9][a-z0-9_.-]{0,40}$", agent):
        raise ValueError("agent name must be lowercase [a-z0-9_.-]")
    bad = [r for r in roles if r not in ROLES]
    if bad or not roles:
        raise ValueError(f"roles must be a non-empty subset of {ROLES}")
    tok = "cio_" + secrets.token_urlsafe(32)
    return tok, {agent: {"sha256": token_hash(tok), "roles": sorted(set(roles))}}


def main(argv=None, out=None):
    argv = sys.argv[1:] if argv is None else argv
    out = out or sys.stdout
    if len(argv) != 2:
        print("usage: python -m orchestrator.intake.tokens <agent> <role[,role]>", file=sys.stderr)
        return 2
    tok, entry = mint(argv[0], argv[1].split(","))
    out.write(f"token (shown once, give it to the agent only): {tok}\nregistry entry (hash only): {json.dumps(entry)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
