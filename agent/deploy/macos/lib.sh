# shellcheck shell=bash
# Shared by install.sh, uninstall.sh, sign.sh and check-signing.sh. Sourced, not run.

# DEFAULT_LABEL is the launchd label of the shipped plist (dev.ubique.agent.plist). UBIQUE_AGENT_LABEL in the
# environment replaces it, for install.sh and uninstall.sh, when you want your own reverse-DNS name.
# shellcheck disable=SC2034  # used by the scripts that source this file
DEFAULT_LABEL="dev.ubique.agent"
# shellcheck disable=SC2034
IDENTIFIER="ubique-agent"
# Set by each script before it calls run: 1 prints the commands and runs none of them.
dry_run=0

die() {
  printf '%s: %s\n' "$(basename "$0")" "$*" >&2
  exit 1
}

# set_label sets LABEL from UBIQUE_AGENT_LABEL (default DEFAULT_LABEL). The label becomes a file name and
# goes into sed and launchctl arguments, so it is limited to letters, digits, dot, underscore and hyphen,
# and must start with a letter or digit.
set_label() {
  LABEL="${UBIQUE_AGENT_LABEL:-$DEFAULT_LABEL}"
  [[ "$LABEL" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] ||
    die "UBIQUE_AGENT_LABEL must be letters, digits, '.', '_' or '-', starting with a letter or digit (got: $LABEL)"
}

# print_header prints the comment block at the top of the script file it is given, without the "# ".
print_header() {
  awk 'NR > 1 { if ($0 !~ /^#/) exit; sub(/^# ?/, ""); print }' "$1"
}

# run prints a command, then runs it unless this is a dry run.
run() {
  printf '  +'
  printf ' %q' "$@"
  printf '\n'
  if [[ "$dry_run" -eq 0 ]]; then
    "$@"
  fi
}

# require_mac_user stops a real run on anything but macOS, or as root. A dry run works anywhere.
require_mac_user() {
  if [[ "$dry_run" -eq 1 ]]; then
    printf '(dry run on %s: nothing below is run)\n' "$(uname -s)"
    return 0
  fi
  [[ "$(uname -s)" == Darwin ]] || die "this works on macOS only (read the plan with --dry-run)"
  [[ "$(id -u)" -ne 0 ]] || die "run this as the Mac's own user, not root: a LaunchAgent belongs to one user's GUI session"
}

# check_home refuses a HOME the plist cannot carry safely. Spaces are fine.
check_home() {
  case "${HOME:-}" in
    /*) ;;
    *) die "HOME must be an absolute path" ;;
  esac
  case "$HOME" in
    *[\&\<\>\"\'\\\|]*) die "HOME holds a character this script does not put in a plist: & < > \" ' \\ |" ;;
  esac
}
