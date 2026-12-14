#!/usr/bin/env bash
# Run what .github/workflows/ci.yml runs, on this machine, before pushing to main or tagging a release:
#   - ty and ruff, the built wheel's contents, and whether the shipped nsh bundle matches a fresh build
#   - `nsh test tui-nsh`
#   - the unit tests on this machine, once per Python version in the CI matrix
#   - the unit tests on Linux in Docker, once per Python version, as a non-root user with bubblewrap working
#
# Usage: scripts/ci_local.sh [--no-docker]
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
[[ "${1:-}" == "--no-docker" ]] && use_docker=0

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
    echo "docker isn't running; skipping the Linux jobs (pass --no-docker to silence this)" >&2
    use_docker=0
  else
    for py in $pythons; do linux_job "$py" & docker_pids+=($!); done
    echo "Linux jobs started in Docker for Python: $(echo $pythons)"
  fi
fi

run_step "ty" uvx ty check
run_step "ruff" uvx ruff check --select F,B src tests scripts examples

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
    (cd tui-nsh && nsh build --release) || return 1
    for f in bundle.js app.json capabilities.json; do
      cmp -s "tui-nsh/.nsh/out/$f" "src/waza/nsh_tui/$f" \
        || { echo "src/waza/nsh_tui/$f is stale: run nsh build --release and copy tui-nsh/.nsh/out/$f"; return 1; }
    done
  }
  run_step "nsh bundle up to date" bundle_check
  run_step "nsh test" nsh test tui-nsh
else
  echo "nsh not found; skipping the nsh checks" >&2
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

failed=0
for i in "${!names[@]}"; do [[ "${results[$i]}" == ok ]] || failed=1; done
if (( failed )); then
  echo; echo "Failures (the last lines of each log):"
  for i in "${!names[@]}"; do
    [[ "${results[$i]}" == ok ]] && continue
    log=${results[$i]#FAILED  }
    echo "--- ${names[$i]}"; grep -E '^(FAIL|ERROR):|^Ran |^FAILED|Error' "$log" | tail -15
  done
  exit 1
fi
echo; echo "All checks passed. Logs: $logs"
