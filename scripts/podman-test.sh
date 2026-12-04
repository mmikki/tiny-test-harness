#!/bin/sh
# Run pytest in the test container, with this repository mounted.
# Arguments are passed to pytest. The image is rebuilt only when its inputs change.
set -eu
cd "$(dirname "$0")/.."

image=localhost/tiny-test-harness-test
podman build --quiet --tag "$image" --file Containerfile . >/dev/null

tty=""
if [ -t 1 ]; then tty="--tty"; fi
# --init forwards signals to pytest and reaps the processes that tests start.
# Without it, pytest runs as PID 1 and ignores SIGTERM, so the run cannot be
# interrupted from outside. :Z relabels the mount for SELinux. It has no effect
# on other systems.
exec podman run --rm --init $tty --volume "$PWD:/work:Z" "$image" python -m pytest "$@"
