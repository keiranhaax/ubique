#!/usr/bin/env bash
# Stops the Ubique agent's LaunchAgent and removes its plist. It leaves the binary, the config, the token,
# the state directory, the logs and the policy file where they are.
#
#   uninstall.sh [--dry-run]
#
# "launchctl bootout" ends the job for this login, and removing the plist keeps it from loading at the
# next login. Run with --dry-run first: that prints every command and runs none of them.
# If you installed with UBIQUE_AGENT_LABEL set, set the same value here.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly HERE
# shellcheck source=lib.sh
source "$HERE/lib.sh"

usage() {
  print_header "${BASH_SOURCE[0]}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) dry_run=1 ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
  shift
done

check_home
set_label
require_mac_user
agent_plist="$HOME/Library/LaunchAgents/$LABEL.plist"
domain="gui/$(id -u)"

printf 'Removing the Ubique agent LaunchAgent for %s\n' "$(id -un)"
if [[ "$dry_run" -eq 1 ]]; then
  printf '  + if %s/%s is loaded: launchctl bootout it\n' "$domain" "$LABEL"
elif launchctl print "$domain/$LABEL" >/dev/null 2>&1; then
  run launchctl bootout "$domain/$LABEL"
else
  printf '  %s/%s is not loaded\n' "$domain" "$LABEL"
fi
run rm -f "$agent_plist"

if [[ "$dry_run" -eq 0 ]] && pgrep -f '[u]bique-agent serve' >/dev/null; then
  printf 'warning: an ubique-agent process is still running; end it with: pkill -f "[u]bique-agent serve"\n' >&2
fi

printf 'Left in place: %s, %s, %s, %s, %s and /etc/ubique-agent/policy.json.\n' \
  "$HOME/.local/bin/ubique-agent" "$HOME/.config/ubique-agent/config.json" "$HOME/.config/ubique-agent/token" \
  "$HOME/.local/state/ubique-agent" "$HOME/Library/Logs/ubique-agent"
if [[ "$dry_run" -eq 1 ]]; then
  printf 'Dry run done. Nothing was changed.\n'
fi
