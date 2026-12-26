#!/bin/sh
# Measure the harness's performance without and with a change, in turn, and
# compare the medians (scripts/performance_compare.py has the rules):
#
#   scripts/performance-compare.sh CHANGED [RUNS] [SECONDS] [PROTOCOL]
#
# CHANGED is another working copy of this project, which holds the change.
# RUNS of each version (default 5), SECONDS each (default 600): about 1 hour
# 50 minutes. PROTOCOL is mqtt (default) or http. The results are in .check/performance-compare/.
#
# Other programs disturb it. scripts/performance-reserved.sh runs it on
# processors that nothing else uses.
set -eu
cd "$(dirname "$0")/.."
changed=$(cd "${1:?which working copy holds the change?}" && pwd)
runs=${2:-5}
seconds=${3:-600}
protocol=${4:-mqtt}
[ -f "$changed/src/tiny_test_harness/journal.py" ] || { echo "$changed isn't a copy of this project" >&2; exit 2; }

image=localhost/tiny-test-harness-test:performance
podman build --quiet --tag "$image" --file Containerfile . >/dev/null
out=.check/performance-compare
rm -rf "$out"
mkdir -p "$out"

# Its own cgroup isn't needed, and would leave the processors reserved for it.
measure() { # name source
    printf '%s  %s  ' "$(date +%T)" "$1"
    podman --cgroup-manager=cgroupfs run --rm --init --cgroups=disabled \
        --volume "$PWD:/work:Z" --volume "$2/src:/work/src:ro" "$image" \
        python scripts/performance.py --protocol "$protocol" --seconds "$seconds" --json "/work/$out/$1.json" >"$out/$1.log" 2>&1 || true
    tail -n 1 "$out/$1.log"
}

n=1
while [ "$n" -le "$runs" ]; do
    # Which one goes first changes each time, so a slow drift favours neither.
    if [ $((n % 2)) = 1 ]; then
        measure "without-$n" "$PWD"
        measure "with-$n" "$changed"
    else
        measure "with-$n" "$changed"
        measure "without-$n" "$PWD"
    fi
    n=$((n + 1))
done
echo
podman --cgroup-manager=cgroupfs run --rm --cgroups=disabled --volume "$PWD:/work:Z" "$image" \
    python scripts/performance_compare.py "$out"
