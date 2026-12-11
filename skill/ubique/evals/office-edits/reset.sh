#!/usr/bin/env bash
# Scaffold for `claude plugin eval --scaffold`: rebuilds this case's fixture on the device before each
# run, so that no run sees another run's changes. ../setup-fixtures.sh says what it needs.
set -euo pipefail
here=$(cd -- "$(dirname -- "$0")" && pwd)
exec bash "$here/../setup-fixtures.sh" --scaffold "$(basename -- "$here")"
