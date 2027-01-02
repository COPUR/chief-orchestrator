#!/usr/bin/env bash
# install-security-tools.sh - install the orchestrator security-gate scanners into the run user's ~/.local/bin.
# EL-140, 25 Dec 2026: foxguard and 0security were missing on the VM (security gate: tool_missing).
# Source: official GitHub release https://github.com/0sec-labs/0security/releases/tag/v0.49.0
# (0security 0.49.0 bundles foxguard 0.14.3; same versions as the Mac's ~/grok-handover/var/ext/bin).
# Pinned versions + pinned sha256 from that release's checksums.txt. Idempotent: skips a binary whose sha256 matches.
# Usage: install-security-tools.sh            (as the run user, default target ~/.local/bin)
#        sudo -u <user> install-security-tools.sh
set -euo pipefail
VERSION="${ZEROSEC_VERSION:-v0.49.0}"
DEST="${DEST:-$HOME/.local/bin}"
BASE="https://github.com/0sec-labs/0security/releases/download/${VERSION}"
case "$(uname -m)" in
  aarch64|arm64) PLAT=linux-arm64 ;;
  x86_64|amd64)  PLAT=linux-x64 ;;
  *) echo "unsupported arch $(uname -m)" >&2; exit 2 ;;
esac
# pinned sha256 (v0.49.0)
sha_for() {
  case "$VERSION:$1" in
    v0.49.0:foxguard-linux-arm64)   echo 151ccca370a4c720deafa483132048c2f09e635889473a39aa6913b62ae1f5a2 ;;
    v0.49.0:0security-linux-arm64)  echo dd73f8050991e8e503c0b5a2301b0b0a605f0ae28a7a3ae8a740063ff7e40752 ;;
    v0.49.0:foxguard-linux-x64)     echo bd494f66708be513cc68ba66ac0a7a512d1e4dd073f3e6a307f2949162612eca ;;
    v0.49.0:0security-linux-x64)    echo 33f07561b90ea56dbb7afe983fae28617bbd38cf5ff64da4fdcfeb6de212383c ;;
    *) echo "" ;;
  esac
}
install -d "$DEST"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
curl -fsSL --retry 3 "$BASE/checksums.txt" -o "$T/checksums.txt"
for tool in foxguard 0security; do
  asset="${tool}-${PLAT}"
  want="$(sha_for "$asset")"
  listed="$(awk -v a="$asset" '$2==a {print $1}' "$T/checksums.txt")"
  [ -n "$listed" ] || { echo "$asset not listed in $VERSION checksums.txt" >&2; exit 3; }
  if [ -n "$want" ] && [ "$want" != "$listed" ]; then echo "checksum mismatch: pinned $want vs release $listed for $asset" >&2; exit 4; fi
  want="$listed"
  if [ -f "$DEST/$tool" ] && [ "$(sha256sum "$DEST/$tool" | cut -d' ' -f1)" = "$want" ]; then
    echo "$tool: already installed ($VERSION, sha256 ok)"; continue
  fi
  curl -fsSL --retry 3 "$BASE/$asset" -o "$T/$asset"
  echo "$want  $T/$asset" | sha256sum -c -
  install -m 0755 "$T/$asset" "$DEST/$tool"
  echo "$tool: installed $VERSION -> $DEST/$tool"
done
"$DEST/foxguard" --version
"$DEST/0security" --version
