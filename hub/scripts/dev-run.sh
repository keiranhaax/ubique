#!/usr/bin/env bash
# Run the hub in the foreground as the current user, for live checks against real agents.
#
#   hub/scripts/dev-run.sh --port PORT --devices FILE --credentials-dir DIR [--state-dir DIR] [flags]
#
# The credentials dir holds the hub secret (file "hub_secret", >= 32 characters) and each device's token
# file named as its `credential` in the devices file, all mode 0600. Without --state-dir (or
# $STATE_DIRECTORY) a new temporary directory is used. Other flags go to ubique-hub (see --help);
# --check validates everything and exits. Port 3490 belongs to the installed hub and is refused.
set -euo pipefail

hub="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

port=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  if [[ "${args[i]}" == "--port" && $((i + 1)) -lt ${#args[@]} ]]; then
    port="${args[i + 1]}"
  fi
done
if [[ -z "$port" ]]; then
  echo "dev-run: pass --port PORT (an unused port, not 3490)" >&2
  exit 2
fi
if [[ "$port" == "3490" ]]; then
  echo "dev-run: port 3490 is reserved for the installed ubique-hub" >&2
  exit 2
fi

STATE_DIRECTORY="${STATE_DIRECTORY:-$(mktemp -d -t ubique-hub-state.XXXXXX)}"
export STATE_DIRECTORY
echo "dev-run: state in $STATE_DIRECTORY" >&2
exec uv run --quiet --project "$hub" ubique-hub "$@"
