#!/bin/sh
# Measure the harness's coverage by its own tests, in the test container, and
# check every module against the target (docs/productization.md, section 2).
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
rm -rf .coverage-data && mkdir -p .coverage-data
exec podman run --rm --init --volume "$PWD:/work:Z" "$image" sh -c '
    coverage run -m pytest -q -p no:cacheprovider tests \
        --ignore=tests/sensor_gateway --ignore=tests/comparison \
        --ignore=tests/test_telemetry_uploader.py
    coverage combine -q
    coverage report
    coverage json -q -o .coverage-data/coverage.json
    python scripts/check_coverage.py .coverage-data/coverage.json
'
