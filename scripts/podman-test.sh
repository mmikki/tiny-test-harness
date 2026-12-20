#!/bin/sh
# Run pytest in the test container, with this repository mounted.
# Arguments are passed to pytest. The image is rebuilt only when its inputs change.
set -eu
cd "$(dirname "$0")/.."

# PYTHON chooses the Python version, for example PYTHON=3.11. Default: 3.13.
python="${PYTHON:-3.13}"
image="localhost/tiny-test-harness-test:py$python"
podman build --quiet --build-arg "PYTHON=$python" --tag "$image" --file Containerfile . >/dev/null

tty=""
if [ -t 1 ]; then tty="--tty"; fi
# --init forwards signals to pytest and reaps the processes that tests start.
# Without it, pytest runs as PID 1 and ignores SIGTERM, so the run cannot be
# interrupted from outside. :Z relabels the mount for SELinux. It has no effect
# on other systems.
# GATEWAY_BUGS, GATEWAY_KEY_STORAGE and TTH_JOURNAL pass through when they are
# set, for example: GATEWAY_KEY_STORAGE=pkcs11 scripts/podman-test.sh tests/sensor_gateway
exec podman run --rm --init $tty --volume "$PWD:/work:Z" \
    --env GATEWAY_BUGS --env GATEWAY_KEY_STORAGE --env TTH_JOURNAL "$image" python -m pytest "$@"
