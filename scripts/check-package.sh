#!/bin/sh
# Build the sdist and wheel in the test container, install the wheel into a
# clean virtual environment with pytest, and run a small test that uses the
# plugin's journal. Nothing is written into the repository.
set -eu
cd "$(dirname "$0")/.."

python="${PYTHON:-3.13}"
image="localhost/tiny-test-harness-test:py$python"
podman build --quiet --build-arg "PYTHON=$python" --tag "$image" --file Containerfile . >/dev/null
exec podman run --rm --volume "$PWD:/src:ro,Z" "$image" sh -ec '
    cp -r /src /tmp/build && cd /tmp/build
    rm -rf .coverage-data .reports build dist ./*.egg-info
    python -m pip wheel --quiet --no-deps --wheel-dir dist .
    python -m pip install --quiet build >/dev/null 2>&1 || true
    python -m build --sdist --outdir dist . >/dev/null
    ls dist
    python -m venv /tmp/clean
    /tmp/clean/bin/pip install --quiet dist/*.whl pytest
    mkdir /tmp/smoke && cd /tmp/smoke
    printf "%s\n" \
        "from tiny_test_harness import HttpServer" \
        "def test_plugin_gives_a_journal(journal):" \
        "    with HttpServer(journal) as server:" \
        "        assert server.port" > test_smoke.py
    # The plugin loads by itself, and the -p that 0.1.0 needed still works.
    /tmp/clean/bin/python -m pytest -q -p no:cacheprovider test_smoke.py
    /tmp/clean/bin/python -m pytest -q -p no:cacheprovider -p tiny_test_harness.pytest_plugin test_smoke.py
    test -f harness.db
    /tmp/clean/bin/python -c "
import importlib.metadata as m
print(\"installed\", m.version(\"tiny-test-harness\"), m.metadata(\"tiny-test-harness\")[\"License-Expression\"])"
'
