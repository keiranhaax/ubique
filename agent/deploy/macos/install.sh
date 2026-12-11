#!/usr/bin/env bash
# Installs the Ubique agent as a LaunchAgent for the user who runs this (the Mac's own user, not root).
#
#   install.sh [--dry-run] [--binary PATH] [--allow-adhoc] [--print-plist]
#
# It copies the signed binary to ~/.local/bin/ubique-agent, writes
# ~/Library/LaunchAgents/dev.ubique.agent.plist, makes ~/Library/Logs/ubique-agent, and loads
# the job with "launchctl bootstrap gui/<uid>". It never writes the config, the token or the policy.
# Run it with --dry-run first: that prints every command and runs none of them.
#
# The LaunchAgent's label is dev.ubique.agent. To use another one (for example your own reverse-DNS name),
# set UBIQUE_AGENT_LABEL=com.example.agent in the environment of install.sh and of uninstall.sh.
#
#   --binary PATH   the binary to install (default: agent/bin/ubique-agent next to this checkout)
#   --allow-adhoc   install a binary that is not signed with a stable identity (privacy grants will not
#                   survive its next rebuild)
#   --print-plist   print the plist that would be written, then stop
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly HERE
# shellcheck source=lib.sh
source "$HERE/lib.sh"

binary="$HERE/../../bin/ubique-agent"
allow_adhoc=0
print_plist=0

usage() {
  print_header "${BASH_SOURCE[0]}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) dry_run=1 ;;
    --allow-adhoc) allow_adhoc=1 ;;
    --print-plist) print_plist=1 ;;
    --binary)
      [[ $# -ge 2 ]] || die "--binary needs a path"
      binary="$2"
      shift
      ;;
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
dest_bin="$HOME/.local/bin/ubique-agent"
agent_plist="$HOME/Library/LaunchAgents/$LABEL.plist"
log_dir="$HOME/Library/Logs/ubique-agent"
config="$HOME/.config/ubique-agent/config.json"

render_plist() {
  sed -e "s|__HOME__|$HOME|g" -e "s|<string>$DEFAULT_LABEL</string>|<string>$LABEL</string>|" "$HERE/$DEFAULT_LABEL.plist"
}

if [[ "$print_plist" -eq 1 ]]; then
  render_plist
  exit 0
fi

require_mac_user
domain="gui/$(id -u)"

printf 'Installing the Ubique agent for %s\n' "$(id -un)"
printf '  binary      %s -> %s\n' "$binary" "$dest_bin"
printf '  LaunchAgent %s (label %s, domain %s)\n' "$agent_plist" "$LABEL" "$domain"
printf '  logs        %s\n' "$log_dir"
printf '  config      %s (must exist; this script never writes it)\n' "$config"

preflight() {
  [[ -x "$binary" ]] || die "$binary is not an executable file; build it first (INSTALL.md, step 1)"
  [[ -f "$config" ]] || die "$config does not exist; write it first (INSTALL.md, step 5)"
  "$binary" version >/dev/null || die "$binary does not run on this Mac (wrong architecture?)"
  launchctl print "$domain" >/dev/null 2>&1 || die "no $domain session: log in to this Mac's desktop as $(id -un) first"
  if [[ "$allow_adhoc" -eq 1 ]]; then
    "$HERE/check-signing.sh" "$binary" || printf 'continuing: --allow-adhoc\n'
  else
    "$HERE/check-signing.sh" "$binary" || die "the binary is not signed with a stable identity (sign.sh, or --allow-adhoc to try it anyway)"
  fi
}

write_plist() {
  local tmp="$agent_plist.new.$$"
  render_plist >"$tmp"
  plutil -lint "$tmp" >/dev/null || die "the rendered plist is not valid"
  chmod 0644 "$tmp"
  mv -f "$tmp" "$agent_plist"
}

bootstrap_with_retry() {
  local attempt
  for attempt in 1 2 3 4 5; do
    if launchctl bootstrap "$domain" "$agent_plist"; then
      return 0
    fi
    printf 'bootstrap attempt %s failed; retrying\n' "$attempt" >&2
    sleep 2
  done
  die "launchctl bootstrap kept failing; see: launchctl print $domain/$LABEL"
}

if [[ "$dry_run" -eq 0 ]]; then
  preflight
else
  printf 'Checks a real run makes first: the binary runs and is signed with a stable identity, the config exists, %s exists.\n' "$domain"
fi

run mkdir -p "$HOME/.local/bin" "$HOME/Library/LaunchAgents"
run install -d -m 0700 "$log_dir"
run cp "$binary" "$dest_bin.new"
run chmod 0755 "$dest_bin.new"
run mv -f "$dest_bin.new" "$dest_bin"
if [[ "$dry_run" -eq 1 ]]; then
  printf '  + write %s (mode 0644, from %s with __HOME__ = %s; "%s --print-plist" shows it)\n' "$agent_plist" "$DEFAULT_LABEL.plist" "$HOME" "$0"
  printf '  + if %s/%s is loaded: launchctl bootout it first\n' "$domain" "$LABEL"
  run launchctl bootstrap "$domain" "$agent_plist"
  printf 'Dry run done. Nothing was changed.\n'
  exit 0
fi

"$HERE/check-signing.sh" "$dest_bin" >/dev/null || [[ "$allow_adhoc" -eq 1 ]] || die "the installed copy lost its signature"
write_plist
if launchctl print "$domain/$LABEL" >/dev/null 2>&1; then
  run launchctl bootout "$domain/$LABEL"
fi
bootstrap_with_retry

printf '\nLoaded. Next:\n'
printf '  launchctl print %s/%s | grep -E "state|pid|last exit"\n' "$domain" "$LABEL"
printf '  tail -n 20 %s/agent.log\n' "$log_dir"
printf 'The agent answers only the VPS, so check health from there (INSTALL.md, step 8).\n'
