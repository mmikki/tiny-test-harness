#!/bin/sh
# Run the project's quality checks locally, the same way CI does
# (docs/productization.md, section 3). Everything runs in the test container.
#
#   scripts/check.sh                 # the CI checks: lint types unit samples package
#   scripts/check.sh quick           # lint, types and the harness tests: about a minute
#   scripts/check.sh release         # CI on 3.11 to 3.13, bug matrix, stability: about 15 min
#   scripts/check.sh lint unit       # any steps, in this order
#   scripts/check.sh fix             # format the code and apply safe lint fixes
#
# Steps:
#   lint       ruff check and ruff format --check
#   types      mypy on src/
#   unit       the harness's own tests, with the 90% coverage gate
#   samples    the sample applications' suites, with key files and with keys in a token
#   package    build the package, install it into a clean environment, run a smoke test
#   bugs       the bug matrix: every injected bug must be caught as declared (about 6 min)
#   stability  the whole suite several times, with no failure
#   fix        ruff format, and ruff check --fix (not part of any group)
#
# Options (environment variables):
#   PYTHON=3.11            the Python version for every step (default 3.13)
#   PYTHONS="3.11 3.12"    the versions for the unit step (default: $PYTHON)
#   GATEWAY_KEY_STORAGE    file or pkcs11: run the samples step in one mode only
#   STABILITY_RUNS=5       how many times the stability step runs the suite
#   JOBS=6                 suite runs at the same time in the bugs and stability steps
#                          (default: the number of processors, at most 6)
#   VERBOSE=1              show every step's output, not only the output of failures
#
# Each step's output is kept in .check/<step>.log. The exit status is 0 only if
# every step passed.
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

step_lint() { in_container "ruff check src tests examples scripts && ruff format --check src tests examples scripts"; }
step_types() { in_container "mypy"; }
step_fix() { in_container "ruff format src tests examples scripts && ruff check --fix src tests examples scripts"; }

step_unit() {
    for version in $pythons; do
        echo "--- Python $version"
        PYTHON="$version" scripts/coverage.sh || return 1
    done
}

step_samples() {
    for storage in ${GATEWAY_KEY_STORAGE:-file pkcs11}; do
        echo "--- keys in: $storage"
        GATEWAY_KEY_STORAGE="$storage" PYTHON="$python" scripts/podman-test.sh -q -p no:cacheprovider \
            tests/sensor_gateway tests/comparison tests/test_telemetry_uploader.py || return 1
    done
}

step_package() { PYTHON="$python" scripts/check-package.sh; }

# The bugs and stability steps run whole suites in parallel: the tests mostly
# wait, so the runs overlap well, and the extra load is part of the test.
jobs="${JOBS:-$(n=$(nproc); [ "$n" -gt 6 ] && n=6; echo "$n")}"

step_bugs() {
    in_container "python scripts/bug_matrix.py --check --jobs $jobs --out /work/.bug-matrix/latest"
}

# Clean runs only: the matrix fails a run without bugs on any failure.
step_stability() {
    in_container "python scripts/bug_matrix.py --check --bugs '' --runs ${STABILITY_RUNS:-5} --jobs $jobs \
        --out /work/.bug-matrix/stability tests"
}

# Groups of steps.
steps=""
for argument in "${@:-ci}"; do
    case "$argument" in
        ci) steps="$steps lint types unit samples package" ;;
        quick) steps="$steps lint types unit" ;;
        release)
            pythons="3.11 3.12 3.13"
            steps="$steps lint types unit samples package bugs stability"
            ;;
        lint | types | unit | samples | package | bugs | stability | fix) steps="$steps $argument" ;;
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

summary=""
failed=0
for step in $steps; do
    log=".check/$step.log"
    printf '%-10s ' "$step"
    start=$(date +%s)
    if [ "${VERBOSE:-}" = 1 ]; then
        echo
        # A pipe hides the step's status, so the step writes it to a file.
        { "step_$step" 2>&1; echo $? >.check/status; } | tee "$log"
        status=$(cat .check/status)
    else
        "step_$step" >"$log" 2>&1
        status=$?
    fi
    seconds=$(($(date +%s) - start))
    if [ "$status" -eq 0 ]; then
        result="passed"
    else
        result="FAILED"
        failed=1
    fi
    printf '%s in %ss\n' "$result" "$seconds"
    if [ "$status" -ne 0 ] && [ "${VERBOSE:-}" != 1 ]; then
        echo "    last lines of $log:"
        tail -n 25 "$log" | sed 's/^/    | /'
    fi
    summary="$summary$(printf '\n  %-10s %s (%ss)' "$step" "$result" "$seconds")"
done

echo
echo "Summary:$summary"
exit "$failed"
