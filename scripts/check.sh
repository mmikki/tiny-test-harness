#!/bin/sh
# Run the project's quality checks locally, the same way CI does
# (docs/maintaining.md, section 3). Everything runs in the test container.
#
#   scripts/check.sh                 # the CI checks: lint types unit samples package secrets
#   scripts/check.sh quick           # lint, types and the harness tests: about a minute
#   scripts/check.sh release         # CI on 3.11 to 3.13, dependencies, bugs, stability, performance: about 35 min
#   scripts/check.sh lint unit       # any steps, in this order
#   scripts/check.sh fix             # format the code, apply safe lint fixes, write docs/api-reference.md
#
# Steps:
#   lint       ruff check, ruff format --check, and docs/api-reference.md is up to date
#   types      mypy on src/
#   unit       the harness's own tests, with the 90% coverage gate
#   samples    the sample applications' suites, with key files and with keys in a token
#   package    build the package, install it into a clean environment, run a smoke test
#   secrets    no key, token or password in the files or in any commit
#   dependencies  no known vulnerability in the Python packages used (asks PyPI)
#   bugs       the bug matrix: every injected bug must be caught as declared (about 8 min)
#   stability  the whole suite several times, with no failure
#   performance  records and delays at 500 messages a second, with MQTT and then HTTP, against
#              QUA-1 and QUA-2 (a minute each; 10 minutes each in release). Its figures are in .check/performance.log.
#   fix        ruff format, ruff check --fix, and docs/api-reference.md (not part of any group)
#
# Options (environment variables):
#   PYTHON=3.11            the Python version for every step (default 3.13)
#   PYTHONS="3.11 3.12"    the versions for the unit step (default: $PYTHON)
#   GATEWAY_KEY_STORAGE    file or pkcs11: run the samples step in one mode only
#   STABILITY_RUNS=5       how many times the stability step runs the suite
#   PERFORMANCE_SECONDS=60 how long the performance step sends messages, with each protocol
#   JOBS=6                 suite runs at the same time in the bugs and stability steps
#                          (default: the number of processors, at most 6)
#   PARALLEL=0             run the steps one at a time (default 1, see below)
#   VERBOSE=1              show every step's output, not only the output of failures;
#                          runs the steps one at a time
#
# lint, types, package, secrets, dependencies, unit for each Python and samples
# for each key store
# don't depend on each other, so they run at the same time, each in its own
# container: every container has its own network, so the brokers' ports can't
# clash. bugs, stability, performance and fix run alone, in the order given, as each uses
# the whole machine or changes the files.
#
# Each step's output is kept in .check/<step>.log (unit-3.13.log, samples-file.log
# for the split steps), and its journal in .check/<step>.db. The exit status is
# 0 only if every step passed.
set -u
cd "$(dirname "$0")/.."

python="${PYTHON:-3.13}"
pythons="${PYTHONS:-$python}"
mkdir -p .check

image_for() {
    image="localhost/tiny-test-harness-test:py$1"
    podman build --quiet --build-arg "PYTHON=$1" --tag "$image" --file Containerfile . >/dev/null || return 1
    echo "$image"
}

in_container() {
    image=$(image_for "$python") || return 1
    podman run --rm --init --volume "$PWD:/work:Z" "$image" sh -c "$1"
}

step_lint() {
    in_container "ruff check src tests examples scripts && ruff format --check src tests examples scripts \
        && python scripts/api_reference.py --check"
}
step_types() { in_container "mypy"; }
step_fix() {
    in_container "ruff format src tests examples scripts && ruff check --fix src tests examples scripts \
        && python scripts/api_reference.py"
}

# unit and samples are split into one step per Python and per key store.
step_unit() { PYTHON="$1" scripts/coverage.sh; }

step_samples() {
    GATEWAY_KEY_STORAGE="$1" PYTHON="$python" scripts/podman-test.sh -q -p no:cacheprovider \
        tests/sensor_gateway tests/comparison tests/test_telemetry_uploader.py
}

step_package() { PYTHON="$python" scripts/check-package.sh; }

# The bugs and stability steps run whole suites in parallel: the tests mostly
# wait, so the runs overlap well, and the extra load is part of the test.
jobs="${JOBS:-$(n=$(nproc); [ "$n" -gt 6 ] && n=6; echo "$n")}"

step_bugs() {
    in_container "python scripts/bug_matrix.py --check --jobs $jobs --out /work/.bug-matrix/latest"
}

step_secrets() { scripts/scan-secrets.sh; }
step_dependencies() { PYTHON="$python" scripts/audit-dependencies.sh; }

# Clean runs only: the matrix fails a run without bugs on any failure.
# It also shows the limits on processes and threads, and the most it used,
# so that a run that fails with "can't start new thread" shows what ran out (#48).
step_stability() {
    in_container "
        echo \"limits: pids.max \$(cat /sys/fs/cgroup/pids.max 2>/dev/null || echo unknown),\" \
            \"max processes \$(awk '/Max processes/ {print \$3}' /proc/self/limits), threads-max \$(cat /proc/sys/kernel/threads-max), processors \$(nproc)\"
        (peak=0; while :; do
            n=\$(ls -d /proc/[0-9]*/task/* 2>/dev/null | wc -l)
            if [ \"\$n\" -gt \"\$peak\" ]; then peak=\$n; echo \"\$n at \$(date +%T)\" >/tmp/peak; fi
            sleep 0.2
        done) &
        python scripts/bug_matrix.py --check --bugs '' --runs ${STABILITY_RUNS:-5} --jobs $jobs \
            --out /work/.bug-matrix/stability tests
        status=\$?
        echo \"most processes and threads at once: \$(cat /tmp/peak 2>/dev/null || echo unknown)\"
        exit \$status"
}

# Alone, as anything else on the computer distorts it.
step_performance() {
    in_container "status=0
        for protocol in mqtt http; do
            python scripts/performance.py --protocol \$protocol --seconds ${PERFORMANCE_SECONDS:-60} || status=\$?
        done
        exit \$status"
}

# Groups of steps.
steps=""
for argument in "${@:-ci}"; do
    case "$argument" in
        ci) steps="$steps lint types unit samples package secrets" ;;
        quick) steps="$steps lint types unit" ;;
        release)
            pythons="3.11 3.12 3.13"
            PERFORMANCE_SECONDS="${PERFORMANCE_SECONDS:-600}"
            steps="$steps lint types unit samples package secrets dependencies bugs stability performance"
            ;;
        lint | types | unit | samples | package | secrets | dependencies | bugs | stability | performance | fix)
            steps="$steps $argument"
            ;;
        -h | --help | help)
            sed -n '2,/^set -u/p' "$0" | sed '$d; s/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "unknown step: $argument (see scripts/check.sh --help)" >&2
            exit 2
            ;;
    esac
done

# The steps as run: unit and samples split, by Python and by key store.
runs=""
for step in $steps; do
    case "$step" in
        unit) for version in $pythons; do runs="$runs unit-$version"; done ;;
        samples) for storage in ${GATEWAY_KEY_STORAGE:-file pkcs11}; do runs="$runs samples-$storage"; done ;;
        *) runs="$runs $step" ;;
    esac
done

# The images are built first, one at a time, so the steps only find them.
# The secrets step doesn't use them.
versions="$python $pythons"
[ "$runs" != " secrets" ] || versions=""
for version in $versions; do
    image_for "$version" >/dev/null || { echo "could not build the test image for Python $version" >&2; exit 1; }
done

run() {
    case "$1" in
        unit-*) step_unit "${1#unit-}" ;;
        samples-*) step_samples "${1#samples-}" ;;
        *) "step_$1" ;;
    esac
}

# Runs one step, its output to its log; writes "<status> <seconds>" to .check/<step>.result.
run_logged() {
    start=$(date +%s)
    TTH_JOURNAL="/work/.check/$1.db" run "$1" >".check/$1.log" 2>&1
    echo "$? $(($(date +%s) - start))" >".check/$1.result"
}

summary=""
failed=0
report() { # step status seconds
    if [ "$2" -eq 0 ]; then
        result="passed"
    else
        result="FAILED"
        failed=1
    fi
    printf '%-14s %s in %ss\n' "$1" "$result" "$3"
    if [ "$2" -ne 0 ] && [ "${VERBOSE:-}" != 1 ]; then
        echo "    last lines of .check/$1.log:"
        tail -n 25 ".check/$1.log" | sed 's/^/    | /'
    fi
    summary="$summary$(printf '\n  %-14s %s (%ss)' "$1" "$result" "$3")"
}

# Starts the waiting steps together, and reports them when all have finished.
batch=""
flush() {
    [ -n "$batch" ] || return 0
    echo "running together:$batch"
    # Not "step": a function's variables are the script's, and the main loop's
    # step must survive this call.
    for queued in $batch; do
        rm -f ".check/$queued.db" ".check/$queued.db-wal" ".check/$queued.db-shm"
        run_logged "$queued" &
    done
    wait
    for queued in $batch; do
        read -r status seconds <".check/$queued.result"
        report "$queued" "$status" "$seconds"
    done
    batch=""
}

started=$(date +%s)
for step in $runs; do
    case "$step" in
        lint | types | package | secrets | dependencies | unit-* | samples-*) together=1 ;;
        *) together=0 ;;
    esac
    if [ "$together" = 1 ] && [ "${PARALLEL:-1}" != 0 ] && [ "${VERBOSE:-}" != 1 ]; then
        batch="$batch $step"
        continue
    fi
    flush
    rm -f ".check/$step.db" ".check/$step.db-wal" ".check/$step.db-shm"
    if [ "${VERBOSE:-}" = 1 ]; then
        echo "--- $step"
        start=$(date +%s)
        # A pipe hides the step's status, so the step writes it to a file.
        { TTH_JOURNAL="/work/.check/$step.db" run "$step" 2>&1; echo $? >".check/$step.result"; } | tee ".check/$step.log"
        status=$(cat ".check/$step.result")
        report "$step" "$status" "$(($(date +%s) - start))"
    else
        printf 'running: %s\n' "$step"
        run_logged "$step"
        read -r status seconds <".check/$step.result"
        report "$step" "$status" "$seconds"
    fi
done
flush

echo
echo "Summary:$summary"
echo "  wall time      $(($(date +%s) - started))s"
exit "$failed"
