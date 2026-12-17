#!/usr/bin/env bash
# Run what .github/workflows/ci.yml runs, on this machine, before pushing to main or tagging a release:
#   - ty and ruff, the built wheel's contents, and whether the shipped nsh bundle matches a fresh build
#   - `nsh check tui-nsh` and `nsh test tui-nsh`
#   - the unit tests on this machine, once per Python version in the CI matrix
#   - the unit tests on Linux in Docker, once per Python version, as a non-root user with bubblewrap working
#
# Usage: scripts/ci_local.sh [--no-docker]
#
# Exit status: 0 when every check ran and passed, 1 when one failed, 3 when none failed but some couldn't run (nsh
# not installed, Docker not running), so a partial run never reads as a full pass. --no-docker is a deliberate skip.
#
# Python versions come from the `python: "X.Y"` entries in ci.yml, so a new matrix entry is picked up here too.
# Host test runs stay in the foreground on purpose: a job started with `&` in a non-interactive shell inherits an
# ignored SIGINT, Python then never raises KeyboardInterrupt, and the interrupt tests fail for no real reason.
#
# Docker notes: containers run --privileged so bubblewrap can create namespaces. Docker Desktop's kernel won't let an
# unprivileged user set up the sandbox's network namespace, so bwrap is made setuid inside the throwaway container;
# CI's Ubuntu runner does the same work unprivileged. The repo is mounted read-only and copied in, so uncommitted
# changes are tested and nothing is written back.
set -uo pipefail

cd "$(dirname "$0")/.."
repo=$PWD
use_docker=1
case "${1:-}" in
  "") ;;
  --no-docker) use_docker=0 ;;
  *) echo "usage: $0 [--no-docker]" >&2; exit 2 ;;
esac
(( $# <= 1 )) || { echo "usage: $0 [--no-docker]" >&2; exit 2; }

pythons=$(grep -oE 'python: "[0-9]+\.[0-9]+"' .github/workflows/ci.yml | grep -oE '[0-9]+\.[0-9]+' | awk '!seen[$0]++')
[[ -n "$pythons" ]] || { echo "no python versions found in .github/workflows/ci.yml" >&2; exit 2; }

logs=$(mktemp -d "${TMPDIR:-/tmp}/waza-ci-local.XXXXXX")
declare -a names=() results=()
record() { names+=("$1"); results+=("$2"); }

run_step() { # name, command...
  local name=$1; shift
  local log="$logs/${name//[^A-Za-z0-9._-]/_}.log"
  printf '%-34s ' "$name"
  if "$@" >"$log" 2>&1; then echo ok; record "$name" ok; else echo "FAILED  ($log)"; record "$name" "FAILED  $log"; fi
}

linux_job() { # python version; runs in the background, writes its log, exit status in a .rc file
  local py=$1 log="$logs/linux-$py.log"
  docker run --rm -i --privileged -v "$repo":/src:ro "python:$py-bookworm" bash -s >"$log" 2>&1 <<'EOF'
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq bubblewrap git >/dev/null
chmod u+s /usr/bin/bwrap
useradd -m ci && mkdir -p /home/ci/w
tar -C /src --exclude=./.venv --exclude=./tui-nsh/.nsh --exclude=./dist -cf - . | tar -C /home/ci/w -xf -
chown -R ci:ci /home/ci
su ci -c 'cd /home/ci/w && git config --global --add safe.directory "*" \
  && python -m venv /home/ci/venv && /home/ci/venv/bin/pip install -q -e . \
  && /home/ci/venv/bin/python -c "from waza import sandbox; print(\"sandbox backend:\", sandbox.backend())" \
  && /home/ci/venv/bin/python -m unittest discover -s tests'
EOF
  echo $? >"$logs/linux-$py.rc"
}

# Linux jobs first, in the background (container processes don't inherit this shell's signal state).
docker_pids=()
if (( use_docker )); then
  if ! docker info >/dev/null 2>&1; then
    record "tests (Linux, Docker)" "SKIPPED  docker isn't running"
    use_docker=0
  else
    for py in $pythons; do linux_job "$py" & docker_pids+=($!); done
    echo "Linux jobs started in Docker for Python: $(echo $pythons)"
  fi
fi

run_step "ty" uvx ty check
run_step "ruff" uvx ruff check --select F,B src tests scripts examples

version_check() {
  local v base_v
  v=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' src/waza/__init__.py)
  [[ -n "$v" ]] || { echo "could not parse __version__ from src/waza/__init__.py"; return 1; }
  base_v="${v%%.post*}"
  if ! echo "$v" | grep -Eq '(dev|a|b|rc)[0-9]*(\.post[0-9]+)?$'; then
    grep -Fq "## [$v]" CHANGELOG.md || grep -Fq "## [$base_v]" CHANGELOG.md || { echo "CHANGELOG.md missing $v"; return 1; }
    grep -Fq "id=\"v$v\"" site/changelog.html || grep -Fq "id=\"v$base_v\"" site/changelog.html || { echo "site/changelog.html missing $v"; return 1; }
    grep -Fq "Changelog (v$v)" site/index.html || grep -Fq "Changelog (v$base_v)" site/index.html || { echo "site/index.html missing $v"; return 1; }
  fi
  grep -Fq "\"version\": \"$v\"" tui-nsh/nsh.json || { echo "tui-nsh/nsh.json missing $v"; return 1; }
  grep -Fq "version: \"$v\"" tui-nsh/App.tsx || { echo "tui-nsh/App.tsx missing version: \"$v\""; return 1; }
  grep -Fq "signal(\"$v\")" tui-nsh/App.tsx || { echo "tui-nsh/App.tsx missing signal(\"$v\")"; return 1; }
  grep -Fq "waza $v" tui-nsh/App.test.tsx || { echo "tui-nsh/App.test.tsx missing waza $v"; return 1; }
  grep -Fq "version: \"$v\"" tui-nsh/App.test.tsx || { echo "tui-nsh/App.test.tsx missing version: \"$v\""; return 1; }
  grep -Fq "$v" src/waza/nsh_tui/bundle.js || { echo "src/waza/nsh_tui/bundle.js missing $v"; return 1; }
}
run_step "version consistency" version_check

wheel_check() {
  local out="$logs/dist"
  rm -rf "$out" && uv build -q --wheel -o "$out" && python3 - "$out" <<'PY'
import glob, sys, zipfile
wheels = glob.glob(sys.argv[1] + "/*.whl")
assert len(wheels) == 1, wheels
names = set(zipfile.ZipFile(wheels[0]).namelist())
for req in ("waza/updater.py", "waza/cloud_sandbox.py", "waza/_ignore.py", "waza/_session.py",
            "waza/nsh_tui/bundle.js", "waza/nsh_tui/app.json", "waza/nsh_tui/capabilities.json"):
    assert req in names, f"missing {req} from wheel"
bad = [n for n in names if n.endswith((".map", ".nshc"))]
assert not bad, f"stale build artifacts in wheel: {bad}"
PY
}
run_step "wheel contents" wheel_check

if command -v nsh >/dev/null 2>&1; then
  bundle_check() {
    local host_v ci_v local_v out_dir="$logs/nsh-out"
    host_v=$(sed -n 's/^NSH_VERSION = "\(.*\)"/\1/p' src/waza/nsh_host.py)
    ci_v=$(sed -n 's/^[[:space:]]*NSH_VERSION: "\(.*\)"/\1/p' .github/workflows/ci.yml | head -n 1)
    if [[ -z "$host_v" || -z "$ci_v" || "$host_v" != "$ci_v" ]]; then
      echo "ci.yml NSH_VERSION ($ci_v) != src/waza/nsh_host.py ($host_v)"
      return 1
    fi
    local_v=$(nsh --version 2>&1 || true)
    if [[ "$local_v" != *"$host_v"* ]]; then
      echo "local nsh ($local_v) does not match pinned NSH_VERSION ($host_v)"
      return 1
    fi
    rm -rf "$out_dir"
    nsh build --release -o "$out_dir" tui-nsh || return 1
    for f in bundle.js app.json capabilities.json; do
      cmp -s "$out_dir/$f" "src/waza/nsh_tui/$f" \
        || { echo "src/waza/nsh_tui/$f is stale: run (cd tui-nsh && nsh build --release) && cp tui-nsh/.nsh/out/{bundle.js,app.json,capabilities.json} src/waza/nsh_tui/"; return 1; }
    done
  }
  run_step "nsh bundle up to date" bundle_check
  run_step "nsh check" nsh check tui-nsh
  run_step "nsh test" nsh test tui-nsh
else
  record "nsh bundle up to date" "SKIPPED  nsh not installed"
  record "nsh check" "SKIPPED  nsh not installed"
  record "nsh test" "SKIPPED  nsh not installed"
fi

for py in $pythons; do
  run_step "tests ($(uname -s), Python $py)" \
    env PYTHONDONTWRITEBYTECODE=1 uv run -q -p "$py" --isolated --with-editable . python -m unittest discover -s tests
done

if (( use_docker )); then
  for pid in "${docker_pids[@]}"; do wait "$pid"; done
  for py in $pythons; do
    name="tests (Linux, Python $py)"
    printf '%-34s ' "$name"
    if [[ "$(cat "$logs/linux-$py.rc" 2>/dev/null)" == 0 ]]; then echo ok; record "$name" ok
    else echo "FAILED  ($logs/linux-$py.log)"; record "$name" "FAILED  $logs/linux-$py.log"; fi
  done
fi

failed=0 skipped=0
for i in "${!names[@]}"; do
  case "${results[$i]}" in ok) ;; SKIPPED*) skipped=1 ;; *) failed=1 ;; esac
done
if (( skipped )); then
  echo; echo "Didn't run (CI does run these):"
  for i in "${!names[@]}"; do [[ "${results[$i]}" == SKIPPED* ]] && echo "  ${names[$i]}: ${results[$i]#SKIPPED  }"; done
fi
if (( failed )); then
  echo; echo "Failures (the last lines of each log):"
  for i in "${!names[@]}"; do
    [[ "${results[$i]}" == FAILED* ]] || continue
    log=${results[$i]#FAILED  }
    echo "--- ${names[$i]}"
    summary=$(grep -E '^(FAIL|ERROR):|^Ran |^FAILED|Error' "$log" | tail -15 || true)
    if [[ -n "$summary" ]]; then printf '%s\n' "$summary"; else tail -20 "$log"; fi
  done
  exit 1
fi
if (( skipped )); then echo; echo "No failures, but not everything ran. Logs: $logs"; exit 3; fi
echo; echo "All checks passed. Logs: $logs"
