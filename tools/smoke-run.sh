#!/usr/bin/env bash
# Run the workflow in analyses.yml (or another configuration file) from
# start to finish with gwf's local backend and check that every target
# completes. CI runs it on the example data; run it yourself with
# `pixi run smoke`.
#
# usage: tools/smoke-run.sh [timeout-seconds [config]]
#   timeout-seconds  default 600
#   config           default analyses.yml. A smaller configuration for
#                    modules whose example takes long; its paths are relative
#                    to the module folder, like those of analyses.yml.
#
# Starts a pool of local workers on a free port of 127.0.0.1, which it sets
# in .gwfconf.json for the duration of the run and then restores. Outputs that
# exist already count as done: delete steps/ first for a run from scratch.
set -euo pipefail
cd "$(dirname "$0")/.."
timeout=${1:-600}
export GWF_ANALYSES=${2:-analyses.yml}

python _gwfmodule.py install-envs "$GWF_ANALYSES" --root .

conf=.gwfconf.json
backup=$(mktemp)
had_conf=false
if [ -f "$conf" ]; then cp "$conf" "$backup"; had_conf=true; fi
workers=""
cleanup() {
  if [ -n "$workers" ]; then kill "$workers" 2>/dev/null || true; wait "$workers" 2>/dev/null || true; fi
  if $had_conf; then cp "$backup" "$conf"; else rm -f "$conf"; fi
  rm -f "$backup"
}
trap cleanup EXIT
trap "exit 130" INT TERM

port=$(python -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
gwf config set backend.local.port "$port" >/dev/null
gwf config set backend.local.host 127.0.0.1 >/dev/null
mkdir -p .gwf
gwf -b local workers -n 2 -p "$port" -h 127.0.0.1 > .gwf/smoke-workers.log 2>&1 &
workers=$!
sleep 3
if ! kill -0 "$workers" 2>/dev/null; then
  cat .gwf/smoke-workers.log >&2
  echo "smoke run: the workers did not start" >&2
  exit 1
fi

gwf -b local run

count() { gwf -b local status "$@" | grep -c . || true; }
start=$(date +%s)
while true; do
  pending=$(count -s shouldrun -s submitted -s running)
  failed=$(count -s failed -s cancelled)
  if [ "$failed" -gt 0 ]; then
    gwf -b local status
    # Show what went wrong, so a CI log says it without a rerun. Targets
    # cancelled because an upstream target failed have no logs.
    for target in $(gwf -b local status -s failed -s cancelled | awk '{print $2}'); do
      for stream in stdout stderr; do
        log=.gwf/logs/$target.$stream
        if [ -s "$log" ]; then
          echo "--- $log (last 100 lines)" >&2
          tail -n 100 "$log" >&2
        fi
      done
    done
    echo "smoke run: $failed target(s) failed" >&2
    exit 1
  fi
  if [ "$pending" -eq 0 ]; then break; fi
  if [ $(( $(date +%s) - start )) -gt "$timeout" ]; then
    gwf -b local status
    echo "smoke run: timed out after ${timeout}s" >&2
    exit 1
  fi
  sleep 2
done
gwf -b local status
echo "smoke run: all targets completed"
