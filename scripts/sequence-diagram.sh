#!/bin/sh
# Run one sensor gateway test in the test container, and draw its sequence diagram.
#
#   scripts/sequence-diagram.sh            # the tour of normal operation
#   scripts/sequence-diagram.sh t16        # any test, by part of its name
#   GATEWAY_BUGS=no-puback-timeout scripts/sequence-diagram.sh t34   # with a bug
#
# Writes .reports/<name>.html (open it in a browser) and .reports/<name>.mmd
# (Mermaid, for Markdown documents). The diagram is drawn even if the test
# fails, because that is when it helps most. Needs only Podman.
set -eu
cd "$(dirname "$0")/.."

name="${1:-tour}"
journal=".reports/$name.db"
mkdir -p .reports
rm -f "$journal" "$journal-wal" "$journal-shm"

# PYTHON chooses the Python version, for example PYTHON=3.11. Default: 3.13.
python="${PYTHON:-3.13}"
image="localhost/tiny-test-harness-test:py$python"
echo "Building the test container (quick after the first time)..."
if ! output=$(podman build --quiet --build-arg "PYTHON=$python" --tag "$image" --file Containerfile . 2>&1); then
    echo "$output" >&2
    exit 1
fi

echo "Running the test that matches '$name'..."
podman run --rm --init --volume "$PWD:/work:Z" \
    --env TTH_JOURNAL="/work/$journal" --env NAME="$name" --env GATEWAY_BUGS "$image" sh -c '
        python -m pytest -q -p no:cacheprovider tests/sensor_gateway -k "$NAME" | tail -n 1
        python -m tiny_test_harness.reports.sequence "$TTH_JOURNAL" "$NAME" -o ".reports/$NAME.html" &&
        python -m tiny_test_harness.reports.sequence "$TTH_JOURNAL" "$NAME" --format mermaid -o ".reports/$NAME.mmd" >/dev/null
    '
echo "Open .reports/$name.html in a browser."
