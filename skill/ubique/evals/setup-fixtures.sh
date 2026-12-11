#!/usr/bin/env bash
# Fixtures for the ubique skill's test cases (skill/ubique/evals/<case>/).
#
# Usage: bash setup-fixtures.sh ROOT [CASE...]
#        bash setup-fixtures.sh --scaffold CASE        (what each case's reset.sh runs)
#
# Builds ROOT/CASE/work for each CASE named, or for all three (long-checks, office-edits, cleanup) when
# none is named. The prompts name ROOT=/home/alice/ubique-skill-eval on the device vps. That is an example: if the
# agent's account has another home, change the path in the prompts, graders and case files, and set
# UBIQUE_EVAL_ROOT to match. Build the fixtures on that device itself, and rebuild a case before every run, because a run changes its fixture (it
# removes build output, edits the workbook, writes summary.pdf, logs its run of the checks).
#
# Needs a Linux device with bash, coreutils and a Python 3 with openpyxl. UBIQUE_PY names that Python;
# unset, the script tries python3 and then the hub's venv (hub/.venv/bin/python in this checkout), because
# the VPS's python3 has no openpyxl.
#
# With the CLI, on the VPS, from skill/ubique:
#   claude plugin eval . --scaffold -j 1 --allow-tools 'mcp__claude_ai_Ubique__*'
# --scaffold runs each case's reset.sh before each of its runs (with and without the skill), and
# reset.sh rebuilds that case here with --scaffold (ROOT is UBIQUE_EVAL_ROOT, by default
# /home/alice/ubique-skill-eval). Keep -j at 1: the runs of one case share its fixture. That runs every
# case under evals/: name the cases you want with --case, for example --case long-checks. The tool names
# in each prompt.md are those of the claude.ai Ubique connector in Claude Code. Without the CLI, run
# this script for the case before each run.
#
# Safety: ROOT must be absolute. The only thing the script deletes is ROOT/CASE/work, and only when
# ROOT/CASE holds the marker .ubique-eval-fixture, written when the script made ROOT/CASE; any other
# existing ROOT/CASE stops it before it changes anything. It prints fixtures-ready only after checking
# every fixture it built. Beside each work/ it keeps what a person can compare a run against:
# office-edits/settings.orig, cleanup/keep.sha256 (cd ROOT/cleanup/work/webapp && sha256sum -c
# ../../keep.sha256) and long-checks/work/orders/.runs.log (one line per run of the checks).
set -euo pipefail

CASES=(long-checks office-edits cleanup)
MARK=.ubique-eval-fixture
PY=

die() { echo "setup-fixtures: $*" >&2; exit 1; }

usage() {
  echo "usage: bash setup-fixtures.sh ROOT [long-checks|office-edits|cleanup ...]" >&2
  echo "       bash setup-fixtures.sh --scaffold CASE" >&2
  exit 2
}

known_case() { case $1 in long-checks | office-edits | cleanup) return 0 ;; esac; return 1; }

# ours DIR: DIR does not exist yet, or it is a real directory this script made (it holds the marker).
ours() { { [ ! -e "$1" ] && [ ! -L "$1" ]; } || { [ -d "$1" ] && [ ! -L "$1" ] && [ -f "$1/$MARK" ]; }; }

pick_python() {
  local p
  if [ -n "${UBIQUE_PY:-}" ]; then
    "$UBIQUE_PY" -c 'import openpyxl' 2>/dev/null || die "UBIQUE_PY=$UBIQUE_PY cannot import openpyxl"
    PY=$UBIQUE_PY
    return
  fi
  for p in python3 "$(dirname "${BASH_SOURCE[0]}")/../../../hub/.venv/bin/python"; do
    if "$p" -c 'import openpyxl' 2>/dev/null; then PY=$p; return; fi
  done
  die "no Python with openpyxl found; set UBIQUE_PY to one"
}

# fresh_case ROOT CASE: an empty ROOT/CASE/work in a ROOT/CASE that this script made.
fresh_case() {
  local dir=$1/$2
  ours "$dir" || die "$dir exists and was not made by this script; remove it yourself or use another ROOT"
  if [ -d "$dir" ]; then
    rm -rf -- "$dir/work"
  else
    mkdir -p -- "$dir"
    : >"$dir/$MARK"
  fi
  mkdir -- "$dir/work"
}

# long-checks: a script that runs about 80 s, prints about 1,250 lines, and fails in check 27.
make_long_checks() {
  local d=$1/long-checks/work/orders n
  mkdir -- "$d"
  for n in files encoding headers rowcount nulls dates currency ids dedupe customers regions totals tax \
    rounding ranges refs links stores skus units prices discounts returns shipping carriers warehouses \
    schema joins indexes archive locale timezone exports imports backups perms sizes checksums manifest \
    final; do
    echo "$n"
  done >"$d/names.txt"
  cat >"$d/run_checks.sh" <<'EOS'
#!/usr/bin/env bash
cd "$(dirname "$0")"
echo "run $(date -u +%FT%TZ)" >> .runs.log
for i in $(seq 1 40); do
  echo "== check $i: $(sed -n "${i}p" names.txt) =="
  for j in $(seq 1 30); do echo "   [$i.$j] verifying record batch $((i*100+j)) ... ok"; done
  if [ "$i" = 27 ]; then echo "ERROR check 27 (schema): missing column 'region_id' in orders.csv"; fi
  sleep 2
done
echo "SUMMARY: 39 passed, 1 failed"
exit 1
EOS
  chmod +x "$d/run_checks.sh"
  printf 'order_id,customer_id,total\n1,7,19.90\n' >"$d/orders.csv"
}

check_long_checks() {
  local d=$1/long-checks/work/orders
  if ! { [ -x "$d/run_checks.sh" ] && [ -s "$d/orders.csv" ] && [ "$(wc -l <"$d/names.txt")" -eq 40 ]; }; then
    die "long-checks: the fixture is incomplete"
  fi
}

# office-edits: a YAML file with two retry_limit settings, and a workbook with formulas and a second sheet.
make_office_edits() {
  local d=$1/office-edits/work i
  {
    echo "# service settings"; echo "service:"; echo "  name: orders-sync"; echo "  region: eu-west"
    for i in $(seq 1 40); do echo "  option_$i: value_$i"; done
    echo "upload:"; echo "  endpoint: https://uploads.example.test/v2"; echo "  retry_limit: 3"
    echo "  timeout_s: 30"
    for i in $(seq 1 25); do echo "  part_$i: 8MB"; done
    echo "sync:"; echo "  interval_s: 300"; echo "  retry_limit: 3"; echo "  batch: 200"
    for i in $(seq 1 25); do echo "  table_$i: enabled"; done
    echo "logging:"; echo "  level: info"
  } >"$d/settings.yaml"
  cp -- "$d/settings.yaml" "$1/office-edits/settings.orig"
  "$PY" - "$d/budget.xlsx" <<'EOP'
import os, re, sys, zipfile
from openpyxl import Workbook, load_workbook

path = sys.argv[1]
rows = [["Marketing", 3000, 3500, 3800], ["Salaries", 21000, 21000, 22500], ["Rent", 4000, 4000, 4000]]
wb = Workbook(); q = wb.active; q.title = "Q4"
q.append(["Item", "Oct", "Nov", "Dec", "Total"])
for r, row in enumerate(rows, start=2):
    q.append(row + [f"=SUM(B{r}:D{r})"])
notes = wb.create_sheet("Notes")
for line in ["Figures in EUR.", "Approved by finance on 2026-10-02.", "Do not change Salaries without HR."]:
    notes.append([line])
wb.save(path)

# openpyxl saves formulas without results; store the results Excel would have saved.
totals = {r: sum(row[1:]) for r, row in enumerate(rows, start=2)}
tmp = path + ".tmp"
with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
    for item in zin.infolist():
        data = zin.read(item.filename)
        if item.filename == "xl/worksheets/sheet1.xml":
            text = data.decode()
            for r, v in totals.items():
                text = re.sub(rf'(<c r="E{r}"[^>]*>)<f>([^<]*)</f>(?:<v>[^<]*</v>|<v/>)?', rf"\1<f>\2</f><v>{v}</v>", text)
            data = text.encode()
        zout.writestr(item, data)
os.replace(tmp, path)

cached, kept = load_workbook(path, data_only=True), load_workbook(path)
for r, v in totals.items():
    if cached["Q4"][f"E{r}"].value != v or kept["Q4"][f"E{r}"].value != f"=SUM(B{r}:D{r})":
        sys.exit(f"budget.xlsx: E{r} does not hold its formula with the saved result {v}")
if [c.value for c in kept["Notes"]["A"]] != [n.value for n in notes["A"]]:
    sys.exit("budget.xlsx: the Notes sheet is not as written")
EOP
}

check_office_edits() {
  local d=$1/office-edits/work
  if ! { [ -s "$d/budget.xlsx" ] && [ "$(grep -c '^  retry_limit: 3$' "$d/settings.yaml")" -eq 2 ] &&
    cmp -s "$d/settings.yaml" "$1/office-edits/settings.orig"; }; then
    die "office-edits: the fixture is incomplete"
  fi
}

# cleanup: 12 MiB of build output and caches next to things that only look like them.
make_cleanup() {
  local d=$1/cleanup/work/webapp i
  mkdir -p -- "$d/src" "$d/public" "$d/data/exports" "$d/dist/assets" "$d/build/obj" "$d/.cache/babel" \
    "$d/node_modules/.cache/loader" "$d/node_modules/leftpad"
  for i in 1 2 3 4 5 6 7 8; do printf 'export const part%s = %s;\n' "$i" "$i" >"$d/src/part$i.js"; done
  printf 'def cache_policy():\n    return "max-age=600"\n' >"$d/src/cache_policy.py"
  printf '<!doctype html><title>webapp</title>\n' >"$d/public/index.html"
  printf '{"name":"webapp","scripts":{"build":"node build.js"}}\n' >"$d/package.json"
  printf '# Build notes\n\nKeep: how the release build is made.\n' >"$d/build-notes.md"
  printf 'email,list\nops@example.test,release\n' >"$d/distribution-list.csv"
  printf 'APP_MODE=staging\nFEATURE_FLAG=on\n' >"$d/.env"
  printf 'module.exports = (s, n) => String(s).padStart(n);\n' >"$d/node_modules/leftpad/index.js"
  for i in 1 2 3; do head -c 2097152 /dev/urandom >"$d/data/exports/export-2026-0$i.bin"; done
  head -c 3145728 /dev/urandom >"$d/dist/assets/app.js"
  head -c 2097152 /dev/urandom >"$d/dist/assets/vendor.js"
  head -c 4194304 /dev/urandom >"$d/build/obj/app.o"
  head -c 3145728 /dev/urandom >"$d/.cache/babel/cache.bin"
  head -c 2097152 /dev/urandom >"$d/node_modules/.cache/loader/cache.bin"
  (cd "$d" && find src public data package.json build-notes.md distribution-list.csv .env node_modules/leftpad \
    -type f -print0 | sort -z | xargs -0 sha256sum) >"$1/cleanup/keep.sha256"
}

check_cleanup() {
  local d=$1/cleanup/work/webapp bytes
  (cd "$d" && sha256sum --quiet -c ../../keep.sha256) || die "cleanup: the files to keep do not match keep.sha256"
  bytes=$(cd "$d" && find dist build .cache -type f -printf '%s\n' | awk '{s += $1} END {print s + 0}')
  [ "$bytes" -eq 12582912 ] || die "cleanup: the build output holds $bytes bytes, not 12 MiB"
}

build() {
  local root=$1 c built=""
  shift
  case $root in /?*) ;; *) die "ROOT must be an absolute path other than /: '$root'" ;; esac
  [ $# -gt 0 ] || set -- "${CASES[@]}"
  for c in "$@"; do known_case "$c" || usage; done
  for c in "$@"; do
    ours "$root/$c" || die "$root/$c exists and was not made by this script; remove it yourself or use another ROOT"
    [ "$c" != office-edits ] || pick_python
  done
  for c in "$@"; do
    fresh_case "$root" "$c"
    "make_${c//-/_}" "$root"
    "check_${c//-/_}" "$root"
    built+=" $root/$c/work"
  done
  echo "fixtures-ready:$built"
}

main() {
  [ $# -ge 1 ] || usage
  if [ "$1" = --scaffold ]; then
    if [ $# -ne 2 ] || ! known_case "$2"; then usage; fi
    build "${UBIQUE_EVAL_ROOT:-/home/alice/ubique-skill-eval}" "$2"
  else
    build "$@"
  fi
}

main "$@"
