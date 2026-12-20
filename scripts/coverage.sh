#!/bin/sh
# Measure the harness's coverage by its own tests, in the test container, and
# check every module against the target (docs/maintaining.md, section 2).
#
#   scripts/coverage.sh            # report, and fail below the targets
#
# The sample applications' suites are integration evidence, not unit tests,
# so they don't count: tests/sensor_gateway, tests/comparison and
# tests/test_telemetry_uploader.py.
set -eu
cd "$(dirname "$0")/.."

# PYTHON chooses the Python version, for example PYTHON=3.11. Default: 3.13.
python="${PYTHON:-3.13}"
image="localhost/tiny-test-harness-test:py$python"
podman build --quiet --build-arg "PYTHON=$python" --tag "$image" --file Containerfile . >/dev/null
# Each Python version has its own data, so check.sh can run them at the same time.
data=".coverage-data/py$python"
rm -rf "$data" && mkdir -p "$data"
# A failing test fails the script, but the coverage report is still shown.
# TTH_JOURNAL passes through when it is set (check.sh sets it).
exec podman run --rm --init --volume "$PWD:/work:Z" --env COVERAGE_FILE="/work/$data/coverage" \
    --env DATA="$data" --env TTH_JOURNAL "$image" sh -c '
    coverage run -m pytest -q -p no:cacheprovider tests \
        --ignore=tests/sensor_gateway --ignore=tests/comparison \
        --ignore=tests/test_telemetry_uploader.py
    tests=$?
    coverage combine -q
    coverage report
    coverage json -q -o "$DATA/coverage.json"
    python scripts/check_coverage.py "$DATA/coverage.json" || exit 1
    [ "$tests" -eq 0 ] || { echo "the tests failed (pytest exit status $tests)"; exit "$tests"; }
'
