#!/usr/bin/env bash
# Signs the agent binary with one stable code-signing identity and a fixed identifier, so macOS privacy
# grants (TCC) survive a rebuild. It uses an identity that already exists in a keychain; it never creates
# or changes a keychain item (INSTALL.md, "Creating the signing identity", does that, with approval).
#
#   sign.sh [--dry-run] IDENTITY [BINARY]
#
# IDENTITY is the certificate's name or its SHA-1 hash, as "security find-identity -p codesigning" lists
# it. BINARY defaults to agent/bin/ubique-agent next to this checkout. A Go build is only ad hoc signed;
# "-" (ad hoc) is refused here because a grant tied to an ad hoc signature is lost at the next rebuild.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly HERE
# shellcheck source=lib.sh
source "$HERE/lib.sh"

usage() {
  print_header "${BASH_SOURCE[0]}"
}

if [[ "${1:-}" == --dry-run ]]; then
  dry_run=1
  shift
fi
case "${1:-}" in
  -h | --help)
    usage
    exit 0
    ;;
  '')
    usage >&2
    exit 2
    ;;
  -) die "refusing the ad hoc identity '-': it pins the binary's hash, so a rebuild loses the privacy grants" ;;
esac
identity="$1"
binary="${2:-$HERE/../../bin/ubique-agent}"

if [[ "$dry_run" -eq 1 ]]; then
  printf '(dry run on %s: nothing below is run)\n' "$(uname -s)"
else
  [[ "$(uname -s)" == Darwin ]] || die "codesign exists on macOS only (read the plan with --dry-run)"
  [[ -f "$binary" ]] || die "$binary does not exist; build it first (INSTALL.md, step 1)"
fi

printf 'Signing %s with identity "%s", identifier %s\n' "$binary" "$identity" "$IDENTIFIER"
run codesign --force --sign "$identity" --identifier "$IDENTIFIER" "$binary"
if [[ "$dry_run" -eq 1 ]]; then
  run "$HERE/check-signing.sh" "$binary"
  exit 0
fi
"$HERE/check-signing.sh" "$binary"
