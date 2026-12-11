#!/usr/bin/env bash
# Read-only check of code signing for the Ubique agent. It changes nothing.
#
#   check-signing.sh            list the code-signing identities; exit 0 if there is one, 3 if there is none
#   check-signing.sh BINARY     also check BINARY: the signature verifies, and the designated requirement
#                               is the stable identifier plus the certificate leaf (not a cdhash); exit 0
#                               if so, 1 if not
#
# Why the designated requirement matters: macOS keeps a privacy grant (TCC) for the requirement the binary
# had when it was granted. An ad hoc signature (what "go build" leaves) pins the binary's own hash
# (cdhash), so every rebuild is a new program with no grants. A requirement that pins the certificate
# leaf and the identifier is the same after a rebuild signed with the same identity.
# The Mac that only runs a binary signed elsewhere needs no identity: use "check-signing.sh BINARY" there.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly HERE
# shellcheck source=lib.sh
source "$HERE/lib.sh"

usage() {
  print_header "${BASH_SOURCE[0]}"
}

case "${1:-}" in
  -h | --help)
    usage
    exit 0
    ;;
esac
[[ $# -le 1 ]] || {
  usage >&2
  exit 2
}
binary="${1:-}"

identities_found=0
list_identities() {
  local listing
  if ! command -v security >/dev/null 2>&1; then
    printf 'identities: no "security" command here (this is not macOS)\n'
    return 0
  fi
  listing="$(security find-identity -v -p codesigning 2>&1 || true)"
  printf 'identities (security find-identity -v -p codesigning):\n%s\n' "$listing"
  if printf '%s\n' "$listing" | grep -Eq '^ *[1-9][0-9]* valid identit'; then
    identities_found=1
  fi
}

check_binary() {
  local out requirement
  command -v codesign >/dev/null 2>&1 || die "no codesign command here (this is not macOS)"
  if ! out="$(codesign --verify --strict --verbose=2 "$binary" 2>&1)"; then
    printf 'FAIL: %s does not verify:\n%s\n' "$binary" "$out" >&2
    return 1
  fi
  printf 'verify: ok\n'
  out="$(codesign -d -r- "$binary" 2>&1 || true)"
  requirement="$(printf '%s\n' "$out" | grep 'designated =>' || true)"
  printf 'requirement: %s\n' "${requirement:-(none)}"
  case "$requirement" in
    *cdhash*)
      printf 'FAIL: the designated requirement pins a cdhash (an ad hoc signature): a rebuild loses its privacy grants. Sign with sign.sh.\n' >&2
      return 1
      ;;
    *'identifier "'"$IDENTIFIER"'"'*) ;;
    *)
      printf 'FAIL: the designated requirement does not carry the identifier "%s". Sign with sign.sh.\n' "$IDENTIFIER" >&2
      return 1
      ;;
  esac
  case "$requirement" in
    *'certificate leaf'* | *'anchor apple'*) printf 'OK: the requirement pins the identifier and the certificate, so a rebuild signed the same way keeps its grants\n' ;;
    *)
      printf 'FAIL: the designated requirement does not pin a certificate\n' >&2
      return 1
      ;;
  esac
}

list_identities
if [[ -n "$binary" ]]; then
  check_binary
  exit 0
fi
[[ "$identities_found" -eq 1 ]] || exit 3
