#!/bin/sh
# Look up the Python packages that this project uses in PyPI's list of known
# vulnerabilities, with pip-audit (docs/maintaining.md, section 3):
#
#   - the versions in the test container, the newest that pip chose;
#   - the oldest versions that pyproject.toml allows, of what the package itself
#     requires and of its optional packages.
#
# It runs in the test container and sends the packages' names and versions to
# PyPI. The test container's Debian packages aren't looked up.
set -eu
cd "$(dirname "$0")/.."

image="localhost/tiny-test-harness-test:py${PYTHON:-3.13}"
podman build --quiet --build-arg "PYTHON=${PYTHON:-3.13}" --tag "$image" --file Containerfile . >/dev/null

podman run --rm --init --volume "$PWD:/work:ro,Z" "$image" sh -euc '
    python -m venv /tmp/audit # so that its own packages are not among those looked up
    /tmp/audit/bin/pip install --quiet pip-audit==2.10.1
    python - >/tmp/oldest.txt <<END
import re, tomllib
project = tomllib.load(open("pyproject.toml", "rb"))["project"]
for requirement in sorted({*project["dependencies"], *sum(project["optional-dependencies"].values(), [])}):
    name, oldest = re.fullmatch(r"([\w.-]+)>=([\w.]+)", requirement).groups()
    print(f"{name}=={oldest}")
END
    status=0
    echo "the versions in the test container:"
    /tmp/audit/bin/pip-audit --progress-spinner=off \
        --path "$(python -c "import sysconfig; print(sysconfig.get_path(\"purelib\"))")" || status=1
    echo
    echo "the oldest allowed versions: $(tr "\n" " " </tmp/oldest.txt)"
    /tmp/audit/bin/pip-audit --progress-spinner=off --no-deps --disable-pip -r /tmp/oldest.txt 2>/tmp/log || status=1
    grep -v "^WARNING" /tmp/log || true # that it was not given hashes
    exit $status'
